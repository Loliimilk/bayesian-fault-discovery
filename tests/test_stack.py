"""Offline checks for startup, live bindings and application file identity."""
import hashlib
from pathlib import Path
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import check_stack as stack


def running():
    ports = {"8080/tcp": [{"HostIp": "127.0.0.1", "HostPort": "8787"}], "9090/tcp": None}
    rows = [[name, "running", 0, "healthy", ports if name == "gateway" else {}]
            for name in sorted(stack.TARGETS)]
    return rows + [[name, "exited", 0, None, None] for name in sorted(stack.JOBS)]


class StackTests(unittest.TestCase):
    def test_exact_target_and_job_sets(self):
        rows = running()
        stack.check_live(rows, 8787)
        for invalid in (rows[:-1], rows + rows[:1], rows[:-1] + rows[:1]):
            with self.assertRaises(RuntimeError):
                stack.check_live(invalid, 8787)

    def test_health_and_job_exit(self):
        for index, field, value in ((0, 3, "starting"), (0, 1, "paused"),
                                   (-1, 2, 1), (-1, 1, "running")):
            rows = running()
            rows[index][field] = value
            with self.assertRaises(RuntimeError):
                stack.check_live(rows, 8787)

    def test_host_bindings(self):
        for name, binding in (("gateway", {}), ("gateway", {"8080/tcp": [{"HostIp": "0.0.0.0",
                                                                         "HostPort": "8787"}]}),
                              ("order-db", {"5432/tcp": [{"HostIp": "127.0.0.1", "HostPort": "5432"}]})):
            rows = running()
            next(row for row in rows if row[0] == name)[4] = binding
            with self.assertRaises(RuntimeError):
                stack.check_live(rows, 8787)

    def test_role_contract(self):
        spec = {
            "platform": "linux/amd64", "read_only": True,
            "healthcheck": {"test": ["CMD", "http://127.0.0.1:9090/readyz"]},
            "environment": {"PGHOST": "pricing-db", "PGDATABASE": "pricing"},
            "secrets": [{"source": "pricing_app"}],
            "build": {"context": str(stack.STORE), "dockerfile": "Dockerfile.service", "target": "pricing"},
            "depends_on": {"pricing-db": {"condition": "service_healthy"},
                           "pricing-init": {"condition": "service_completed_successfully"}},
        }
        stack.check_role("pricing", spec)
        for change in ({"ports": [8080]}, {"healthcheck": {}}, {"secrets": [{"source": "order_app"}]},
                       {"build": {**spec["build"], "target": "payment"}}, {"environment": {}},
                       {"depends_on": {**spec["depends_on"], "pricing-db": {"required": False,
                                                                            "condition": "service_healthy"}}},
                       {"depends_on": {**spec["depends_on"], "pricing-init": {"condition": "service_started"}}}):
            with self.assertRaises(RuntimeError):
                stack.check_role("pricing", {**spec, **change})

    def test_bundled_files(self):
        self.assertEqual(set(stack.FILES), stack.TARGETS - set(stack.DATABASES.values()))
        for name, paths in stack.FILES.items():
            hashes = {p: hashlib.sha256((stack.STORE / p).read_bytes()).hexdigest() for p in paths}
            stack.check_files(name, hashes)
            for change in ({"seed/catalog.json": "extra"}, {name + ".py": "stale"}):
                with self.assertRaises(RuntimeError):
                    stack.check_files(name, {**hashes, **change})


if __name__ == "__main__":
    unittest.main()
