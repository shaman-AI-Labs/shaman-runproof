#!/usr/bin/env python3
"""Release boundary check for Shaman RunProof.

1. The tree must contain exactly the files listed in RELEASE_MANIFEST.txt (ignored build/venv dirs excepted).
2. Every listed file is scanned for secrets, private network addresses, home directories and e-mail addresses.
3. Optional private patterns (your own host, user and project names) are read from a file that lives OUTSIDE the
   repository, so the names themselves are never published:
       RUNPROOF_PRIVATE_PATTERNS_FILE=/path/outside/repo/patterns.txt python scripts/release_check.py
   One regular expression per line, case-insensitive; lines starting with # are comments.
4. With --history, every line ever added in the git history and every commit message is scanned too.
Findings are reported as `path: line: finding type` (or pattern number) — never the matched value.
Exit code 0 = clean, 1 = findings (stop the release), 2 = manifest mismatch, 3 = bad private patterns file.
"""
from __future__ import annotations

import os
import pathlib
import re
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
IGNORED_DIRS = {".venv", "__pycache__", ".pytest_cache", "build", "dist", "runproof-demo", ".git"}
IGNORED_SUFFIX = (".egg-info",)

PATTERNS = [
    ("private key block", re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP |ENCRYPTED )?PRIVATE KEY-----")),
    ("AWS access key id", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("Slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("OpenAI-style key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}")),
    ("JWT", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")),
    ("hard-coded secret assignment", re.compile(r"(?i)\b(?:api[_-]?key|secret|token|passwd|password)\b\s*[:=]\s*[\"'][^\"'\s]{12,}[\"']")),
    ("private IPv4 (RFC1918)", re.compile(r"\b(?:10\.\d{1,3}|192\.168|172\.(?:1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}\b")),
    ("tailnet / CGNAT address", re.compile(r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b")),
    ("tailnet hostname", re.compile(r"(?i)\b[a-z0-9-]+\.ts\.net\b")),
    ("home directory path", re.compile(r"/home/[a-z_][a-z0-9_-]*/")),
    ("e-mail address", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    ("dotenv file reference with value", re.compile(r"(?m)^[A-Z][A-Z0-9_]{2,}=(?!\$|postgresql://runproof:runproof)[^\s]{16,}$")),
]
ALLOW = [
    # synthetic, documented throwaway database credentials and example DSNs
    re.compile(r"postgresql://runproof:runproof(?:-ci|-test)?@127\.0\.0\.1"),
    # the public no-reply address used in Co-Authored-By trailers of AI-assisted commits
    re.compile(r"noreply@anthropic\.com"),
    # the public GitHub organization that publishes this project
    re.compile(r"(?:https://)?github\.com/shaman-ai-labs(?:/shaman-runproof)?(?:/[A-Za-z0-9_./#-]*)?"),
]


def tree_files() -> set[str]:
    out = set()
    for p in ROOT.rglob("*"):
        rel = p.relative_to(ROOT)
        if any(part in IGNORED_DIRS or part.endswith(IGNORED_SUFFIX) for part in rel.parts):
            continue
        if p.is_file() or p.is_symlink():
            out.add(rel.as_posix())
    return out


def load_private_patterns() -> list[tuple[str, re.Pattern[str]]]:
    path = os.environ.get("RUNPROOF_PRIVATE_PATTERNS_FILE")
    if not path:
        return []
    pf = pathlib.Path(path).expanduser().resolve()
    if pf == ROOT or ROOT in pf.parents:
        raise SystemExit("release_check: the private patterns file must live OUTSIDE the repository")
    out = []
    for n, raw in enumerate((l.strip() for l in pf.read_text(encoding="utf-8").splitlines() if l.strip() and not l.lstrip().startswith("#")), 1):
        try:
            out.append((f"private pattern #{n}", re.compile(raw, re.IGNORECASE)))
        except re.error:
            print(f"release_check: private pattern #{n} is not a valid regular expression", file=sys.stderr)
            raise SystemExit(3)
    return out


def scan_line(line: str, patterns: list[tuple[str, re.Pattern[str]]]) -> list[str]:
    for a in ALLOW:
        line = a.sub("", line)
    return [kind for kind, rx in patterns if rx.search(line)]


def scan_history(patterns: list[tuple[str, re.Pattern[str]]]) -> int:
    """Scan every added line and every commit message in the whole git history (all refs)."""
    git = ["git", "-C", str(ROOT)]
    log = subprocess.run(git + ["log", "--all", "-p", "--no-color", "--no-ext-diff", "--unified=0", "--format=%x00COMMIT %h%n%B%x00END"],
                         capture_output=True, text=True, errors="replace", check=True).stdout
    findings, commit, in_msg, path = 0, "?", False, "?"
    for line in log.splitlines():
        if line.startswith("\0COMMIT "):
            commit, in_msg, path = line.split(" ", 1)[1], True, "?"
            continue
        if in_msg and "\0END" in line:
            line, in_msg, was_msg = line.split("\0END", 1)[0], False, True
        else:
            was_msg = in_msg
        if was_msg:
            where, text = f"commit {commit} message", line
        elif line.startswith("+++ "):
            path = line[6:] if line.startswith("+++ b/") else line[4:]
            where, text = f"commit {commit} path", path
        elif line.startswith("+") and not line.startswith("+++"):
            where, text = f"commit {commit} {path}", line[1:]
        else:
            continue
        for kind in scan_line(text, patterns):
            print(f"{where}: {kind}")
            findings += 1
    return findings


def main() -> int:
    patterns = PATTERNS + load_private_patterns()
    manifest = [l.strip() for l in (ROOT / "RELEASE_MANIFEST.txt").read_text().splitlines() if l.strip() and not l.startswith("#")]
    listed, present = set(manifest), tree_files()
    rc = 0
    if present - listed or listed - present:
        for f in sorted(present - listed):
            print(f"MANIFEST: not listed but present: {f}")
        for f in sorted(listed - present):
            print(f"MANIFEST: listed but missing: {f}")
        rc = 2
    findings = 0
    for rel in sorted(listed & present):
        p = ROOT / rel
        if p.is_symlink():
            print(f"{rel}: symbolic link in release tree")
            findings += 1
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            print(f"{rel}: binary file (review manually)")
            findings += 1
            continue
        for no, line in enumerate(text.splitlines(), 1):
            scrubbed = line
            for kind in scan_line(scrubbed, patterns):
                print(f"{rel}:{no}: {kind}")
                findings += 1
    print(f"checked {len(listed & present)} files: {findings} finding(s)" + (", manifest mismatch" if rc == 2 else ""))
    if "--history" in sys.argv[1:]:
        h = scan_history(patterns)
        print(f"checked git history: {h} finding(s)")
        findings += h
    return 1 if findings else rc


if __name__ == "__main__":
    sys.exit(main())
