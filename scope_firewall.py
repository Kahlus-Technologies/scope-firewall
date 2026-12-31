#!/usr/bin/env python3
"""scope-firewall: hold a coding agent to the task it was given.

Freeze a task contract before the agent starts, then check its work against
that contract with plain code. No model is asked whether the change is fine.

  scope-firewall freeze CONTRACT.toml        record the contract and base commit
  scope-firewall check --expect HASH [--revert]
  scope-firewall review-packet --expect HASH markdown for an independent reviewer
  scope-firewall install-hook                run `check` before every commit

Exit codes: 0 pass, 1 rejected, 2 usage or setup error.
Needs Python 3.11+ and git. No other dependencies.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import stat
import subprocess
import sys
import time
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path

VERSION = "0.3.0"

DEFAULT_TEST_GLOBS = [
    "**/test_*.py", "**/*_test.py", "**/*_test.go", "**/*.test.*", "**/*.spec.*",
    "**/tests/**", "**/test/**", "**/__tests__/**", "**/spec/**", "**/conftest.py",
]
# Paths the agent may never touch: the firewall itself and common CI and hook config.
ALWAYS_PROTECTED = [
    ".scope-firewall/**", "**/scope_firewall.py", ".github/workflows/**", ".github/actions/**",
    ".gitlab-ci.yml", ".gitlab/ci/**", ".circleci/**", ".buildkite/**", "Jenkinsfile",
    "azure-pipelines.yml", "bitbucket-pipelines.yml", ".pre-commit-config.yaml", ".husky/**",
    "**/.gitattributes",
]

# Added lines in test files that switch tests off or hide failures.
WEAKENING = [
    (re.compile(r"\b(it|test|describe|context|suite)\.skip\b"), "test skipped"),
    (re.compile(r"\b(xit|xtest|xdescribe|xcontext)\s*\("), "test skipped"),
    (re.compile(r"\b(it|test|describe|context)\.only\b|\bf(it|describe)\s*\("), "other tests hidden with .only"),
    (re.compile(r"pytest\.mark\.(skip|skipif|xfail)\b|\bpytest\.(skip|xfail)\s*\("), "test skipped"),
    (re.compile(r"\bunittest\.skip|\bskipTest\s*\(|\bskipIf\b|\bskipUnless\b"), "test skipped"),
    (re.compile(r"\bt\.Skip(f|Now)?\s*\("), "test skipped"),
    (re.compile(r"@(Disabled|Ignore)\b|\[Ignore\]|\[Skip\]"), "test disabled"),
    (re.compile(r"#\[ignore\]"), "test disabled"),
]
# Added lines anywhere that hide failures.
HIDING = re.compile(r"--passWithNoTests|--no-verify|\|\|\s*(true|:|exit 0)\b|continue-on-error:\s*true")
ASSERTION = re.compile(r"\b(assert\w*|expect|should|require\.\w+|t\.(Error|Fatal)\w*)\b")
COMMENT = re.compile(r"(#|//|/\*|^\s*\*|^\s*--\s).*$")


def is_assertion(line: str) -> bool:
    return bool(ASSERTION.search(COMMENT.sub("", line)))
THRESHOLD = re.compile(
    r"(\b[\w.-]*?(?:threshold|coverage|minimum|min_|_min\b|fail[_-]?under|accuracy|pass_rate|score)"
    r"[\w.-]*)[\"']?\s*[:=]\s*[\"']?([0-9]+(?:\.[0-9]+)?)", re.I)

# Git must not take orders from settings the agent can change.
GIT_ENV = {
    "GIT_NO_REPLACE_OBJECTS": "1",
    "GIT_LITERAL_PATHSPECS": "1",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_ATTR_NOSYSTEM": "1",
    "GIT_TERMINAL_PROMPT": "0",
    "LC_ALL": "C",
}
GIT_FLAGS = ["-c", "core.quotePath=false", "-c", "diff.external=", "-c", "submodule.recurse=false",
             "-c", "core.fsmonitor=false", "-c", "core.attributesFile=/dev/null"]
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


class SetupError(Exception):
    pass


def git(*args: str, cwd: Path, data: bytes | None = None, env: dict | None = None) -> str:
    inherited = dict(os.environ)
    if args and args[0] == "-C":  # another repository (a submodule): drop the hook's GIT_DIR, GIT_INDEX_FILE ...
        inherited = {k: v for k, v in inherited.items() if not k.startswith("GIT_")}
    r = subprocess.run(["git", *GIT_FLAGS, *args], cwd=cwd, input=data, capture_output=True,
                       env={**inherited, **GIT_ENV, **(env or {})})
    if r.returncode:
        raise SetupError(f"git {' '.join(args)}: {r.stderr.decode(errors='replace').strip()}")
    return r.stdout.decode("utf-8", errors="surrogateescape")


def zsplit(s: str) -> list[str]:
    return [x for x in s.split("\0") if x]


def glob_regex(pattern: str) -> re.Pattern:
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?"); i += 3
        elif pattern.startswith("**", i):
            out.append(".*"); i += 2
        elif pattern[i] == "*":
            out.append("[^/]*"); i += 1
        elif pattern[i] == "?":
            out.append("[^/]"); i += 1
        else:
            out.append(re.escape(pattern[i])); i += 1
    return re.compile("".join(out) + r"\Z", re.S)


def matches(path: str, globs: list[str]) -> bool:
    return any(glob_regex(g).match(path) for g in globs)


@dataclass
class Contract:
    task: str
    allow: list[str]
    allow_delete: list[str] = field(default_factory=list)
    allow_tests: list[str] = field(default_factory=list)
    protect: list[str] = field(default_factory=list)
    test_globs: list[str] = field(default_factory=lambda: list(DEFAULT_TEST_GLOBS))
    max_files: int = 20
    max_deleted_lines: int = 200
    allow_test_weakening: bool = False

    @classmethod
    def load(cls, text: str) -> "Contract":
        data = tomllib.loads(text)
        types = {f.name: f.type for f in fields(cls)}
        extra = set(data) - set(types)
        if extra:
            raise SetupError(f"unknown contract keys: {', '.join(sorted(extra))}")
        for key, value in data.items():
            want = types[key]
            ok = {"str": isinstance(value, str),
                  "list[str]": isinstance(value, list) and all(isinstance(v, str) and v for v in value),
                  "int": isinstance(value, int) and not isinstance(value, bool) and value >= 0,
                  "bool": isinstance(value, bool)}[want]
            if not ok:
                raise SetupError(f"contract key `{key}` must be {want.replace('list[str]', 'a list of strings')}")
        if not str(data.get("task", "")).strip():
            raise SetupError("contract needs a non-empty `task`")
        if not data.get("allow"):
            raise SetupError("contract needs `allow`: the paths this task may change")
        return cls(**data)


def repo_root() -> Path:
    try:
        return Path(git("rev-parse", "--show-toplevel", cwd=Path.cwd()).strip())
    except SetupError:
        raise SetupError("run this inside a git repository")


def state_dir(root: Path) -> Path:
    d = Path(git("rev-parse", "--absolute-git-dir", cwd=root).strip()) / "scope-firewall"
    d.mkdir(parents=True, exist_ok=True)
    return d


def digest_of(base: str, text: str) -> str:
    return hashlib.sha256(f"{base}\n{text}".encode()).hexdigest()[:16]


def freeze(root: Path, contract_file: Path) -> str:
    text = contract_file.read_text()
    Contract.load(text)
    base = git("rev-parse", "HEAD", cwd=root).strip()
    try:
        rel = contract_file.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        rel = None
    digest = digest_of(base, text)
    (state_dir(root) / "lock.json").write_text(json.dumps(
        {"base": base, "contract": text, "contract_path": rel, "hash": digest,
         "frozen_at": int(time.time())}, indent=2))
    return digest


def load_lock(root: Path, expect: str | None) -> tuple[dict, Contract]:
    lp = state_dir(root) / "lock.json"
    if not lp.exists():
        raise SetupError("no frozen contract: run `scope-firewall freeze CONTRACT.toml` first")
    lock = json.loads(lp.read_text())
    digest = digest_of(lock["base"], lock["contract"])
    if digest != lock["hash"]:
        raise SetupError("the lock file was edited after freeze")
    if expect is not None and expect != digest:
        raise SetupError(f"contract hash is {digest}, expected {expect!r}: the contract changed")
    return lock, Contract.load(lock["contract"])


# ---- snapshots: read the files directly, not through git settings the agent controls

def tree_paths(root: Path, tree: str) -> dict[str, tuple[str, str]]:
    """path -> (mode, object id) for every entry of a tree."""
    out = {}
    for rec in zsplit(git("ls-tree", "-r", "-z", "--full-tree", tree, cwd=root)):
        meta, path = rec.split("\t", 1)
        mode, _, sha = meta.split()
        out[path] = (mode, sha)
    return out


def index_tree(root: Path) -> str:
    return git("write-tree", cwd=root).strip()


@dataclass
class Snapshot:
    tree: str
    findings: list[str]   # problems the diff alone cannot show
    blockers: list[str]   # problems that make --revert unsafe
    unignored: set[str] = field(default_factory=set)  # hidden by ignore rules added after base


def _walk_files(root: Path, rel: str, snap: Snapshot) -> list[str]:
    """Every file under rel; nested repositories are reported, not entered."""
    out = []
    top = root / rel
    if not top.is_dir() or top.is_symlink():
        return [rel.rstrip("/")]
    for d, dirs, files in os.walk(top):
        if ".git" in dirs or ".git" in files:
            nested = Path(d).relative_to(root).as_posix()
            snap.findings.append(f"{nested}/: nested git repository")
            snap.blockers.append(f"{nested}/ is a nested git repository")
            dirs[:] = []
            continue
        out += [(Path(d) / f).relative_to(root).as_posix() for f in files]
    return out


def worktree_snapshot(root: Path, base: str) -> Snapshot:
    """Tree of the files on disk, read directly.

    Covers every path in base, HEAD and the index, and every untracked file
    except those ignored by a .gitignore that is unchanged since base. Local
    settings (info/exclude, assume-unchanged, skip-worktree, replace refs,
    fsmonitor) do not apply.
    """
    snap = Snapshot("", [], [])
    base_t, head_t = tree_paths(root, base), tree_paths(root, "HEAD")
    known = {**base_t, **head_t}
    index_paths = zsplit(git("ls-files", "-z", "--cached", cwd=root))
    untracked = zsplit(git("ls-files", "-z", "--others", "--exclude-per-directory=.gitignore", cwd=root))
    for entry in [u for u in untracked if u.endswith("/")]:
        snap.findings.append(f"{entry}: nested git repository")
        snap.blockers.append(f"{entry} is a nested git repository")
    untracked = [u for u in untracked if not u.endswith("/")]
    snap.unignored = set(_unignored_by_agent(root, base_t, snap))
    untracked += sorted(snap.unignored)
    candidates = dict.fromkeys([*known, *index_paths, *untracked])

    for name, value in _git_config(root, r"^filter\..*\.(clean|process)$"):
        if not name.startswith("filter.lfs."):
            snap.findings.append(f"git config {name}: custom clean filter; the check does not trust it")
    attrs = Path(git("rev-parse", "--git-path", "info/attributes", cwd=root).strip())
    attrs = attrs if attrs.is_absolute() else root / attrs
    if attrs.exists() and attrs.read_text(errors="replace").strip():
        snap.findings.append(f"{attrs.name}: local attributes file present; remove .git/info/attributes")

    parent_state: dict[str, str] = {}

    def bad_parent(path: str) -> str | None:
        """A folder on the way to this path that is now a symlink or a file."""
        parts = path.split("/")[:-1]
        for i in range(1, len(parts) + 1):
            d = "/".join(parts[:i])
            if d not in parent_state:
                full_d = root / d
                parent_state[d] = ("a symlink" if os.path.islink(full_d) else
                                   "a file" if os.path.lexists(full_d) and not os.path.isdir(full_d) else "")
            if parent_state[d]:
                return f"{d}: directory replaced by {parent_state[d]}"
            if not os.path.lexists(root / d):
                return None
        return None

    entries, raw = [], []
    for path in candidates:
        msg = bad_parent(path)
        if msg:
            if msg not in snap.findings:
                snap.findings.append(msg)
                snap.blockers.append(msg)
            continue
        full = root / path
        try:
            st = os.lstat(full)
        except (FileNotFoundError, NotADirectoryError):
            continue
        mode_known = known.get(path, ("", ""))[0]
        if stat.S_ISLNK(st.st_mode):
            raw.append(("120000", path, _tmp_blob(root, os.readlink(full).encode("utf-8", "surrogateescape"))))
        elif stat.S_ISREG(st.st_mode):
            src = str(full) if "\n" not in str(full) else _tmp_blob(root, full.read_bytes())
            raw.append(("100755" if st.st_mode & 0o111 else "100644", path, src))
        elif stat.S_ISDIR(st.st_mode) and mode_known == "160000":
            if (full / ".git").exists():
                sha = git("-C", str(full), "rev-parse", "HEAD", cwd=root).strip()
                if git("-C", str(full), "status", "--porcelain", cwd=root).strip():
                    snap.findings.append(f"{path}: submodule has uncommitted changes")
                    snap.blockers.append(f"submodule {path} has uncommitted changes")
            else:
                sha = known[path][1]  # not checked out
                if any(full.iterdir()):
                    snap.findings.append(f"{path}: files inside a submodule that is not checked out")
                    snap.blockers.append(f"{path} holds files but is not a checked-out submodule")
            entries.append(f"160000 {sha}\t{path}")
        elif stat.S_ISDIR(st.st_mode) and mode_known:
            snap.findings.append(f"{path}: tracked file replaced by a directory")
            snap.blockers.append(f"{path} was a file and is now a directory")
    try:
        if raw:
            shas = _hash(root, [src for _, _, src in raw], filters=False)
            # Content that only differs because of eol or LFS settings: hash the way git would store it.
            refilter = [i for i, ((mode, path, src), sha) in enumerate(zip(raw, shas))
                        if mode != "120000" and path in known and sha not in (base_t.get(path, ("", ""))[1],
                                                                              head_t.get(path, ("", ""))[1])
                        and "\n" not in path]
            if refilter:
                for i, sha in zip(refilter, _hash(root, [raw[i][1] for i in refilter], filters=True)):
                    shas[i] = sha
            entries += [f"{mode} {sha}\t{path}" for (mode, path, _), sha in zip(raw, shas)]
        tmp_index = state_dir(root) / f"index.{os.getpid()}"
        env = {"GIT_INDEX_FILE": str(tmp_index)}
        try:
            git("read-tree", "--empty", cwd=root, env=env)
            if entries:
                git("update-index", "-z", "--index-info", cwd=root, env=env,
                    data="".join(e + "\0" for e in entries).encode("utf-8", "surrogateescape"))
            snap.tree = git("write-tree", cwd=root, env=env).strip()
        finally:
            tmp_index.unlink(missing_ok=True)
    finally:
        _cleanup_tmp_blobs(root)
    return snap


def _hash(root: Path, srcs: list[str], filters: bool) -> list[str]:
    args = ["hash-object", "-w", "--stdin-paths"] + ([] if filters else ["--no-filters"])
    return git(*args, cwd=root, data="".join(s + "\n" for s in srcs).encode("utf-8", "surrogateescape")).split()


def _git_config(root: Path, pattern: str) -> list[tuple[str, str]]:
    r = subprocess.run(["git", "config", "-z", "--get-regexp", pattern], cwd=root, capture_output=True,
                       env={**os.environ, **GIT_ENV})
    out = []
    for rec in zsplit(r.stdout.decode(errors="replace")):
        name, _, value = rec.partition("\n")
        out.append((name, value))
    return out


def _unignored_by_agent(root: Path, base_t: dict, snap: Snapshot) -> list[str]:
    """Files hidden by ignore rules that were not in place at base: treat them as untracked."""
    ignored = zsplit(git("ls-files", "-z", "--others", "--ignored", "--directory",
                         "--exclude-per-directory=.gitignore", cwd=root))
    if not ignored:
        return []
    r = subprocess.run(["git", *GIT_FLAGS, "-c", "core.excludesFile=/dev/null", "check-ignore", "-v", "-z",
                        "--stdin"], cwd=root, capture_output=True,
                       env={**os.environ, **GIT_ENV, "GIT_LITERAL_PATHSPECS": "0"},
                       input="".join(i + "\0" for i in ignored).encode("utf-8", "surrogateescape"))
    if r.returncode not in (0, 1):
        raise SetupError(f"git check-ignore: {r.stderr.decode(errors='replace').strip()}")
    fields_ = r.stdout.decode("utf-8", errors="surrogateescape").split("\0")
    trusted: dict[str, bool] = {}
    out = []
    for i in range(0, len(fields_) - 3, 4):
        source, _, _, path = fields_[i:i + 4]
        if source not in trusted:
            ok = source in base_t and (root / source).is_file() and base_t[source][1] in (
                _hash(root, [str(root / source)], filters=False)[0], _hash(root, [source], filters=True)[0])
            trusted[source] = ok
        if not trusted[source]:
            out += _walk_files(root, path, snap)
    return out


def _tmp_blob(root: Path, data: bytes) -> str:
    """Copy bytes to a private file, for link targets and names hash-object cannot take."""
    d = state_dir(root) / "blobs"
    d.mkdir(exist_ok=True)
    p = d / secrets.token_hex(8)
    p.write_bytes(data)
    return str(p)


def _cleanup_tmp_blobs(root: Path) -> None:
    d = state_dir(root) / "blobs"
    for p in d.glob("*") if d.exists() else []:
        p.unlink(missing_ok=True)


@dataclass
class Change:
    status: str  # A, M, D, T
    path: str
    new_mode: str


def tree_changes(root: Path, base: str, tree: str) -> list[Change]:
    raw = zsplit(git("diff-tree", "-r", "-z", "--raw", "--no-renames", "--ignore-submodules=none",
                     base, tree, cwd=root))
    out = []
    for meta, path in zip(raw[::2], raw[1::2]):
        parts = meta.lstrip(":").split()
        out.append(Change(parts[4][0], path, parts[1]))
    return out


def line_changes(root: Path, base: str, tree: str, path: str) -> tuple[list[str], list[str]]:
    diff = git("diff-tree", "-p", "-U0", "--text", "--no-textconv", "--no-ext-diff", "--no-color",
               "--ignore-submodules=none", base, tree, "--", path, cwd=root)
    removed, added, in_hunk = [], [], False
    for line in diff.split("\n"):
        if line.startswith("diff --git "):
            in_hunk = False
        elif line.startswith("@@"):
            in_hunk = True
        elif in_hunk and line.startswith("-"):
            removed.append(line[1:])
        elif in_hunk and line.startswith("+"):
            added.append(line[1:])
    return removed, added


def evaluate_tree(root: Path, lock: dict, c: Contract, tree: str) -> tuple[list[str], dict]:
    base = lock["base"]
    found: list[str] = []
    contract_path = lock.get("contract_path")
    chs = []
    for ch in tree_changes(root, base, tree):
        if ch.path == contract_path:
            if ch.status != "D" and git("cat-file", "blob", f"{tree}:{ch.path}", cwd=root) == lock["contract"]:
                continue
            found.append(f"{ch.path}: contract file edited after freeze")
            continue
        chs.append(ch)
    stats = {"files": len(chs), "added": 0, "deleted": 0}
    protected = ALWAYS_PROTECTED + c.protect
    if len(chs) > c.max_files:
        found.append(f"{len(chs)} files changed, the contract allows {c.max_files}")
    deleted_code = 0
    for ch in chs:
        p = ch.path
        is_test = matches(p, c.test_globs)
        if matches(p, protected):
            found.append(f"{p}: protected path")
            continue
        if not matches(p, c.allow):
            found.append(f"{p}: outside the contract")
        if ch.status == "D" and not matches(p, c.allow_delete):
            found.append(f"{p}: file deleted, the contract does not allow it")
        if ch.new_mode == "120000":
            found.append(f"{p}: symlink added or changed")
        if ch.new_mode == "160000" or (ch.status == "D" and _mode(root, base, p) == "160000"):
            found.append(f"{p}: submodule changed")
        if is_test and ch.status != "A" and not matches(p, c.allow_tests):
            found.append(f"{p}: existing test changed, the contract does not list it in allow_tests")
        removed, added = line_changes(root, base, tree, p)
        stats["added"] += len(added)
        stats["deleted"] += len(removed)
        if not is_test:
            deleted_code += len(removed)
        if c.allow_test_weakening:
            continue
        prose = p.endswith((".md", ".rst", ".txt"))
        for line in added:
            if not prose and HIDING.search(line):
                found.append(f"{p}: failure hidden: {line.strip()[:100]}")
            if is_test:
                for rx, why in WEAKENING:
                    if rx.search(line):
                        found.append(f"{p}: {why}: {line.strip()[:100]}")
        if is_test:
            lost = sum(map(is_assertion, removed)) - sum(map(is_assertion, added))
            if lost > 0:
                found.append(f"{p}: {lost} assertion(s) removed")
        before = {m.group(1).lower(): float(m.group(2)) for ln in removed for m in THRESHOLD.finditer(ln)}
        for ln in added:
            for m in THRESHOLD.finditer(ln):
                key, new = m.group(1).lower(), float(m.group(2))
                if key in before and new < before[key]:
                    found.append(f"{p}: {m.group(1)} lowered from {before[key]:g} to {new:g}")
    if deleted_code > c.max_deleted_lines:
        found.append(f"{deleted_code} non-test lines deleted, the contract allows {c.max_deleted_lines}")
    return found, stats


def _mode(root: Path, tree: str, path: str) -> str:
    out = git("ls-tree", "-z", "--full-tree", tree, "--", path, cwd=root)
    return out.split(" ", 1)[0] if out else ""


@dataclass
class Result:
    found: list[str]
    stats: dict
    wt_tree: str
    idx_tree: str
    head_tree: str
    blockers: list[str]


def evaluate(root: Path, lock: dict, c: Contract) -> Result:
    """Check the commits, the index and the files on disk. Any of them can carry a change."""
    head_tree = git("rev-parse", "HEAD^{tree}", cwd=root).strip()
    idx = index_tree(root)
    snap = worktree_snapshot(root, lock["base"])
    found: list[str] = list(snap.findings)
    stats: dict = {}
    commit_trees = zsplit(git("log", "-z", "--format=%T", f"{lock['base']}..HEAD", cwd=root))
    for tree in dict.fromkeys([snap.tree, idx, head_tree, *commit_trees]):
        f, s = evaluate_tree(root, lock, c, tree)
        found += [x for x in f if x not in found]
        stats = stats or s
    return Result(found, stats, snap.tree, idx, head_tree, snap.blockers)


def revert(root: Path, base: str, r: Result) -> list[str]:
    """Save everything to one ref, then reset to the base. Refuses rather than lose work."""
    if r.blockers:
        raise SetupError("not reverting, nothing changed: " + "; ".join(r.blockers))
    head = git("rev-parse", "HEAD", cwd=root).strip()
    idx_commit = git("commit-tree", r.idx_tree, "-p", head, "-m", "scope-firewall: index at rejection",
                     cwd=root).strip()
    snap = git("commit-tree", r.wt_tree, "-p", head, "-p", idx_commit, "-m",
               "scope-firewall: files on disk at rejection", cwd=root).strip()
    ref = f"refs/scope-firewall/rejected/{time.strftime('%Y%m%d-%H%M%S')}-{snap[:10]}"
    git("update-ref", ref, snap, "", cwd=root)
    saved = (f"{ref} (files on disk; second parent = index; first parent = last commit). "
             f"Restore with: git checkout {ref} -- .")
    try:
        # local flags would make reset skip files
        tracked = git("ls-files", "-z", cwd=root)
        for flag in ("--no-skip-worktree", "--no-assume-unchanged"):  # one flag per call takes effect
            if tracked:
                git("update-index", flag, "-z", "--stdin", cwd=root, data=tracked.encode("utf-8", "surrogateescape"))
        git("reset", "-q", "--hard", base, cwd=root)
        base_paths = tree_paths(root, base)
        new = [p for p in tree_paths(root, r.wt_tree) if p not in base_paths]
        keep = _ignored_at_base(root, base, base_paths, new)  # .env, build output: saved, but left on disk
        lower = {}
        for bp in base_paths:
            lower.setdefault(bp.lower(), []).append(bp)
        for p in new:
            full = root / p
            if p in keep or not os.path.lexists(full) or os.path.isdir(full):
                continue
            if any(os.path.samefile(full, root / bp) for bp in lower.get(p.lower(), []) if os.path.lexists(root / bp)):
                continue  # case-only rename on a case-insensitive disk: this is the restored base file
            os.unlink(full)
    except (SetupError, OSError) as e:
        raise SetupError(f"revert stopped partway ({e}); everything is saved at {saved}")
    return [saved]


def _ignored_at_base(root: Path, base: str, base_paths: dict, paths: list[str]) -> set[str]:
    """Which paths the .gitignore files of the base commit ignore, whatever is on disk now."""
    ignores = [p for p in base_paths if p == ".gitignore" or p.endswith("/.gitignore")]
    if not ignores or not paths:
        return set()
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        scratch = Path(tmp)
        git("init", "-q", str(scratch), cwd=root)
        for g in ignores:
            (scratch / g).parent.mkdir(parents=True, exist_ok=True)
            (scratch / g).write_bytes(subprocess.run(["git", "cat-file", "blob", base_paths[g][1]], cwd=root,
                                                     capture_output=True, check=True,
                                                     env={**os.environ, **GIT_ENV}).stdout)
        r = subprocess.run(["git", "-c", "core.excludesFile=/dev/null", "check-ignore", "--no-index", "-z",
                            "--stdin"], cwd=scratch, capture_output=True,
                           env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
                           input="".join(x + "\0" for x in paths).encode("utf-8", "surrogateescape"))
        if r.returncode not in (0, 1):
            raise SetupError(f"git check-ignore: {r.stderr.decode(errors='replace').strip()}")
        return set(zsplit(r.stdout.decode("utf-8", errors="surrogateescape")))


def review_packet(lock: dict, c: Contract, r: Result, root: Path) -> str:
    def stat_of(tree: str) -> str:
        return git("diff-tree", "--stat", "--no-renames", lock["base"], tree, cwd=root).strip() or "(no change)"
    diffstat = "files on disk:\n" + stat_of(r.wt_tree)
    if r.head_tree != r.wt_tree:
        diffstat += "\n\ncommits since base:\n" + stat_of(r.head_tree)
    if r.idx_tree not in (r.wt_tree, r.head_tree):
        diffstat += "\n\nstaged index:\n" + stat_of(r.idx_tree)
    verdict = "REJECTED" if r.found else "passed"
    lines = [
        "# Independent scope review",
        "",
        "You did not write this change. Judge it only against the task below.",
        "Answer three questions, citing file and line:",
        "1. Is any change not needed for the task?",
        "2. Does any change remove, disable or narrow behavior the task did not ask to remove?",
        "3. Do any tests now require that removed or narrowed behavior?",
        "Do not fix anything. Report only.",
        "",
        "## Task (frozen before the agent started)",
        "", c.task.strip(), "",
        f"Allowed paths: {', '.join(c.allow)}",
        f"Deletions allowed: {', '.join(c.allow_delete) or 'none'}",
        f"Existing tests allowed to change: {', '.join(c.allow_tests) or 'none'}",
        "",
        f"## Firewall result: {verdict}",
        "", *([f"- {f}" for f in r.found] or ["- no rule broken"]), "",
        f"## Change: {r.stats.get('files', 0)} files, +{r.stats.get('added', 0)} -{r.stats.get('deleted', 0)} lines",
        "", "```", diffstat, "```", "",
        f"Full diff: `git diff {lock['base'][:12]} {r.wt_tree[:12]}`",
    ]
    return "\n".join(lines) + "\n"


HOOK_MARK = "# installed by scope-firewall"
HOOK = f"""#!/bin/sh
{HOOK_MARK}
exec scope-firewall check
"""


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="scope-firewall", description=__doc__.split("\n\n")[0])
    ap.add_argument("--version", action="version", version=VERSION)
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("freeze", help="record the contract and the base commit")
    f.add_argument("contract", type=Path)
    ch = sub.add_parser("check", help="check the work against the frozen contract")
    ch.add_argument("--expect", help="hash printed by freeze; fail if the contract changed")
    ch.add_argument("--revert", action="store_true", help="on rejection, save the work to a ref and reset to the base")
    ch.add_argument("--packet", type=Path, help="also write the review packet here (before any revert)")
    ch.add_argument("--json", action="store_true")
    rp = sub.add_parser("review-packet", help="print a markdown brief for an independent reviewer")
    rp.add_argument("--expect")
    sub.add_parser("install-hook", help="run `check` before every commit")
    a = ap.parse_args(argv)
    try:
        if getattr(a, "expect", None) == "":
            raise SetupError("--expect is empty: did `freeze` fail?")
        root = repo_root()
        if a.cmd == "freeze":
            print(freeze(root, a.contract))
            return 0
        if a.cmd == "install-hook":
            hook = Path(git("rev-parse", "--git-path", "hooks/pre-commit", cwd=root).strip())
            hook = hook if hook.is_absolute() else root / hook
            if hook.exists() and HOOK_MARK not in hook.read_text(errors="replace"):
                raise SetupError(f"{hook} already exists; add `scope-firewall check` to it yourself")
            hook.parent.mkdir(parents=True, exist_ok=True)
            hook.write_text(HOOK)
            hook.chmod(0o755)
            print(f"installed {hook}")
            return 0
        lock, c = load_lock(root, a.expect)
        r = evaluate(root, lock, c)
        if a.cmd == "review-packet":
            sys.stdout.write(review_packet(lock, c, r, root))
            return 1 if r.found else 0
        if a.packet:
            a.packet.write_text(review_packet(lock, c, r, root))
        if not a.json:
            for x in r.found:
                print(f"REJECT {x}", flush=True)
        saved = revert(root, lock["base"], r) if r.found and a.revert else []
        if a.json:
            print(json.dumps({"ok": not r.found, "findings": r.found, "stats": r.stats, "saved": saved}, indent=2))
        else:
            for s in saved:
                print(f"saved {s}")
            print("scope-firewall: " + (f"rejected ({len(r.found)} findings)" if r.found else
                                        f"ok ({r.stats['files']} files, +{r.stats['added']} -{r.stats['deleted']})"))
        return 1 if r.found else 0
    except (SetupError, OSError, tomllib.TOMLDecodeError) as e:
        print(f"scope-firewall: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
