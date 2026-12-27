"""Offline Kind lifecycle tests. No Docker socket or Kubernetes API required."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import bootstrap_kind as bk


class LabTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.lab = bk.Lab("default", bk.pins(), Path(tmp.name))
        self.inventory = "other-id other-control-plane other"
        self.engine = "engine-id"
        self.image = "image-id"
        self.active = bk.CONTEXT
        self.uid = "namespace-id"
        self.phase = "Active"
        self.calls = []
        self.mock("builtins.print")
        self.mock("bootstrap_kind.subprocess.run", side_effect=self.ps)
        self.kind = self.mock("bootstrap_kind.command", side_effect=self.mutate)
        self.check = self.mock("bootstrap_kind.check_cluster")
        self.mock("bootstrap_kind.read", side_effect=self.read)

    def mock(self, name, **kwargs):
        mocking = patch(name, **kwargs)
        self.addCleanup(mocking.stop)
        return mocking.start()

    def ps(self, args, **kwargs):
        self.assertEqual(args[:6], ["docker", "--context", "default", "ps", "-a", "--no-trunc"])
        self.assertTrue(kwargs["check"])
        return subprocess.CompletedProcess(args, 0, stdout=self.inventory)

    def mutate(self, args):
        self.assertEqual(args[0], str(bk.BIN / "kind"))
        self.assertEqual(args[args.index("--name") + 1], "bfd-lab")
        self.assertEqual(args[args.index("--kubeconfig") + 1], str(self.lab.config))
        if args[1:3] == ["create", "cluster"]:
            self.assertEqual(args[args.index("--image") + 1], bk.pins()["KIND_NODE_IMAGE"])
            self.assertEqual(args[args.index("--config") + 1], str(bk.SPEC))
            self.assertIn("--retain", args)
            self.inventory += "\nnode-id bfd-lab-control-plane bfd-lab"
            self.lab.config.write_text("test data")
        else:
            self.assertEqual(args[1:3], ["delete", "cluster"])
            self.inventory = self.inventory.splitlines()[0]

    def read(self, args, hint):
        if args[0] == "docker":
            self.assertEqual(args[1:3], ["--context", "default"])
            if args[3] == "info":
                return self.engine
            if args[3] == "image":
                self.assertEqual(args[-1], self.lab.image)
                return "image-id"
            self.assertEqual(args[3:5], ["container", "inspect"])
            return self.image
        self.assertEqual(args[:3], [str(bk.BIN / "kubectl"), "--kubeconfig", str(self.lab.config)])
        if args[3:] == ["config", "current-context"]:
            return self.active
        self.assertEqual(args[3:6], ["--context", "kind-bfd-lab", "--request-timeout=10s"])
        self.assertEqual(args[7:], ["namespace", "bfd-store", "-o", "json"])
        self.calls.append(args[6])
        return json.dumps({"metadata": {"name": "bfd-store", "uid": self.uid},
                           "status": {"phase": self.phase}})

    def test_create_and_repeat_without_mutation(self):
        self.lab.run("up")
        state = self.lab.owner.read_bytes()
        self.assertNotIn(b"test data", state)
        self.lab.run("up")
        self.lab.run("status")
        self.assertEqual(self.calls, ["create", "get", "get"])
        self.assertEqual(self.lab.owner.read_bytes(), state)
        self.kind.assert_called_once()
        self.assertEqual(self.check.call_count, 3)

    def test_delete_is_scoped_and_preserves_other_nodes(self):
        other = self.inventory
        self.lab.run("up")
        self.lab.run("delete")
        self.assertEqual(self.inventory, other)
        self.assertFalse(self.lab.owner.exists())
        self.assertFalse(self.lab.config.exists())

    def test_delete_requires_confirmation(self):
        with patch.object(sys, "argv", ["bootstrap", "delete", "--context", "default"]), \
                patch("sys.stderr"), self.assertRaises(SystemExit) as error:
            bk.main()
        self.assertEqual(error.exception.code, 2)
        self.kind.assert_not_called()

    def test_refuse_collisions_even_if_stopped(self):
        for row in ["id bfd-lab-control-plane bfd-lab", "id bfd-lab-control-plane ",
                    "id stray bfd-lab", "id bfd-lab-control-plane other"]:
            self.inventory = row
            for action in ["up", "delete", "status"]:
                with self.assertRaises(bk.CheckError):
                    self.lab.run(action)
        self.kind.assert_not_called()
        self.assertFalse(self.calls)

    def test_no_implicit_creation(self):
        self.inventory = ""
        for action in ["status", "delete"]:
            with self.assertRaises(bk.CheckError):
                self.lab.run(action)
        self.lab.config.touch()
        with self.assertRaises(bk.CheckError):
            self.lab.run("up")
        self.kind.assert_not_called()

    def test_refuse_drift_before_deletion(self):
        self.lab.run("up")
        for field in ["engine", "uid", "image", "active", "phase"]:
            with self.subTest(field=field), patch.object(self, field, "changed"), \
                    self.assertRaises(bk.CheckError):
                self.lab.run("delete")
        for replacement in ["", "new-id bfd-lab-control-plane bfd-lab",
                            self.inventory + "\nid extra bfd-lab"]:
            with patch.object(self, "inventory", replacement), self.assertRaises(bk.CheckError):
                self.lab.run("delete")
        self.lab.config.write_text("changed")
        with self.assertRaises(bk.CheckError):
            self.lab.run("delete")
        self.kind.assert_called_once()

    def test_wrong_context_before_namespace_creation(self):
        self.active = "other"
        with self.assertRaisesRegex(bk.CheckError, "context"):
            self.lab.run("up")
        self.check.assert_not_called()
        self.assertFalse(self.calls)

    def test_incomplete_creation_is_never_adopted(self):
        self.check.side_effect = bk.CheckError("node not ready")
        with self.assertRaisesRegex(bk.CheckError, "ready"):
            self.lab.run("up")
        self.assertFalse(self.lab.owner.exists())
        self.assertFalse(self.calls)
        for action in ["up", "delete"]:
            with self.assertRaisesRegex(bk.CheckError, "Unowned"):
                self.lab.run(action)
        self.kind.assert_called_once()

    def test_inventory_error_never_means_empty(self):
        with patch.object(bk.subprocess, "run", side_effect=subprocess.TimeoutExpired("docker", 15)), \
                self.assertRaises(subprocess.TimeoutExpired):
            self.lab.run("up")
        self.kind.assert_not_called()

    def test_node_changed_after_validation(self):
        self.lab.run("up")
        with patch.object(self.lab, "nodes", side_effect=[["node-id"], ["replacement"]]), \
                self.assertRaisesRegex(bk.CheckError, "changed"):
            self.lab.run("delete")
        self.kind.assert_called_once()

    def test_unconfirmed_deletion_keeps_state(self):
        self.lab.run("up")
        self.kind.side_effect = None
        with self.assertRaisesRegex(bk.CheckError, "still present"):
            self.lab.run("delete")
        self.assertTrue(self.lab.owner.exists())
        self.assertTrue(self.lab.config.exists())


if __name__ == "__main__":
    unittest.main()
