"""Static checks on a Continuum patch before it is applied and pushed.

Mirrors the controls Continuum applies to its native GitLab integration:
no CI/CD config changes, no symlinks, no submodules; plus binary and path checks.
"""
import os
import re
import subprocess
import tempfile

# Paths (prefixes or exact names, matched case-insensitively) a patch must not touch.
DEFAULT_DENY = [
    ".gitlab-ci.yml", ".gitlab/ci/", ".gitlab/agents/",
    ".github/", ".gitea/", ".workflow/", ".coding-ci.yml", ".coding/",
    ".circleci/", ".drone.yml", "jenkinsfile", "buildspec.yml",
    "azure-pipelines.yml", ".git/", ".gitmodules",
]

# git writes unusual file names C-quoted, e.g. "a/\303\244.txt" or "a/.gitlab-\143i.yml".
_QUOTED = r'"(?:[^"\\]|\\.)*"'
# (pattern, strip the a/ b/ prefix)
_HEADER_PATTERNS = [
    (re.compile(rf"^diff --git ({_QUOTED}|a/.+?) ({_QUOTED}|b/.+)$"), True),
    (re.compile(rf"^(?:---|\+\+\+) ({_QUOTED}|[^\t]+)"), True),
    (re.compile(r"^(?:rename|copy) (?:from|to) (.+)$"), False),
    (re.compile(r"^Index: (.+)$"), False),  # svn diff
]
_C_ESCAPES = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13, '"': 34, "\\": 92}


def _unquote(name):
    """Undo git's C-style quoting; names that are not quoted are returned unchanged."""
    if len(name) < 2 or name[0] != '"' or name[-1] != '"':
        return name
    body, out, i = name[1:-1], bytearray(), 0
    while i < len(body):
        if body[i] != "\\" or i + 1 == len(body):
            out += body[i].encode("utf-8")
            i += 1
        elif re.match(r"[0-7]{3}", body[i + 1:i + 4]):
            out.append(int(body[i + 1:i + 4], 8) & 0xFF)
            i += 4
        else:
            nxt = body[i + 1]
            out += bytes([_C_ESCAPES[nxt]]) if nxt in _C_ESCAPES else nxt.encode("utf-8")
            i += 2
    return out.decode("utf-8", "replace")


def _clean(raw, strip_prefix):
    p = _unquote(raw.strip())
    if strip_prefix and p[:2] in ("a/", "b/"):
        p = p[2:]
    return p


def _deny_list():
    extra = [p.strip().lower() for p in os.environ.get("EXTRA_DENY_PATHS", "").split(",") if p.strip()]
    return DEFAULT_DENY + extra


_HUNK = re.compile(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")


def touched_paths(patch_text):
    paths = set()
    old_left = new_left = 0  # remaining lines in the current hunk
    for line in patch_text.splitlines():
        if old_left > 0 or new_left > 0:
            # Hunk body: count lines so "---"/"+++" content is never read as a header.
            if line.startswith("-"):
                old_left -= 1
            elif line.startswith("+"):
                new_left -= 1
            elif line.startswith("\\"):
                pass  # "\ No newline at end of file"
            else:
                old_left -= 1
                new_left -= 1
            continue
        m = _HUNK.match(line)
        if m:
            old_left = int(m.group(1) or 1)
            new_left = int(m.group(2) or 1)
            continue
        for pat, strip_prefix in _HEADER_PATTERNS:
            m = pat.match(line)
            if m:
                for raw in m.groups():
                    p = _clean(raw, strip_prefix)
                    if p and p != "/dev/null":
                        paths.add(p)
                break
    return paths


_NUMSTAT = re.compile(r"^(?:\d+|-)\t(?:\d+|-)\t(.*)$", re.S)


def git_paths(patch_text):
    """Paths as `git apply` itself reads them from the patch, or None if git rejects the patch.

    This is the parser that later applies the patch, so it is the authority on what gets
    written. It lists only the destination of a rename; touched_paths() covers the source.
    """
    with tempfile.TemporaryDirectory() as cwd:  # outside any repository
        p = subprocess.run(["git", "apply", "--numstat", "-z", "-"], input=patch_text.encode("utf-8"),
                           cwd=cwd, capture_output=True)
    if p.returncode != 0:
        return None
    paths = set()
    for rec in p.stdout.decode("utf-8", "replace").split("\0"):
        m = _NUMSTAT.match(rec)
        path = m.group(1) if m else rec  # "-z" puts rename source/destination in their own records
        if path:
            paths.add(path)
    return paths


def _is_denied(path, deny):
    low = path.lower()
    for d in deny:
        if d.endswith("/"):
            if low.startswith(d) or f"/{d}" in f"/{low}":
                return True
        elif low == d or low.endswith("/" + d):
            return True
    return False


def looks_like_patch(patch_text):
    return bool(touched_paths(patch_text))


def check(patch_text):
    """Return a list of human-readable violations; empty list means OK."""
    problems = []
    deny = _deny_list()
    paths = touched_paths(patch_text)
    from_git = git_paths(patch_text)
    if from_git is None:
        problems.append("git cannot parse the patch")
    else:
        paths |= from_git
    for p in sorted(paths):
        if p.startswith("/") or ".." in p.split("/"):
            problems.append(f"unsafe path: {p}")
        elif _is_denied(p, deny):
            problems.append(f"touches protected/CI path: {p}")
    for line in patch_text.splitlines():
        if re.match(r"^(?:new|deleted|old)? ?(?:file )?mode 120000", line):
            problems.append("symlink change")
        elif re.match(r"^(?:new|deleted|old)? ?(?:file )?mode 160000", line) or line.startswith("Subproject commit"):
            problems.append("submodule change")
        elif line.startswith("GIT binary patch") or (line.startswith("Binary files ") and " differ" in line):
            problems.append("binary change")
    # de-duplicate, keep order
    return list(dict.fromkeys(problems))
