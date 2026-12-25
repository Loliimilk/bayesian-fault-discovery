# Publication checks

Review the files in `.githooks/`, `tools/guard.py`, and `tools/setup.py` before enabling them. Each clone needs its own setup. Use Git, Python 3.10 or later, and the [Gitleaks 8.30.1 release](https://github.com/gitleaks/gitleaks/releases/tag/v8.30.1).

## Enable the hooks

Download the original ZIP for Windows or tar.gz for Linux or macOS. Choose x64 or arm64 for your machine. Keep the archive outside the checkout. Run one of these examples from the repository root, adjusting the path as needed.

Windows x64, in PowerShell

```powershell
$env:GITLEAKS_ARCHIVE = (Resolve-Path ../gitleaks_8.30.1_windows_x64.zip).Path
python -B tools/setup.py $env:GITLEAKS_ARCHIVE
python -B tools/guard.py history
python -B tests/test_guard.py -v
```

Linux x64, in a shell

```sh
export GITLEAKS_ARCHIVE=../gitleaks_8.30.1_linux_x64.tar.gz
python3 -B tools/setup.py "$GITLEAKS_ARCHIVE"
python3 -B tools/guard.py history
python3 -B tests/test_guard.py -v
```

The installer verifies the archive SHA-256 and executable version, then places the scanner in the local Git directory. It sets `core.hooksPath` to `.githooks` for this checkout only. Existing hooks or a different configured path stop setup. If you have reviewed both sets and want to switch, repeat the setup command with `--switch-hooks`. Your old hook files remain in place and stop running while the project path is active.

The tests use a disposable clone, synthetic inputs, and a dry run against a local receiver. They need a Git version with `git hook run` support and the archive path in `GITLEAKS_ARCHIVE`. If this variable is missing, the tests are skipped.

## What gets checked

| Hook | Input |
|---|---|
| `pre-commit` | All staged file names and contents, including forced additions and earlier staged versions hidden by working tree edits |
| `commit-msg` | The proposed commit message |
| `pre-push` | Destination refs, outgoing commits and all file versions and messages reachable from local refs and HEAD |

The checks block restricted paths, binary content, files over 1 MiB, non-UTF-8 text, personal paths, email addresses in content, and selected locale markers. Gitleaks scans temporary copies of the text. Findings are suppressed in hook output. A missing scanner or a failed scan blocks the operation. Full history checks require a complete clone. Only regular files, commits and lightweight tags are supported.

Use `python -B tools/guard.py index` to check staged files and `python -B tools/guard.py history` to review history. Untracked files are outside both scans.

## Local privacy settings

In a standard checkout, add optional private rules under `.git/`. Keep both files out of version control.

- `private-terms` contains one term per line. Matching is case-insensitive at English letter boundaries.
- `publisher-id` contains one UTF-8 line in the form `Name <address>`. This optional setting requires the same author and committer for every checked revision. Use it only for a single-publisher history.

Git stores the author and committer publicly when you publish a repository. Review your configured identity, staged changes and destination before pushing. Local hooks can be bypassed and pattern matching can miss secrets. If a credential was exposed, revoke it promptly and review all affected revisions before publishing again.
