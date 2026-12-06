"""Check Git paths and content without printing matched values."""

import fnmatch
import hashlib
from pathlib import Path
import re
import subprocess
import sys


SIGNATURES = {
    "private key": rb"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY(?: BLOCK)?-----",
    "provider token": rb"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[\w]{20,}|sk-[\w-]{20,}|vk1\.[\w.-]{20,}|xox[baprs]-[\w-]{16,}|AKIA[A-Z0-9]{16})\b",
    "JWT": rb"\beyJ[\w-]{8,}\.eyJ[\w-]{8,}\.[\w-]{12,}\b",
    "literal credential": rb"""(?ix)(?:\b(?:access_token|refresh_token|api_key|password|client_secret|authorization|cookie|secret|token)\b["']?\s*[:=]\s*["']|\bBearer\s+)(?!(?:synthetic(?:-token)?|another-token|bad\\nvalue)["'])[a-z0-9_./+~=-]{8,}""",
    "credential in URL": rb"(?i)https?://[^\s/:@]+:[^\s/@]+@",
    "email address": rb"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b",
}

PUBLIC_ATTRIBUTION = {
    "VKAPI/LICENSE",
}


# Checked fixtures that deliberately look like credentials.
TEST_JWT_SHA256 = "243485a275ef24a0d69ee9654cbc10e220504af0c343909fe96efe43ed312c4f"
TEST_URLS = {
    b"https://" b"user:secret@" b"audio.example.test/a",
    b"https://" b"user:pass@" b"pu.vk.ru/upload",
    b"https://" b"user:secret@" b"qr.vk.ru/ca",
    b"https://" b"user:secret@" b"images.example.test/a.jpg",
    b"https://" b"user:pass@" b"images.example.test/cover.jpg",
    b"https://" b"user@" b"a.vkuseraudio.ru/a.mp3",
}


def git(*args):
    return subprocess.check_output(("git",) + args)


def paths(*args):
    return (path.decode("utf-8") for path in git(*args).split(b"\0") if path)


def inspect(path, content):
    name = Path(path).name.lower()
    if any(fnmatch.fnmatchcase(name, pattern) for pattern in PRIVATE_FILES):
        print("{}: private data file".format(path), file=sys.stderr)
        return True

    if path.startswith("VKAPI/src/"):
        for url in TEST_URLS:
            content = content.replace(b'"' + url + b'"', b'""')

    findings = False
    for label, pattern in SIGNATURES.items():
        if label == "email address" and path in PUBLIC_ATTRIBUTION:
            continue
        for match in re.finditer(pattern, content):
            if (path == "VKAPI/src/upstream/diagnostics.rs" and label == "JWT"
                    and hashlib.sha256(match.group()).hexdigest() == TEST_JWT_SHA256):
                continue
            line = content.count(b"\n", 0, match.start()) + 1
            print("{}:{}: {}".format(path, line, label), file=sys.stderr)
            findings = True
    return findings


def main():
    mode = sys.argv[1]
    findings = []
    if mode == "index":
        for role in ("GIT_AUTHOR_IDENT", "GIT_COMMITTER_IDENT"):
            identity = git("var", role)
            if not re.search(rb"<[^<>@]+@users\.noreply\.github\.com>", identity):
                print("{}: configure a GitHub noreply email".format(role), file=sys.stderr)
                findings.append(True)
        for path in paths("diff", "--cached", "--name-only", "--diff-filter=ACMRT", "-z"):
            findings.append(inspect(path, git("show", ":" + path)))
    elif mode == "worktree":
        for path in paths("ls-files", "-co", "--exclude-standard", "-z"):
            if Path(path).is_file():
                findings.append(inspect(path, Path(path).read_bytes()))
    elif mode == "history":
        for commit in git("rev-list", "--all", "--reflog").decode().splitlines():
            metadata = git("show", "-s", "--format=%ae%n%ce", commit).splitlines()
            if any(not email.endswith(b"@users.noreply.github.com") for email in metadata):
                print("{}: personal email in Git metadata".format(commit[:12]), file=sys.stderr)
                findings.append(True)
            for path in paths("ls-tree", "-r", "--name-only", "-z", commit):
                findings.append(inspect(path, git("show", commit + ":" + path)))
    else:
        raise SystemExit("Expected index, worktree or history.")
    return int(any(findings))


# Basename patterns are shared with Git's ignore rules.
PRIVATE_FILES = tuple(
    line for line in Path(".gitignore").read_text(encoding="utf-8-sig").splitlines()
    if line and not line.startswith("#") and "/" not in line
)


if __name__ == "__main__":
    sys.exit(main())
