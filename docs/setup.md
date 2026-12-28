# Development setup

Run these commands from the repository root. Use `python3` if your shell does not provide `python`. The basic checks use the standard library. The [Gaussian process tests](gaussian-process.md#run-the-tests) require the pinned numerical packages. The [storefront tests](storefront.md)
use the Node.js test runner (Node.js 22 or later) and require no packages.
Run `node --test tests/checkout.test.mjs` from the same directory.
Node.js is only needed for these tests.

## 1. Check the basic tools

```sh
python -B tools/check_env.py
python -B tests/test_check_env.py -v
```

The first command requires Python 3.10 or later and Git 2.36 or later for [running hooks directly](https://git-scm.com/docs/git-hook/2.36.0). It prints the detected versions and exits with status 1 if a prerequisite fails. The second command tests success and failure cases with simulated tool responses. Neither command needs Docker or network access.

## 2. Enable publication checks and run the full suite

Follow [the installation instructions](../SECURITY.md) for your operating system. Download the matching Gitleaks archive and keep `GITLEAKS_ARCHIVE` set in the same shell for the commands below.

```sh
python -B tools/guard.py history
python -B -m unittest discover -s tests -v
```

The history scan requires a full clone. The hook tests use a temporary local clone and a local receiver. They skip when `GITLEAKS_ARCHIVE` is missing. Check the test summary for skips before treating a run as complete.

## 3. Check container support when needed

The planned testbed targets a Linux amd64 engine. Choose one of these setups.

- **Windows with WSL 2.** Use Docker Desktop in Linux container mode. Enable integration for the distribution where you run the commands. A second daemon in that distribution is unnecessary.
- **Linux.** Use a local Docker Engine with access to the Docker CLI and the Compose plugin.

```sh
python -B tools/check_env.py --containers
```

The command repeats the basic checks, prints the current Docker context, queries the selected engine for its version and platform, and checks for Compose v2 or later. It does not install software, switch contexts, start containers, or modify WSL.

Use one engine throughout a run. Context names may differ between shells. If you use both Windows and WSL, compare the output of `docker info --format '{{.ID}}'` privately in both shells to confirm they reach the same engine. The script checks only the current shell.

| Symptom | What to check |
|---|---|
| Tool missing | Run the version command in the same shell and check its PATH. |
| Engine unavailable | Check that the selected engine is running, the socket is accessible, and WSL integration is enabled if applicable. |
| Unexpected platform | Inspect the server platform with `docker version`. The check targets native Linux amd64. |
| Compose unavailable | Run `docker compose version` to verify the CLI plugin. |

## Continuous integration

[Repository checks](../.github/workflows/checks.yml) run on pushes and pull requests using Python 3.12 on Ubuntu and Windows. Each job checks out the full history with read-only repository permissions, checks Python and Git, fetches the scanner archive, verifies its checksum and version, scans history, and runs the tests.

Runner preparation and scanner download require network access. The test suite uses local fixtures. CI does not start the store, connect to a Docker daemon, create a cluster, or run fault experiments.
