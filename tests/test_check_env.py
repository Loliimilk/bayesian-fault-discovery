"""Check CLI behavior without installing tools or contacting an engine."""
import io
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import check_env


class EnvironmentTests(unittest.TestCase):
    def setUp(self):
        self.out, self.err = io.StringIO(), io.StringIO()
        for name, stream in (("stdout", self.out), ("stderr", self.err)):
            redirect = patch.object(sys, name, stream)
            redirect.start()
            self.addCleanup(redirect.stop)

    def test_base_never_calls_docker(self):
        with patch.object(check_env, "read", return_value="git version 2.36.0.windows.1") as read:
            self.assertEqual(check_env.main([]), 0)
            self.assertEqual([call.args[0] for call in read.call_args_list], [["git", "--version"]])

    def test_old_python(self):
        with patch.object(sys, "version_info", (3, 9)), patch.object(check_env, "read") as read:
            self.assertEqual(check_env.main([]), 1)
            read.assert_not_called()
        self.assertIn("Python 3.10", self.err.getvalue())

    def test_old_or_unrecognized_git(self):
        for version in ("git version 2.35.9", "unknown"):
            with self.subTest(version=version), patch.object(check_env, "read", return_value=version):
                self.assertEqual(check_env.main([]), 1)
                self.assertIn("Git 2.36", self.err.getvalue())

    def test_missing_executable_and_timeout(self):
        for error, detail in [(FileNotFoundError(), "PATH"),
                              (subprocess.TimeoutExpired("git", 15), "timed out")]:
            with self.subTest(detail=detail), patch("subprocess.run", side_effect=error):
                self.assertEqual(check_env.main([]), 1)
                self.assertIn(detail, self.err.getvalue())

    def test_unavailable_engine(self):
        replies = [subprocess.CompletedProcess([], 0, "git version 2.50.0"),
                   subprocess.CompletedProcess([], 0, "default"),
                   subprocess.CompletedProcess([], 1, "", "private diagnostic")]
        with patch("subprocess.run", side_effect=replies):
            self.assertEqual(check_env.main(["--containers"]), 1)
        self.assertIn("engine", self.err.getvalue())
        self.assertNotIn("private diagnostic", self.err.getvalue())

    def test_wrong_platform(self):
        for platform in ("windows/amd64", "linux/arm64"):
            replies = ["git version 2.50.0", "default", "29.0.0 " + platform]
            with self.subTest(platform=platform), patch.object(check_env, "read", side_effect=replies):
                self.assertEqual(check_env.main(["--containers"]), 1)
                self.assertIn("linux/amd64", self.err.getvalue())

    def test_compose_versions(self):
        for version, status in (("1.29.2", 1), ("v2.0.0", 0), ("5.6.1", 0), ("unknown", 1)):
            replies = ["git version 2.50.0", "default", "29.0.0 linux/amd64", version]
            with self.subTest(version=version), patch.object(check_env, "read", side_effect=replies):
                self.assertEqual(check_env.main(["--containers"]), status)


if __name__ == "__main__":
    unittest.main()
