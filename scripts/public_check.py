"""Check staged Git objects without printing matched content or file names."""

import re
import subprocess
import sys


def git(*args):
    return subprocess.check_output(["git", *args])


allowed = re.compile(
    r"(?:\.gitignore|\.dockerignore|\.devcontainer/devcontainer\.json|\.github/workflows/checks\.yml|"
    r"README\.md|SECURITY\.md|Makefile|Dockerfile|compose\.yaml|ruff\.toml|"
    r"requirements(?:-test)?\.(?:txt|lock)|(?:app|tests|scripts)/[\w-]+\.py|"
    r"docs/[a-z-]+\.md|tests/push-worker\.mjs|ui/(?:index\.html|campus\.js|sw\.js|campus\.css))"
)
rules = {
    "identity number": r"(?<![\w])\d{9}(?![\w])",
    "email": r"(?i)\b[a-z0-9._%+-]+@(?!companion\.invalid\b)[a-z0-9-]+(?:\.[a-z0-9-]+)+",
    "phone": r"(?<!\w)(?:\+972[- ]?|0)5\d[- ]?\d{3}[- ]?\d{4}(?!\w)",
    "personal path": r"/(?:Users|home)/[^/\s]+/",
    "private link": r"(?i)[?&](?:key|code|username|token|auth|authToken|session|password|secret)=",
}
errors = []
files = git("ls-files", "-z", "--stage").split(b"\0")
for number, entry in enumerate(files, 1):
    if not entry:
        continue
    meta, name = entry.split(b"\t", 1)
    mode, sha, _ = meta.split()
    if mode != b"100644" or not allowed.fullmatch(name.decode()):
        errors.append((number, "unreviewed file type or path"))
        continue
    raw = git("cat-file", "blob", sha.decode())
    if len(raw) > 300000 or b"\0" in raw:
        errors.append((number, "binary or oversized"))
        continue
    for label, pattern in rules.items():
        if re.search(pattern, raw.decode()):
            errors.append((number, label))
if errors:
    print("Review these index entries locally with git ls-files (ordinal order)")
    print(errors)
    sys.exit(1)
print("Checked", len(files) - 1, "staged source files")
