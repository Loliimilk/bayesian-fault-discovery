"""Fetch and verify the optional Linux amd64 Chaos Mesh chart without a cluster."""
from collections import Counter
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

from bootstrap_kind import BIN, CONTEXT, ROOT, CheckError, digest, require
from toolchain import architecture, pins, verify


VERSION = "2.8.10"
RELEASE = "chaos-mesh"
SPACE = "bfd-chaos"
CRDS = frozenset(name + ".chaos-mesh.org" for name in (
    "awschaos", "azurechaos", "blockchaos", "dnschaos", "gcpchaos", "httpchaos",
    "iochaos", "jvmchaos", "kernelchaos", "networkchaos", "physicalmachinechaos",
    "physicalmachines", "podchaos", "podhttpchaos", "podiochaos", "podnetworkchaos",
    "remoteclusters", "schedules", "statuschecks", "stresschaos", "timechaos", "workflownodes", "workflows",
))
CHART = ROOT / "build" / "charts" / f"chaos-mesh-{VERSION}.tgz"
URL = "https://charts.chaos-mesh.org/" + CHART.name
CHART_SHA = "c0662f5bb277e6b77049486b500fd0ea5017637af5641738ffc108b0c6972028"
VALUES = ROOT / "infra/chaos/values.yaml"
VALUES_SHA = "570c2cc323c091659ff848836a6278ed835b6d740647288429ea88496bd2443a"
CONTROLLER = "chaos-controller-manager"
DAEMON = "chaos-daemon"
REGISTRY = "ghcr.io/chaos-mesh/"
IMAGES = {
    CONTROLLER: f"{REGISTRY}chaos-mesh:v{VERSION}@sha256:1bb004def7fd780bd2d6e926dd09d737ca4b19832ed4a51c6daaa7dcba4bf1bd",
    DAEMON: f"{REGISTRY}chaos-daemon:v{VERSION}@sha256:6a41fb68faebc2a5d98c23b54ddd48b6293bfcb930e95eab7c78997df808bde6",
}


def checked(path, expected):
    require(path.is_file() and not path.is_symlink() and digest(path) == expected,
            f"Missing, linked or unverified {path.name}")


def prepare(source=None):
    """Only publish verified bytes, never replace an existing file."""
    require(CHART.parent.resolve() == CHART.parent, "Linked chart directory")
    CHART.parent.mkdir(parents=True, exist_ok=True)
    if CHART.exists() or CHART.is_symlink():
        checked(CHART, CHART_SHA)
        if source is not None:
            checked(source, CHART_SHA)
        return
    with tempfile.TemporaryDirectory(dir=CHART.parent) as tmp:
        staged = Path(tmp) / CHART.name
        if source is None:
            subprocess.run(["curl", "--disable", "--fail", "--silent", "--show-error", "--location",
                            "--proto", "=https", "--proto-redir", "=https", "--max-time", "90",
                            "--max-filesize", "8388608", "--output", str(staged), URL], check=True, timeout=100)
        else:
            checked(source, CHART_SHA)
            shutil.copyfile(source, staged)
        checked(staged, CHART_SHA)
        os.link(staged, CHART)


def helm(args, *, lab=None, timeout=90):
    # Ignore ambient Helm drivers, API overrides, impersonation and debug output.
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HELM_", "KUBE"))}
    cmd = [str(BIN / "helm"), *args, "--namespace", SPACE]
    if lab is not None:
        cmd.extend(["--kubeconfig", str(lab.config), "--kube-context", CONTEXT])
    else:
        require(args[0] == "template", "Live Helm operations require the locked lab")
        env["KUBECONFIG"] = os.devnull
    # Helm can print generated TLS material. Never log the rendered manifest.
    result = subprocess.run(cmd, capture_output=True, timeout=timeout, env=env)
    if result.returncode:
        raise CheckError(f"Helm {args[0]} failed. Inspect the chart or existing lab before retrying.")
    return result.stdout.decode()


def check_render(text):
    """Sanity-check the pinned templates without persisting Secret data."""
    kinds = Counter(re.findall(r"^kind: (\S+)", text, re.M))
    images = re.findall(r"^[ \t]+image: (\S+)", text, re.M)
    require(sorted(images) == sorted(IMAGES.values()) and kinds["Deployment"] == kinds["DaemonSet"] == 1,
            "Expected only the pinned controller and daemon images")
    definitions = set(re.findall(r"^  name: ([a-z]+\.chaos-mesh\.org)$", text, re.M))
    require(definitions == CRDS and kinds["CustomResourceDefinition"] == len(CRDS)
            and not kinds["NetworkChaos"],
            "Unexpected Chaos Mesh resource definitions")
    return dict(sorted(kinds.items()))


def render():
    require(CHART.resolve() == CHART and VALUES.resolve() == VALUES, "Linked chart or values")
    checked(CHART, CHART_SHA)
    checked(VALUES, VALUES_SHA)
    return check_render(helm(["template", RELEASE, str(CHART), "--values", str(VALUES), "--include-crds",
                              "--kube-version", pins()["KUBERNETES_VERSION"].removeprefix("v")]))


def setup(source=None):
    architecture()
    verify(pins())
    prepare(source)
    return render()
