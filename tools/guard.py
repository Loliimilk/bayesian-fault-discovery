"""Check the index, a proposed message, or every reachable Git snapshot."""
import os
from pathlib import Path
import re
import subprocess as sp
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
VERSION = "8.30.1"
BINARY = "gitleaks.exe" if os.name == "nt" else "gitleaks"
DENIED = re.compile(
    r"(?i)(?:^|/)(?:\.env(?!\.example$)[^/]*|\.envrc|\.git-credentials|\.npmrc|\.netrc|"
    r"\.pgpass|\.kube|\.ssh|\.aws|\.docker|\.validation|\.venv|\.idea|\.vscode|"
    r"private|credentials[^/]*|secrets?|kubeconfig[^/]*|id_(?:rsa|ed25519|ecdsa)[^/]*|"
    r"artifacts|runs|reports|results|data|backups|screenshots|output|node_modules|__pycache__)(?:/|$)"
    r"|\.(?:key|pem|crt|cer|der|p12|pfx|ppk|kdbx|jks|log|sql|db|sqlite\w*|dump|backup|"
    r"bak|zip|bundle|vhdx|tar|gz|tgz|rar|7z|har|pcap\w*|tfstate\w*|tfvars|kubeconfig|"
    r"jsonl|ndjson|csv|docx?|pptx?|xlsx?|pdf|local|secret|token|pyc)$"
)
PRIVATE = re.compile(
    r"(?i)[\u0400-\u052f\u2de0-\u2dff\ua640-\ua69f\u20bd]|"
    r"\b[a-z]:[\\/]|/(?:home|users|mnt/[a-z])/[^/\s]+|"
    r"[\w.+-]+@[\w.-]+\.[a-z]{2,}\b|://[^/\s]+:[^/\s]+@"
)


def git(*args):
    return sp.check_output(["git", "--no-replace-objects", *args], cwd=ROOT, stderr=sp.PIPE)


def git_path(name):
    return ROOT / git("rev-parse", "--git-path", name).decode().strip()


def require(condition, reason):
    if not condition:
        raise SystemExit(f"Blocked: {reason}")


def entries(tree=None):
    raw = git("ls-tree", "-rz", tree) if tree else git("ls-files", "-sz")
    for item in raw.split(b"\0"):
        if not item:
            continue
        meta, name = item.split(b"\t", 1)
        mode, second, third = meta.decode().split()
        require(mode in ("100644", "100755"), "links and submodules require review")
        if not tree:
            require(third == "0", "unresolved index")
        yield name.decode(), third if tree else second


def objects(ids, kind):
    """Keep process startup independent of the number of files."""
    if not ids:
        return
    with sp.Popen(["git", "--no-replace-objects", "cat-file", "--batch"], cwd=ROOT, stdin=sp.PIPE,
                  stdout=sp.PIPE, stderr=sp.DEVNULL) as reader:
        for oid in ids:
            reader.stdin.write(oid.encode() + b"\n")
            reader.stdin.flush()
            actual, obj_type, size = reader.stdout.readline().split()
            require(actual.decode() == oid and obj_type == kind, "unexpected Git object")
            require(int(size) <= 1024 * 1024, "large object requires review")
            data = reader.stdout.read(int(size))
            require(len(data) == int(size) and reader.stdout.read(1) == b"\n", "incomplete Git object")
            yield oid, data
        reader.stdin.close()
        require(reader.wait() == 0, "could not read Git objects")


def check_identity(line, expected):
    identity, timestamp, zone = line.rsplit(b" ", 2)
    require(identity == expected and timestamp.isdigit() and len(zone) == 5,
            "unexpected author or committer")


def snapshots(action):
    identity_path = git_path("publisher-id")
    expected = identity_path.read_bytes().strip() if identity_path.exists() else None
    if expected is not None and action in ("index", "message"):
        for field in ("GIT_AUTHOR_IDENT", "GIT_COMMITTER_IDENT"):
            check_identity(git("var", field).strip(), expected)
    if action == "message":
        yield None, Path(sys.argv[2]).read_bytes()
        return
    trees = [None]
    if action in ("history", "push"):
        require(git("rev-parse", "--is-shallow-repository").strip() == b"false", "fetch full history")
        tips = ["--all", "HEAD"]
        if action == "push":
            for line in sys.stdin.buffer:
                _, raw_oid, destination, _ = line.split()
                oid = raw_oid.decode("ascii")
                yield None, destination
                if oid.strip("0"):
                    require(git("cat-file", "-t", oid).strip() == b"commit", "push commits or lightweight tags only")
                    tips.append(oid)
        for ref in git("for-each-ref", "--format=%(refname)").splitlines():
            yield None, ref
        for tag in git("for-each-ref", "--format=%(objecttype)", "refs/tags").splitlines():
            require(tag == b"commit", "only lightweight tags are supported")
        trees = set()
        commits = git("rev-list", *tips).decode().splitlines()
        for _, raw in objects(commits, b"commit"):
            header, msg = raw.split(b"\n\n", 1)
            if expected is not None:
                for field in (b"author ", b"committer "):
                    identities = [line[len(field):] for line in header.splitlines() if line.startswith(field)]
                    require(len(identities) == 1, "invalid commit metadata")
                    check_identity(identities[0], expected)
            trees.add(header.splitlines()[0].split()[1].decode())
            yield None, msg
    seen = set()
    for tree in trees:
        for path, oid in entries(tree):
            require(not DENIED.search(path) and "\\" not in path, "restricted path")
            yield None, path.encode()
            seen.add(oid)
    yield from objects(seen, b"blob")


def verify_scanner(binary):
    require(binary.is_file(), "install Gitleaks before continuing")
    result = sp.run([binary, "version"], capture_output=True)
    require(result.returncode == 0 and result.stdout.strip() == VERSION.encode(),
            "unexpected Gitleaks version")


def check(action):
    scanner = git_path("tools/" + BINARY)
    verify_scanner(scanner)
    local = git_path("private-terms")
    terms = local.read_text(encoding="utf-8-sig").splitlines() if local.exists() else []
    patterns = [re.compile(r"(?<![a-z])" + re.escape(t.strip()) + r"(?![a-z])", re.I)
                for t in terms if t.strip()]
    env = {k: v for k, v in os.environ.items() if not k.startswith("GITLEAKS_")}
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        metadata = set()
        count = 0
        for oid, data in snapshots(action):
            require(b"\0" not in data, "binary data requires review")
            text = data.decode("utf-8")
            require(not PRIVATE.search(text) and not any(p.search(text) for p in patterns),
                    "privacy or localization check failed")
            if oid:
                (folder / (oid + ".txt")).write_bytes(data)
                count += 1
            else:
                metadata.add(text)
        (folder / "metadata.txt").write_text("\n".join(sorted(metadata)), encoding="utf-8")
        result = sp.run([scanner, "dir", ".", "--ignore-gitleaks-allow", "--no-banner",
                         "--no-color", "--redact=100"], cwd=folder, env=env, capture_output=True)
        require(result.returncode == 0, "Gitleaks flagged content or could not complete its scan")
    print(f"Checked {action}: {count} unique file versions plus metadata.")


if __name__ == "__main__":
    try:
        require(len(sys.argv) > 1 and sys.argv[1] in {"index", "message", "push", "history"}, "unknown check")
        check(sys.argv[1])
    except (OSError, UnicodeError, sp.SubprocessError, ValueError, IndexError):
        sys.exit("Blocked: incomplete scan. Check Git, UTF-8 input, and scanner installation.")
