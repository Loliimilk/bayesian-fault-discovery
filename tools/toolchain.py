"""Install the pinned Linux amd64 clients into a new project-local directory."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import platform
import re
import shutil
import subprocess
import tarfile
import tempfile

from check_env import CheckError, read


ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / "build/toolchain/linux-amd64"
CLIENTS = ("kind", "kubectl", "helm")
VERSIONS = {name + "_VERSION" for name in ("KIND", "KUBECTL", "KUBERNETES", "HELM", "DOCKER_ENGINE")}
HASHES = {name + "_LINUX_AMD64_SHA256" for name in ("KIND", "KUBECTL", "HELM")}
HELM_BINARY = "HELM_LINUX_AMD64_BINARY_SHA256"


def expect(label, actual, expected):
    if actual != expected:
        raise CheckError(f"{label} expected {expected}, found {actual}")


def pins(path=ROOT / "ops/versions.env"):
    values = {}
    for line in path.read_text(encoding="ascii").splitlines():
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if not sep or key in values:
            raise CheckError("Invalid or duplicate toolchain setting")
        values[key] = value
    if values.keys() != VERSIONS | HASHES | {HELM_BINARY, "KIND_NODE_IMAGE"}:
        raise CheckError("Unexpected toolchain settings")
    for key in VERSIONS:
        prefix = "" if key == "DOCKER_ENGINE_VERSION" else "v"
        if not re.fullmatch(prefix + r"[0-9]+\.[0-9]+\.[0-9]+", values[key]):
            raise CheckError(f"Invalid {key}")
    for key in HASHES | {HELM_BINARY}:
        if not re.fullmatch("[0-9a-f]{64}", values[key]):
            raise CheckError(f"Invalid {key}")
    version = values["KUBERNETES_VERSION"]
    expect("kubectl pin", values["KUBECTL_VERSION"], version)
    if not re.fullmatch(re.escape(f"kindest/node:{version}@sha256:") + "[0-9a-f]{64}", values["KIND_NODE_IMAGE"]):
        raise CheckError(f"Expected a digest-pinned kindest/node for {version}")
    return values


def architecture():
    system, arch = platform.system(), platform.machine().lower()
    expect("OS", system, "Linux")
    expect("Architecture", arch, "x86_64")


def sources(p):
    helm = f"helm-{p['HELM_VERSION']}-linux-amd64.tar.gz"
    return {
        "kind": f"https://github.com/kubernetes-sigs/kind/releases/download/{p['KIND_VERSION']}/kind-linux-amd64",
        "kubectl": f"https://dl.k8s.io/release/{p['KUBECTL_VERSION']}/bin/linux/amd64/kubectl",
        "helm": f"https://get.helm.sh/{helm}",
    }


def digest(path):
    checksum = sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(chunk)
    return checksum.hexdigest()


def unpack_helm(archive, target):
    with tarfile.open(archive, "r:gz") as bundle:
        entries = [item for item in bundle if item.name == "linux-amd64/helm"]
        if len(entries) != 1 or not entries[0].isfile() or not 0 < entries[0].size <= 256 * 1024**2:
            raise CheckError("Expected one regular Helm executable")
        with bundle.extractfile(entries[0]) as source, target.open("xb") as dest:
            shutil.copyfileobj(source, dest)


def client_version(name, path):
    args = {"kind": ["version"], "kubectl": ["version", "--client", "-o", "json"],
            "helm": ["version", "--template", "{{.Version}}"]}
    output = read([str(path), *args[name]], f"Check the {name} executable")
    if name == "kubectl":
        client = json.loads(output)["clientVersion"]
        expect("kubectl platform", client["platform"], "linux/amd64")
        return client["gitVersion"]
    if name == "kind":
        parts = output.split()
        if len(parts) < 3 or parts[0] != "kind" or parts[-1] != "linux/amd64":
            raise CheckError("Unexpected kind version or platform")
        return parts[1]
    return output


def verify(p, folder=BIN):
    # Verify all three files before executing any of them.
    for name in CLIENTS:
        path = folder / name
        if not path.is_file() or path.is_symlink():
            raise CheckError(f"Missing regular file for {name}. Run tools/toolchain.py")
        key = HELM_BINARY if name == "helm" else name.upper() + "_LINUX_AMD64_SHA256"
        version = p[name.upper() + "_VERSION"]
        expect(f"{name} {version} SHA-256", digest(path), p[key])
    for name in CLIENTS:
        version = client_version(name, folder / name)
        expect(name, version, p[name.upper() + "_VERSION"])
        print(name, version, "SHA-256 verified")


def install(p, cache=None, folder=BIN):
    if folder.is_symlink():
        raise CheckError("Refusing a linked toolchain directory")
    if folder.exists():
        verify(p, folder)
        return
    folder.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=folder.parent) as tmp:
        stage = Path(tmp) / "bin"
        stage.mkdir()
        for name, url in sources(p).items():
            filename = url.rsplit("/", 1)[1]
            if cache is None:
                source = Path(tmp) / filename
                subprocess.run(["curl", "--disable", "--fail", "--silent", "--show-error", "--location",
                                "--proto", "=https", "--proto-redir", "=https", "--max-time", "180",
                                "--retry", "2", "--output", str(source), url], check=True, timeout=600)
            else:
                source = cache / filename
            if not source.is_file() or source.is_symlink():
                raise CheckError(f"Missing regular artifact {filename}")
            expect(filename + " SHA-256", digest(source), p[name.upper() + "_LINUX_AMD64_SHA256"])
            target = stage / name
            if name == "helm":
                unpack_helm(source, target)
            else:
                shutil.copyfile(source, target)
            target.chmod(0o755)
        verify(p, stage)
        stage.rename(folder)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--from-dir", type=Path, help="Use local release files without downloading")
    args = parser.parse_args()
    try:
        architecture()
        install(pins(), args.from_dir)
    except (CheckError, OSError, subprocess.SubprocessError, tarfile.TarError, ValueError, KeyError) as exc:
        print("Installation failed.", exc if isinstance(exc, CheckError) else type(exc).__name__)
        return 1
    print("Verified clients in build/toolchain/linux-amd64")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
