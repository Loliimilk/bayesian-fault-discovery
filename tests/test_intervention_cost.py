"""Validate intervention costs, the inclusive cutoff and controller units."""
from contextlib import redirect_stdout
from decimal import Decimal, localcontext
import io
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import inspect_space as cli
from fault_discovery.fault_space import DelayCommand, DelaySpace


def reference_cost(vector):
    """Evaluate the design formula directly, independently of the integer cutoff."""
    with localcontext() as ctx:
        ctx.prec = 60
        n = Decimal(len(vector))
        affected = sum(ms > 0 for ms in vector) / n
        rms = (sum((Decimal(ms) / 1500) ** 2 for ms in vector) / n).sqrt()
        return (affected + rms) / 2


class CostTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.space = cli.store_space()

    def test_payment_and_zero_control(self):
        payment = DelayCommand(self.space, (0, 0, 0, 0, 0, 150, 0, 0, 0, 0, 0))
        self.assertAlmostEqual(payment.cost, 0.06053011268343364, places=15)
        self.assertAlmostEqual(self.space.cost_cap, 0.19621021774342728, places=15)
        self.assertTrue(payment.within_cap)
        self.assertEqual(self.space.control.cost, 0)
        self.assertFalse(self.space.control.within_cap)

    def test_every_command_against_high_precision_reference(self):
        cap = reference_cost([1500] + [0] * 10)
        boundary = singles = pairs = 0
        for cmd in self.space.commands():
            value = reference_cost(cmd.delays_ms)
            self.assertAlmostEqual(cmd.cost, float(value), places=15)
            self.assertEqual(cmd.within_cap, value <= cap, cmd.delays_ms)
            if value == cap:
                self.assertEqual(cmd.cost, self.space.cost_cap)
                self.assertTrue(cmd.within_cap)
                boundary += 1
            if cmd.within_cap:
                if cmd.active_count == 1:
                    singles += 1
                else:
                    pairs += 1
        self.assertEqual((boundary, singles, pairs), (11, 55, 825))

    def test_pair_cutoff_and_negative_gap(self):
        for a, b, expected in [(400, 800, True), (800, 400, True), (800, 800, False),
                               (1500, 50, False), (1500, 1500, False)]:
            cmd = DelayCommand(self.space, (a, b) + (0,) * 9)
            self.assertEqual(cmd.within_cap, expected, cmd.delays_ms)

    def test_full_registry_controls_normalization(self):
        # Changing the registry changes the model. Selecting fewer targets does not.
        for n in (1, 2, 4, 9, 11, 20):
            space = DelaySpace("fixture", tuple(f"node-{i}" for i in range(n)))
            cap = reference_cost([1500] + [0] * (n - 1))
            self.assertAlmostEqual(space.cost_cap, float(cap), places=15)
            for cmd in space.commands(space.target_order[:2]):
                value = reference_cost(cmd.delays_ms)
                self.assertAlmostEqual(cmd.cost, float(value), places=15)
                self.assertEqual(cmd.within_cap, value <= cap)

    def test_controller_maps_keep_zeros_and_convert_once(self):
        for cmd in [self.space.control, *self.space.commands()]:
            seconds = cmd.delays_seconds()
            self.assertEqual(tuple(seconds), self.space.target_order)
            self.assertEqual([Decimal(str(x)) * 1000 for x in seconds.values()], list(cmd.delays_ms))
        selected = ["order", "catalog", "pricing", "inventory"]
        cmd = DelayCommand(self.space, (0, 0, 400, 0, 1500, 0, 0, 0, 0, 0, 0))
        expected = {"catalog": 0.0, "inventory": 0.4, "pricing": 0.0, "order": 1.5}
        exported = cmd.delays_seconds(selected)
        self.assertEqual(exported, expected)
        exported["order"] = 0.0
        self.assertEqual(cmd.delays_seconds(selected), expected)
        self.assertEqual(self.space.control.delays_seconds(selected), dict.fromkeys(selected, 0.0))

    def test_controller_cannot_drop_an_active_target(self):
        cmd = DelayCommand(self.space, (0, 0, 400, 0, 1500, 0, 0, 0, 0, 0, 0))
        for selection in (["order"], ["inventory"], ["inventory", "order", "other"],
                          ["inventory", "order", "order"], []):
            with self.assertRaises(ValueError):
                cmd.delays_seconds(selection)

    def test_cli_summary_and_rows_agree_across_filters(self):
        def read(*args):
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(cli.main(args), 0)
            if "--commands" in args:
                return [json.loads(line) for line in output.getvalue().splitlines()]
            return json.loads(output.getvalue())

        full = {}
        for flags, expected in [((), (55, 825)), (("--ranked-reference",), (20, 90)),
                                (("--targets", "order", "payment-db"), (10, 15))]:
            summary = read(*flags)
            self.assertEqual(summary["cost_cap"], self.space.cost_cap)
            self.assertEqual(summary["within_cap"], dict(singles=expected[0], pairs=expected[1], total=sum(expected)))
            self.assertFalse(summary["control"]["within_cap"])
            rows = read(*flags, "--commands")
            self.assertEqual(sum(r["within_cap"] for r in rows), sum(expected))
            self.assertEqual(len(rows), summary["counts"]["total"])
            for row in rows:
                if flags:
                    self.assertEqual(row, full[row["command_id"]])
                else:
                    full[row["command_id"]] = row


if __name__ == "__main__":
    unittest.main()
