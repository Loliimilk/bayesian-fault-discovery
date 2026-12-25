"""Offline tests for local settings and disposable database safeguards."""
from copy import deepcopy
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import check_databases
import local_env


class LocalSettingsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name) / "secrets"

    def test_creation_and_reuse(self):
        self.assertTrue(local_env.provision(self.folder))
        first = {p.name: p.read_bytes() for p in self.folder.iterdir()}
        self.assertEqual(set(first), set(local_env.FILES))
        self.assertEqual(len(set(first.values())), 10)
        if os.name == "posix":
            self.assertEqual(self.folder.stat().st_mode & 0o077, 0)
        self.assertFalse(local_env.provision(self.folder))
        self.assertTrue(all((self.folder / name).read_bytes() == value for name, value in first.items()))

    def test_missing_secret_is_not_regenerated(self):
        local_env.provision(self.folder)
        missing = self.folder / "order_app"
        missing.unlink()
        with self.assertRaisesRegex(ValueError, "Incomplete"):
            local_env.provision(self.folder)
        self.assertFalse(missing.exists())

    def test_repeated_or_malformed_secrets_are_rejected(self):
        local_env.provision(self.folder)
        path = self.folder / "catalog_app"
        for value in (b"", (self.folder / "catalog_admin").read_bytes()):
            path.unlink()
            path.write_bytes(value)
            with self.assertRaisesRegex(ValueError, "Invalid or duplicated"):
                local_env.provision(self.folder)
            self.assertTrue(path.read_bytes() == value)

    def test_owner_names_are_safe_and_unique(self):
        for invalid in ("../catalog", "payment", "other"):
            config = deepcopy(local_env.REGISTRY)
            entry = next(t for t in config["targets"] if t.get("owner") == "catalog")
            entry.update(owner=invalid, name=invalid + "-db")
            with self.subTest(owner=invalid), self.assertRaises(ValueError):
                local_env.database_hosts(config)

    def test_generated_paths_are_ignored_by_git(self):
        paths = ["secrets/" + name for name in local_env.FILES]
        result = subprocess.check_output(["git", "check-ignore", "--", *paths], cwd=ROOT, text=True)
        self.assertCountEqual(result.splitlines(), paths)


class IsolationTests(unittest.TestCase):
    def setUp(self):
        # A minimal example of the normalized Compose config. The real renderer
        # is checked by tools/check_databases.py in an explicit integration run.
        self.project = "bfdcheck0123456789abcdef"
        self.folder = ROOT / "example"
        self.config = {
            "name": self.project,
            "networks": {"default": {"name": self.project + "_default", "ipam": {}}},
            "services": {}, "volumes": {},
            "secrets": {k: {"file": str(self.folder / "secrets" / k)} for k in local_env.FILES},
        }
        for owner, host in local_env.DATABASES.items():
            volume = owner + "-data"
            self.config["volumes"][volume] = {"name": self.project + "_" + volume}
            self.config["services"][host] = {
                "image": "postgres:16-alpine@sha256:" + "a" * 64,
                "environment": {"POSTGRES_DB": owner, "POSTGRES_PASSWORD_FILE": "/run/secrets/bootstrap"},
                "volumes": [{"type": "volume", "source": volume, "target": "/var/lib/postgresql/data"}],
                "secrets": [
                    {"source": owner + "_admin", "target": "bootstrap"},
                    {"source": owner + "_app", "target": "application"},
                ],
            }

    def validate(self):
        check_databases.check_config(self.config, self.project, self.folder)

    def test_default_project_with_empty_ipam_is_valid(self):
        self.validate()

    def test_reject_foreign_project_or_shared_resource(self):
        for resource in (self.config, self.config["volumes"]["catalog-data"],
                         self.config["networks"]["default"]):
            name = resource["name"]
            resource["name"] = "other"
            with self.assertRaises(RuntimeError):
                self.validate()
            resource["name"] = name

    def test_reject_published_ports_and_unpinned_images(self):
        service = self.config["services"]["order-db"]
        service["ports"] = [{"published": "5432"}]
        with self.assertRaisesRegex(RuntimeError, "exposure"):
            self.validate()
        del service["ports"]
        service["image"] = "postgres:16-alpine"
        with self.assertRaisesRegex(RuntimeError, "digest"):
            self.validate()

    def test_reject_another_owners_files_or_volume(self):
        service = self.config["services"]["pricing-db"]
        service["secrets"][1]["source"] = "inventory_app"
        with self.assertRaisesRegex(RuntimeError, "secret mapping"):
            self.validate()
        service["secrets"][1]["source"] = "pricing_app"
        service["volumes"][0]["source"] = "inventory-data"
        with self.assertRaisesRegex(RuntimeError, "mount"):
            self.validate()


if __name__ == "__main__":
    unittest.main()
