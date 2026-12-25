"""Check development tools without changing Git, Docker, or WSL settings."""
import argparse
import re
import subprocess
import sys


class CheckError(Exception):
    """A prerequisite is missing or incompatible."""


def read(command, hint):
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=15)
    except FileNotFoundError:
        raise CheckError(f"{command[0]} was not found on PATH. {hint}") from None
    except subprocess.TimeoutExpired:
        raise CheckError(f"{' '.join(command[:2])} timed out after 15 seconds. {hint}") from None
    except (OSError, UnicodeError):
        raise CheckError(f"Could not run {command[0]}. {hint}") from None
    if result.returncode or not result.stdout.strip():
        raise CheckError(f"{' '.join(command[:2])} failed. {hint}")
    return result.stdout.strip()


def check_base():
    if sys.version_info[:2] < (3, 10):
        raise CheckError("Use Python 3.10 or later.")
    print("Python", sys.version.split()[0])
    version = read(["git", "--version"], "Install Git 2.36 or later.")
    match = re.match(r"git version (\d+)\.(\d+)", version)
    if not match or tuple(map(int, match.groups())) < (2, 36):
        raise CheckError("Use Git 2.36 or later for git hook run.")
    print("Git", version.removeprefix("git version "))


def check_containers():
    context = read(["docker", "context", "show"], "Check your Docker CLI configuration.")
    print("Docker context", context)
    server = read(
        ["docker", "version", "--format", "{{.Server.Version}} {{.Server.Os}}/{{.Server.Arch}}"],
        "Check that the selected engine is running and accessible.",
    )
    version, _, platform = server.partition(" ")
    if not re.match(r"^\d+\.\d+", version) or not platform:
        raise CheckError("Could not read the Docker Engine version and platform.")
    print("Docker Engine", version, platform)
    if platform != "linux/amd64":
        raise CheckError("The reference testbed requires a linux/amd64 engine.")
    compose = read(["docker", "compose", "version", "--short"], "Install the Docker Compose plugin.")
    match = re.match(r"^v?(\d+)\.\d+", compose)
    if not match or int(match.group(1)) < 2:
        raise CheckError("Use Docker Compose v2 or later.")
    print("Docker Compose", compose)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--containers", action="store_true",
                        help="also check the active Docker context, engine, and Compose")
    args = parser.parse_args(argv)
    try:
        check_base()
        if args.containers:
            check_containers()
    except CheckError as error:
        print(f"Check failed. {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
