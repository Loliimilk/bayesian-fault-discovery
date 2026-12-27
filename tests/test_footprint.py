"""Offline checks for resource units, phase aggregation and safety gates."""
from copy import deepcopy
import tempfile
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import footprint as metrics
import measure_footprint as runner


def frame(second):
    counters = {"busy": 100 + second * 3, "total": 400 + second * 20,
                "available": (2 + second) * metrics.GIB}
    return {"time": 10 + second, "span_s": 0.02,
            "host": dict(counters, system_free=10 * metrics.GIB, work_free=4 * metrics.GIB),
            "engine": dict(counters, disk_free=6 * metrics.GIB, swap=second * 4096,
                           swap_in_pages=second, swap_out_pages=second * 2),
            "targets": {"a": metrics.target_fields(f"{10+second}.00 {200-second*50} 12 {second*500000} 0 0 0"),
                        "b": metrics.target_fields(f"{10+second}.00 {100+second*60} 8 {second*750000} 1 5 0")}}


class FootprintTests(unittest.TestCase):
    def test_linux_cpu_time_excludes_double_counted_guest_fields(self):
        self.assertEqual(metrics.cpu_times("40 10 5 90 8 2 3 1 20 1".split()), (159, 61))

    def test_engine_kib_and_page_units(self):
        row = metrics.engine_fields(b"4 2 3 70 5 1 2 0 1234 1024 500 64 44 12 13")
        self.assertEqual(row["disk_free"], 1234 * 1024)
        self.assertEqual(row["available"], 500 * 1024)
        self.assertEqual(row["swap"], 20 * 1024)
        self.assertEqual(row["swap_out_pages"], 13)
        with self.assertRaises(ValueError):
            metrics.engine_fields(b"4 2 3 70 5 1 2 0 1234 1024 500 64 44")

    def test_sums_are_simultaneous_and_cpu_is_in_cores(self):
        frames = [frame(i) for i in range(3)]
        frames[-1]["targets"]["a"].update(throttled=2, throttled_us=19000)
        result = metrics.summarize(frames)
        self.assertEqual(result["stack_memory_max"], 320)
        self.assertEqual(result["stack_swap_max"], 20)
        self.assertEqual(result["stack_cpu_cores"], 1.25)
        self.assertEqual(result["engine_cpu_pct"], 15)
        self.assertEqual(result["host_available_min"], 2 * metrics.GIB)
        self.assertEqual(result["throttled"], 2)
        self.assertEqual(result["throttled_us"], 19000)
        self.assertEqual(result["swap_out_pages"], 4)

    def test_absence_is_not_zero_usage(self):
        result = metrics.summarize([{**frame(i), "targets": {}} for i in range(2)])
        self.assertNotIn("stack_cpu_cores", result)
        self.assertNotIn("stack_memory_max", result)

    def test_reject_incomplete_or_reset_counters(self):
        frames = [frame(i) for i in range(3)]
        for field in ("usage_us", "uptime", "oom_kills"):
            sample = deepcopy(frames)
            sample[1]["targets"]["b"][field] = -1
            with self.assertRaises(RuntimeError):
                metrics.summarize(sample)
        del frames[-1]["targets"]["b"]
        with self.assertRaises(RuntimeError):
            metrics.summarize(frames)
        with self.assertRaises(RuntimeError):
            metrics.summarize([frame(0)])

    def test_resource_guards_are_independent(self):
        runner.guard(frame(0), before=True)
        for group, metric in (("engine", "available"), ("host", "available"),
                              ("engine", "disk_free"), ("host", "system_free"), ("host", "work_free")):
            row = frame(0)
            row[group][metric] = 100 * metrics.MIB
            with self.subTest(group=group, metric=metric), self.assertRaises(runner.Pressure):
                runner.guard(row)

    def test_blocked_baseline_cannot_start_compose(self):
        low = frame(0)
        low["host"]["available"] = 512 * metrics.MIB
        with patch.object(runner, "sample", return_value=low), patch.object(runner, "service_stack") as stack, \
                patch.object(runner, "save") as save:
            with self.assertRaises(runner.Pressure):
                runner.measure(Path("unused"), Mock())
            stack.assert_not_called()
            save.assert_called_once()


    def test_partial_window_stays_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            runner.save(directory / "machine.json", {})
            for i in range(2):
                runner.save(directory / f"after-{i:02}.json", {**frame(i), "targets": {}})
            runner.save(directory / "blocked.json", {"reason": "Low host memory"})
            result = runner.replay(directory)
            self.assertEqual(result["status"], "blocked")
            self.assertFalse(result["phases"]["after"]["complete"])
            self.assertEqual(result["phases"]["after"]["samples"], 2)

    def test_replay_rejects_a_gap(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            runner.save(directory / "machine.json", {})
            runner.save(directory / "before-01.json", {**frame(1), "targets": {}})
            with self.assertRaisesRegex(RuntimeError, "sample"):
                runner.replay(directory)

    def test_database_sizes_are_saved_before_the_post_cleanup_window(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(runner, "service_stack") as service, \
                patch.object(runner, "Trial") as trial, patch.object(runner, "Client"), \
                patch.object(runner, "reader"), patch.object(runner, "sample", return_value=frame(0)), \
                patch.object(runner, "database_sizes", return_value={"pricing": 4096}), \
                patch.object(runner, "phase", side_effect=[{}, {}, {}, runner.Pressure("Low host memory")]):
            service.return_value.__enter__.return_value = (Mock(), ())
            trial.return_value.maintain.return_value = {"changed": {"orders": 8, "authorizations": 8}}
            with self.assertRaises(runner.Pressure):
                runner.measure(Path(tmp), Mock())
            self.assertTrue((Path(tmp) / "postgres-bytes.json").is_file())
            service.return_value.__exit__.assert_called_once()

    def test_leaves_no_success_marker_on_a_resource_stop(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(runner, "ROOT", Path(tmp)), \
                patch.object(runner, "metadata", return_value={"observer_image": "fixture"}), \
                patch.object(runner, "reader"), patch.object(runner, "sample"), \
                patch.object(runner, "measure", side_effect=runner.Pressure("Low engine memory")), \
                patch.object(sys, "argv", ["measure_footprint.py"]), patch("builtins.print"):
            self.assertEqual(runner.main(), 2)
            directory, = (Path(tmp) / "runs").iterdir()
            self.assertTrue((directory / "blocked.json").is_file())
            self.assertFalse((directory / "complete.json").exists())


if __name__ == "__main__":
    unittest.main()
