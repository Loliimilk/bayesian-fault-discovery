"""Offline client installation tests with small local release files."""
import hashlib
import io
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import toolchain as tc


class ToolchainTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.folder = self.root / "clients"
        self.p = tc.pins()

    def prepare(self):
        for name, url in tc.sources(self.p).items():
            file = self.root / url.rsplit("/", 1)[1]
            data = name.encode()
            if name == "helm":
                with tarfile.open(file, "w:gz") as archive:
                    info = tarfile.TarInfo("linux-amd64/helm")
                    info.size = len(data)
                    archive.addfile(info, io.BytesIO(data))
                self.p[tc.HELM_BINARY] = hashlib.sha256(data).hexdigest()
            else:
                file.write_bytes(data)
            self.p[name.upper() + "_LINUX_AMD64_SHA256"] = tc.digest(file)

    def test_strict_manifest(self):
        content = (ROOT / "ops/versions.env").read_text(encoding="ascii")
        path = self.root / "versions.env"
        for text in (content + "KIND_VERSION=v1.0.0\n", content + "EXTRA=1\n",
                     content.replace("KUBECTL_VERSION=v", "KUBECTL_VERSION=v9"),
                     content.replace("KIND_VERSION=v", "KIND_VERSION=$"),
                     content.replace("@sha256:", "@other:")):
            path.write_text(text, encoding="ascii")
            with self.assertRaises(tc.CheckError):
                tc.pins(path)

    def test_offline_install_is_repeatable_and_never_uses_curl(self):
        self.prepare()
        versions = [self.p[n.upper() + "_VERSION"] for n in tc.CLIENTS]
        with patch.object(tc, "client_version", side_effect=versions * 2), \
                patch.object(tc.subprocess, "run") as call, patch("builtins.print"):
            tc.install(self.p, self.root, self.folder)
            tc.install(self.p, None, self.folder)
            call.assert_not_called()
        for name in tc.CLIENTS:
            self.assertEqual((self.folder / name).read_bytes(), name.encode())

    def test_checksum_failures_never_publish_or_execute(self):
        self.prepare()
        for key in tc.HASHES | {tc.HELM_BINARY}:
            with self.subTest(key=key), patch.object(tc, "client_version") as execute:
                with self.assertRaisesRegex(tc.CheckError, "SHA-256"):
                    tc.install({**self.p, key: "0" * 64}, self.root, self.folder)
                execute.assert_not_called()
                self.assertFalse(self.folder.exists())

    def test_existing_install_not_overwritten(self):
        self.folder.mkdir()
        (self.folder / "kind").write_bytes(b"other")
        with self.assertRaisesRegex(tc.CheckError, "expected .*found"):
            tc.install(self.p, self.root, self.folder)
        self.assertEqual((self.folder / "kind").read_bytes(), b"other")

    def test_helm_link_is_rejected(self):
        archive = self.root / "archive.tar.gz"
        with tarfile.open(archive, "w:gz") as bundle:
            info = tarfile.TarInfo("linux-amd64/helm")
            info.type, info.linkname = tarfile.SYMTYPE, "../outside"
            bundle.addfile(info)
        with self.assertRaises(tc.CheckError):
            tc.unpack_helm(archive, self.root / "helm")

    def test_wrong_version_after_verification(self):
        self.prepare()
        with patch.object(tc, "client_version", return_value="v0.0.1"):
            with self.assertRaisesRegex(tc.CheckError, "kind expected .*found v0.0.1"):
                tc.install(self.p, self.root, self.folder)
        self.assertFalse(self.folder.exists())

    def test_clients_do_not_contact_a_cluster(self):
        with patch.object(tc, "read", return_value='{"clientVersion":{"gitVersion":"v1.37.0",'
                                                   '"platform":"linux/amd64"}}') as read:
            self.assertEqual(tc.client_version("kubectl", Path("kubectl")), "v1.37.0")
            self.assertIn("--client", read.call_args.args[0])
        with patch.object(tc, "read", return_value="kind v0.33.0 go1.26 linux/arm64"):
            with self.assertRaises(tc.CheckError):
                tc.client_version("kind", Path("kind"))


if __name__ == "__main__":
    unittest.main()
