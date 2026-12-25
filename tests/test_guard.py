"""Exercise real hooks in a disposable local clone without creating commits."""
import os
from pathlib import Path
import secrets
import shutil
import string
import subprocess as sp
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import guard


def command(cwd, *args, blocked=None):
    result = sp.run(args, cwd=cwd, capture_output=True)
    if blocked is None:
        if result.returncode:
            raise AssertionError(f"{Path(args[0]).name} failed with status {result.returncode}")
    elif not result.returncode or blocked not in result.stderr:
        raise AssertionError(f"Expected a block matching {blocked!r}")
    return result.stdout.strip()


@unittest.skipUnless(os.getenv("GITLEAKS_ARCHIVE"), "set GITLEAKS_ARCHIVE to the pinned release")
class GuardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        archive = Path(os.environ["GITLEAKS_ARCHIVE"]).resolve()
        cls.archive = archive
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        base = Path(tmp.name)
        cls.work = base / "checkout"
        cls.remote = base / "receiver.git"
        # Isolate Git configuration and disallow network transports.
        clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        clean.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL="file")
        env = patch.dict(os.environ, clean, clear=True)
        env.start()
        cls.addClassCleanup(env.stop)
        command(base, "git", "clone", "-q", "--no-hardlinks", ROOT, cls.work)
        command(base, "git", "init", "--bare", "-q", cls.remote)
        cls.git("remote", "remove", "origin")
        cls.git("config", "user.name", "Fixture")
        cls.git("config", "user.email", "fixture" + chr(64) + "example.invalid")
        for name in (".githooks/pre-commit", ".githooks/commit-msg", ".githooks/pre-push",
                     "tools/setup.py", "tools/guard.py", "tests/test_guard.py", "README.md", "SECURITY.md"):
            target = cls.work / name
            target.parent.mkdir(exist_ok=True)
            shutil.copy2(ROOT / name, target)
            if name.startswith(".githooks/"):
                target.chmod(0o755)
        cls.git("add", "--", ".githooks", "tools", "tests/test_guard.py", "README.md", "SECURITY.md")
        cls.git("config", "core.hooksPath", ".git/hooks")
        cls.local = cls.work / ".git"
        cls.old = cls.local / "hooks" / "pre-commit"
        cls.old.parent.mkdir(exist_ok=True)
        cls.old.write_bytes(b"# existing hook\n")
        cls.setup = (sys.executable, "-B", "tools/setup.py")
        command(cls.work, *cls.setup, archive, blocked=b"existing hooks")
        command(cls.work, *cls.setup, archive, "--switch-hooks")
        cls.marker = secrets.token_hex(12)
        (cls.local / "private-terms").write_text(cls.marker + "\n", encoding="utf-8")

    @classmethod
    def git(cls, *args, **kwargs):
        return command(cls.work, "git", *args, **kwargs)

    def test_setup_checks_archive_and_preserves_old_hooks(self):
        bad = self.local / "bad.zip"
        bad.write_bytes(b"invalid archive")
        command(self.work, *self.setup, bad, blocked=b"expected the official")
        command(self.work, *self.setup, self.archive)
        self.assertEqual(self.old.read_bytes(), b"# existing hook\n")
        self.assertEqual(self.git("config", "--local", "core.hooksPath"), b".githooks")

    def test_index_and_message(self):
        self.git("hook", "run", "pre-commit")
        message = self.local / "message"
        message.write_bytes(b"docs: update the guide\n")
        self.git("hook", "run", "commit-msg", "--", message)
        message.write_bytes(b"docs: " + self.marker.encode() + b"\n")
        self.git("hook", "run", "commit-msg", "--", message, blocked=b"privacy")

    def test_forced_paths_and_staged_versions(self):
        for name, value, reason in [
            (".env", b"sample", b"restricted path"),
            ("backup.zip", b"sample", b"restricted path"),
            ("sample.bin", b"\x00", b"binary"),
            ("sample.txt", self.marker.encode(), b"privacy"),
            ("sample.txt", self.synthetic_token(), b"Gitleaks flagged"),
        ]:
            with self.subTest(name=name):
                path = self.work / name
                path.write_bytes(value)
                self.git("add", "-f", "--", name)
                path.write_bytes(b"clean working copy\n")
                try:
                    self.git("hook", "run", "pre-commit", blocked=reason)
                finally:
                    self.git("restore", "--staged", "--", name)
                    path.unlink()

    @staticmethod
    def synthetic_token():
        chars = string.ascii_letters + string.digits
        return ("ghp_" + "".join(secrets.choice(chars) for _ in range(36))).encode()

    def test_missing_scanner(self):
        binary = self.local / "tools" / guard.BINARY
        parked = binary.with_suffix(".disabled")
        binary.rename(parked)
        try:
            self.git("hook", "run", "pre-commit", blocked=b"install Gitleaks")
        finally:
            parked.rename(binary)

    def test_publisher_pin(self):
        pin = self.local / "publisher-id"
        pin.write_bytes(b"Different identity\n")
        try:
            self.git("hook", "run", "pre-commit", blocked=b"unexpected author")
            command(self.work, sys.executable, "-B", "tools/guard.py", "history",
                    blocked=b"unexpected author")
        finally:
            pin.unlink()

    def test_push_to_local_receiver(self):
        args = ("push", "--dry-run", self.remote)
        self.git(*args, "HEAD:refs/heads/main")
        self.git(*args, "HEAD:refs/heads/" + self.marker, blocked=b"privacy")
        self.assertEqual(self.git("ls-remote", self.remote), b"")

    def test_removed_content_in_earlier_snapshot(self):
        # Add a synthetic historical tree to the reader without writing a commit.
        path = self.work / "historical.txt"
        path.write_bytes(self.synthetic_token())
        self.git("add", "--", path.name)
        try:
            tree = self.git("write-tree")
        finally:
            self.git("restore", "--staged", "--", path.name)
            path.unlink()
        original = guard.objects

        def with_history(ids, kind):
            yield from original(ids, kind)
            if kind == b"commit":
                yield "fixture", b"tree " + tree + b"\n\nold version\n"

        with patch.object(guard, "ROOT", self.work), patch.object(guard, "objects", with_history):
            with self.assertRaisesRegex(SystemExit, "Gitleaks flagged"):
                guard.check("history")


if __name__ == "__main__":
    unittest.main()
