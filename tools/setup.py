"""Install the local scanner from a verified release and enable Git hooks."""
import argparse
import hashlib
import io
import os
from pathlib import Path
import platform
import subprocess as sp
import tarfile
import tempfile
import zipfile

from guard import BINARY, ROOT, VERSION, git, git_path, require, verify_scanner


# SHA-256 of the upstream Gitleaks release archives, indexed by OS and CPU.
ARCHIVES = {
    "windows_x64": "d29144deff3a68aa93ced33dddf84b7fdc26070add4aa0f4513094c8332afc4e",
    "windows_arm64": "b95f5e4f5c425cedca7ee203d9afd29597e692c4924a12ed42f970537c72cc0f",
    "linux_x64": "551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb",
    "linux_arm64": "e4a487ee7ccd7d3a7f7ec08657610aa3606637dab924210b3aee62570fb4b080",
    "darwin_x64": "dfe101a4db2255fc85120ac7f3d25e4342c3c20cf749f2c20a18081af1952709",
    "darwin_arm64": "b40ab0ae55c505963e365f271a8d3846efbc170aa17f2607f13df610a9aeb6a5",
}


def unpack(archive):
    machine = platform.machine().lower()
    cpu = {"amd64": "x64", "x86_64": "x64", "aarch64": "arm64"}.get(machine, machine)
    target = f"{platform.system().lower()}_{cpu}"
    require(target in ARCHIVES, "unsupported platform")
    data = archive.read_bytes()
    require(hashlib.sha256(data).hexdigest() == ARCHIVES[target],
            f"expected the official Gitleaks {VERSION} archive for {target}")
    if os.name == "nt":
        with zipfile.ZipFile(io.BytesIO(data)) as source:
            return source.read(BINARY)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as source:
        return source.extractfile(BINARY).read()


def check_hooks(switch):
    for name in ("pre-commit", "commit-msg", "pre-push"):
        hook = ROOT / ".githooks" / name
        require(hook.is_file() and os.access(hook, os.X_OK), f"missing or disabled hook {name}")
    current = sp.run(["git", "config", "--get", "core.hooksPath"], cwd=ROOT, capture_output=True)
    require(current.returncode in (0, 1), "could not check existing Git configuration")
    if switch or current.stdout.strip() == b".githooks":
        return
    hooks = git_path("hooks")
    custom = hooks.is_dir() and any(p.is_file() and not p.name.endswith(".sample")
                                   for p in hooks.iterdir())
    require(current.returncode == 1 and not custom,
            "existing hooks detected. Review them before using --switch-hooks")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path, help="Local Gitleaks release ZIP or tar.gz")
    parser.add_argument("--switch-hooks", action="store_true",
                        help="Use the reviewed project hooks instead of existing hooks")
    args = parser.parse_args()
    require(Path(git("rev-parse", "--show-toplevel").decode().strip()).samefile(ROOT),
            "expected a Git checkout")
    check_hooks(args.switch_hooks)
    payload = unpack(args.archive)
    dest = git_path("tools/" + BINARY)
    dest.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        candidate = Path(tmp) / BINARY
        candidate.write_bytes(payload)
        candidate.chmod(0o700)
        verify_scanner(candidate)
        candidate.replace(dest)
    git("config", "--local", "core.hooksPath", ".githooks")
    print(f"Gitleaks {VERSION} verified. Project hooks enabled in this checkout.")


if __name__ == "__main__":
    main()
