"""Exercise platform checks without a daemon, external network or cluster."""
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import check_platform as cp


class PlatformTests(unittest.TestCase):
    def setUp(self):
        self.p = cp.pins()
        quiet = patch("builtins.print")
        quiet.start()
        self.addCleanup(quiet.stop)

    def test_platform_rejected_before_install(self):
        for system, arch in [("Windows", "AMD64"), ("Linux", "aarch64")]:
            with patch.object(cp.platform, "system", return_value=system), \
                    patch.object(cp.platform, "machine", return_value=arch), \
                    self.assertRaisesRegex(cp.CheckError, "expected .*found"):
                cp.architecture()

    def test_clock_latency_and_jump(self):
        for after, remote, valid in [(101, 105, True), (101, 95, False), (107, 101, False)]:
            with patch.object(cp.time, "time", side_effect=[100, after]), \
                    patch.object(cp.time, "monotonic", side_effect=[20, 21]):
                if valid:
                    cp.clock("test", lambda: remote)
                else:
                    with self.assertRaises(cp.CheckError):
                        cp.clock("test", lambda: remote)

    def test_time_zones(self):
        self.assertAlmostEqual(cp.docker_time("1970-01-01T01:00:00.123456789+01:00"), 0.123456)
        self.assertEqual(cp.docker_time("1970-01-01T00:00:00Z"), 0)
        with self.assertRaises(cp.CheckError):
            cp.docker_time("1970-01-01T00:00:00")

    def test_resources_use_minimum_across_nine_samples(self):
        floor = 2 * cp.GIB
        linux = dict(available=1536 * cp.MIB, system_free=floor, work_free=floor)
        rows = [(floor, floor)] * 9
        with patch.object(cp.platform, "release", return_value="microsoft-standard-WSL2"), \
                patch.object(cp, "clock"), patch.object(cp.time, "sleep"), \
                patch.object(cp, "host", return_value=linux), \
                patch.object(cp, "windows_resources", side_effect=rows) as sample:
            cp.check_host()
            self.assertEqual(sample.call_count, 9)
            for dip in [(floor - 1, floor), (floor, floor - 1)]:
                sample.side_effect = rows[:3] + [dip] + rows[4:]
                with self.assertRaisesRegex(cp.CheckError, "Insufficient"):
                    cp.check_host()

    def test_linux_ntp_and_memory(self):
        row = dict(available=2 * cp.GIB, system_free=2 * cp.GIB, work_free=2 * cp.GIB)
        with patch.object(cp.platform, "release", return_value="generic"), \
                patch.object(cp, "read", side_effect=["no", "yes", "yes"]), \
                patch.object(cp, "host", return_value=row), patch.object(cp.time, "sleep"):
            with self.assertRaisesRegex(cp.CheckError, "expected yes, found no"):
                cp.check_host()
            cp.check_host()
            row["available"] -= 1
            with self.assertRaisesRegex(cp.CheckError, "Insufficient"):
                cp.check_host()

    def test_engine_uses_active_local_context(self):
        replies = ["default", "unix:///var/run/docker.sock", "29.9.2 linux/amd64", "1970-01-01T00:00:00Z"]
        with patch.object(cp, "os", SimpleNamespace(environ={})), \
                patch.object(cp, "read", side_effect=replies) as run, \
                patch.object(cp, "clock", side_effect=lambda label, get: get()):
            cp.check_engine(self.p, "default")
            for call, action in zip(run.call_args_list[2:], ["version", "info"], strict=True):
                self.assertEqual(call.args[0][:4], ["docker", "--context", "default", action])

    def test_wrong_docker_target_or_server(self):
        local = ["default", "unix:///var/run/docker.sock"]
        for replies in [["other"], ["default", "tcp://localhost:2375"],
                        [*local, "29.9.1 linux/amd64"], [*local, "29.9.2 linux/arm64"]]:
            with patch.object(cp, "os", SimpleNamespace(environ={})), \
                    patch.object(cp, "read", side_effect=replies), self.assertRaises(cp.CheckError):
                cp.check_engine(self.p, "default")
        with patch.object(cp, "os", SimpleNamespace(environ={"DOCKER_HOST": "ssh://example.invalid"})), \
                patch.object(cp, "read") as read, self.assertRaises(cp.CheckError):
            cp.check_engine(self.p, "default")
        read.assert_not_called()


class ClusterTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.config = Path(temp.name) / "config"
        self.config.touch()
        self.p = cp.pins()
        self.endpoint = {"server": "https://127.0.0.1:6443", "certificate-authority-data": "test"}
        self.view = {"current-context": cp.CONTEXT,
                     "clusters": [{"name": cp.CONTEXT, "cluster": self.endpoint}],
                     "users": [{"user": {"client-certificate-data": "test", "client-key-data": "test"}}]}
        self.node = {"metadata": {"name": "bfd-lab-control-plane"},
                     "status": {"conditions": [{"type": "Ready", "status": "True"}],
                                "nodeInfo": {"kubeletVersion": "v1.37.0", "operatingSystem": "linux",
                                             "architecture": "amd64"}}}

    def check(self, *replies):
        with patch.object(cp, "verify"), patch("builtins.print"), \
                patch.object(cp, "read", side_effect=list(map(json.dumps, replies))) as run:
            cp.check_cluster(self.p, self.config)
        return [call.args[0] for call in run.call_args_list]

    def test_explicit_config_every_time(self):
        commands = self.check(self.view, {"gitVersion": "v1.37.0"}, {"items": [self.node]})
        self.assertEqual(len(commands), 3)
        for command in commands:
            self.assertEqual(command[1:5], ["--kubeconfig", str(self.config.resolve()), "--context", cp.CONTEXT])
        self.assertIn("config", commands[0])
        self.assertEqual([cmd[-1] for cmd in commands[1:]], ["--raw=/version", "--raw=/api/v1/nodes"])

    def test_no_default_config_fallback(self):
        self.config.unlink()
        with self.assertRaisesRegex(cp.CheckError, "dedicated"):
            self.check()

    def test_refuse_untrusted_config_before_api_query(self):
        for override in [{"server": "https://example.invalid:6443"}, {"insecure-skip-tls-verify": True},
                         {"proxy-url": "https://example.invalid"}, {"certificate-authority-data": ""}]:
            self.view["clusters"][0]["cluster"] = self.endpoint | override
            with self.assertRaisesRegex(cp.CheckError, "TLS"):
                self.check(self.view)
        self.view["clusters"][0]["cluster"] = self.endpoint
        self.view["users"][0]["user"] = {"exec": {}}
        with self.assertRaisesRegex(cp.CheckError, "credentials"):
            self.check(self.view)
        self.view["current-context"] = "other"
        with self.assertRaisesRegex(cp.CheckError, "context"):
            self.check(self.view)

    def test_incompatible_api_and_node(self):
        with self.assertRaisesRegex(cp.CheckError, "expected v1.37.0, found v1.36.0"):
            self.check(self.view, {"gitVersion": "v1.36.0"})
        for nodes in [[], [self.node, self.node], [self.node | {"spec": {"unschedulable": True}}],
                      [self.node | {"metadata": {"name": "unexpected"}}]]:
            with self.assertRaises(cp.CheckError):
                cp.check_node(self.p, nodes)
        self.node["status"]["conditions"][0]["status"] = "False"
        with self.assertRaisesRegex(cp.CheckError, "Ready"):
            cp.check_node(self.p, [self.node])
        self.node["status"]["nodeInfo"]["kubeletVersion"] = "v1.36.0"
        with self.assertRaisesRegex(cp.CheckError, "Kubelet"):
            cp.check_node(self.p, [self.node])


if __name__ == "__main__":
    unittest.main()
