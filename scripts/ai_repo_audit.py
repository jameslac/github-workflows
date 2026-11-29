#!/usr/bin/env python3
"""
Daily AI Repo Audit -> GitHub Issues.

Runs once per day (scheduled in the caller repo). Makes ONE LLM call and files a
GitHub issue for each concrete, fixable finding. Issues are labeled so downstream
issue-triage or agent automations can pick them up.

Free-tier & incremental friendly:
- First run (or when `AUDIT_FULL=1`): full-repository baseline audit.
- Subsequent runs: incremental diff + 1-hop related-file audit since the last
  successful audited commit (tracked via runner cache state + issue markers).
- Skips the LLM call entirely if HEAD is unchanged or only ignored/non-code
  files changed since the last successful audit.
- Context is capped to a token budget; de-duplicates against existing open/closed issues.

Environment:
  GITHUB_TOKEN, GITHUB_REPOSITORY
  GEMINI_API_KEY | ANTHROPIC_API_KEY | OPENAI_API_KEY
  AI_REVIEW_MODEL (optional)
  AUDIT_LABEL (default: ai-audit), AUDIT_MAX_ISSUES (default: 5)
  AUDIT_FORCE (set to 1 to skip the already-audited-HEAD check)
  AUDIT_FULL (set to 1 to force a full-repository baseline audit)
  AUDIT_FALLBACK_MODEL (optional Gemini model to try if the primary stays unavailable)
  AUDIT_CHUNK_DELAY (seconds to wait between chunked requests, default 65)
  AUDIT_STATE_FILE (path to cached JSON state file tracking last_audited_sha)
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ai_pr_reviewer as core  # noqa: E402

DEFAULT_MAX_ISSUES = 5
# Conservative chars-per-token (code tokenizes at ~3 chars/token, so //4 undercounts).
CHARS_PER_TOKEN = 3
# Per-request budget (one chunk). Free-tier Gemini allows ~250k input tokens/minute,
# so keep each request well below that to leave room for the system prompt and estimate error.
DEFAULT_AUDIT_TOKEN_BUDGET = 100_000
DEFAULT_INCREMENTAL_TOKEN_BUDGET = 80_000
DEFAULT_CHUNK_DELAY_SECONDS = 65  # wait out the 1-minute TPM window between chunk requests
DEFAULT_MAX_TOTAL_ISSUES = 10
DEFAULT_MAX_RELATED_FILES = 25
MAX_NEIGHBOR_FILE_BYTES = 100_000

FINGERPRINT_RE = re.compile(r"<!-- ai-audit-fingerprint:([0-9a-f]{12}) -->")
HEAD_RE = re.compile(r"<!-- ai-audit-head:([0-9a-f]{7,40}) -->")
QUOTED_STR_RE = re.compile(r"""["']([^"'\n]{2,160})["']""")
PATH_TOKEN_RE = re.compile(r"""(?:res://)?([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+)""")
PY_FROM_RE = re.compile(r"""^\s*from\s+(\.*[A-Za-z0-9_.]*)\s+import\s+([^\n#]+)""", re.MULTILINE)
PY_IMPORT_RE = re.compile(r"""^\s*import\s+([A-Za-z0-9_.,\s]+)""", re.MULTILINE)

MANIFEST_FILENAMES = {
    "package.json",
    "pyproject.toml",
    "requirements.txt",
    "project.godot",
    "wrangler.toml",
    "wrangler.jsonc",
    "build.gradle.kts",
    "settings.gradle.kts",
    "build.gradle",
    "Cargo.toml",
    "go.mod",
}

GENERIC_FILENAMES = {
    "index.ts",
    "index.tsx",
    "index.js",
    "index.jsx",
    "main.py",
    "main.ts",
    "main.kt",
    "app.py",
    "app.tsx",
    "__init__.py",
    "readme.md",
    "package.json",
}

GENERIC_STEMS = {
    "index",
    "main",
    "init",
    "__init__",
    "app",
    "mod",
    "lib",
    "utils",
    "util",
    "helpers",
    "helper",
    "types",
    "constants",
    "config",
    "common",
    "shared",
    "base",
    "core",
    "test",
    "tests",
    "readme",
}

ARCH_GUIDELINE_DOCS = {
    "AGENTS.md",
    "CLAUDE.md",
    "docs/ARCHITECTURE.md",
}

AUDIT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "issues": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "severity": {"type": "string", "enum": ["high", "medium", "low"]},
                    "category": {
                        "type": "string",
                        "enum": ["bug", "security", "performance", "architecture", "maintainability", "docs"],
                    },
                    "files": {"type": "array", "items": {"type": "string"}},
                    "problem": {"type": "string"},
                    "suggested_fix": {"type": "string"},
                    "acceptance_criteria": {"type": "array", "items": {"type": "string"}},
                },
                "required": [
                    "title",
                    "severity",
                    "category",
                    "files",
                    "problem",
                    "suggested_fix",
                    "acceptance_criteria",
                ],
            },
        },
    },
    "required": ["summary", "issues"],
}


def gh_request(method: str, url: str, token: str, payload: dict[str, Any] | None = None) -> Any:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8") if payload is not None else None,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
        },
        method=method,
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        body = resp.read().decode("utf-8")
        return json.loads(body) if body else None


def ensure_label(repo: str, token: str, label: str) -> None:
    try:
        gh_request(
            "POST",
            f"https://api.github.com/repos/{repo}/labels",
            token,
            {"name": label, "color": "5319e7", "description": "Filed by the daily AI repo audit"},
        )
    except urllib.error.HTTPError as exc:
        if exc.code != 422:  # 422 = already exists
            print(f"WARNING: could not create label '{label}': HTTP {exc.code}")


def fetch_existing_audit_issues(repo: str, token: str, label: str) -> list[dict[str, Any]]:
    """Open + closed issues carrying the audit label (PRs excluded). Most recent first."""
    q = urllib.parse.urlencode({"labels": label, "state": "all", "per_page": 100, "sort": "created"})
    items = gh_request("GET", f"https://api.github.com/repos/{repo}/issues?{q}", token) or []
    return [i for i in items if "pull_request" not in i]


def current_head() -> str:
    return core.run_git(["rev-parse", "HEAD"]).strip()


def make_fingerprint(title: str, files: list[str]) -> str:
    key = re.sub(r"\W+", " ", title.lower()).strip() + "|" + ",".join(sorted(files))
    return hashlib.sha256(key.encode()).hexdigest()[:12]


def load_audit_state(state_path: Path | None) -> dict[str, Any]:
    """Load persisted audit state JSON safely; return {} if missing or invalid."""
    if state_path is None or not state_path.is_file():
        return {}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_audit_state(state_path: Path | None, head: str, mode: str) -> None:
    """Persist the last successfully audited commit SHA for future incremental runs."""
    if state_path is None:
        return
    state_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"last_audited_sha": head, "last_mode": mode}
    state_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def write_github_output(name: str, value: str) -> None:
    """Write a key=value pair to GITHUB_OUTPUT when running inside GitHub Actions."""
    output_file = os.environ.get("GITHUB_OUTPUT", "").strip()
    if not output_file:
        return
    with Path(output_file).open("a", encoding="utf-8") as fh:
        fh.write(f"{name}={value}\n")


def is_valid_ancestor(base_sha: str, head: str) -> bool:
    """Return True when base_sha resolves to a commit that is an ancestor of head."""
    if not base_sha or not head:
        return False
    exists = subprocess.run(
        ["git", "cat-file", "-e", f"{base_sha}^{{commit}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if exists.returncode != 0:
        return False
    anc = subprocess.run(
        ["git", "merge-base", "--is-ancestor", base_sha, head],
        capture_output=True,
        text=True,
        check=False,
    )
    return anc.returncode == 0


def resolve_last_audited_sha(
    state: dict[str, Any],
    existing: list[dict[str, Any]],
    head: str,
) -> str | None:
    """Pick the freshest valid baseline SHA from cached state or filed audit issues."""
    state_sha = str(state.get("last_audited_sha", "")).strip() or None
    issue_sha: str | None = None
    for issue in existing:
        m = HEAD_RE.search(issue.get("body") or "")
        if m:
            issue_sha = m.group(1)
            break

    valid_candidates = [sha for sha in (state_sha, issue_sha) if sha and is_valid_ancestor(sha, head)]
    if not valid_candidates:
        return state_sha or issue_sha
    if len(valid_candidates) == 1:
        return valid_candidates[0]

    assert state_sha is not None and issue_sha is not None
    return issue_sha if is_valid_ancestor(state_sha, issue_sha) else state_sha


def get_repo_filter_sets(
    config: dict[str, Any],
) -> tuple[set[str], set[str], tuple[str, ...], set[str]]:
    ignored_dirs = set(core.DEFAULT_IGNORED_DIRS) | set(config.get("ignored_dirs", []))
    ignored_files = set(core.DEFAULT_IGNORED_FILES) | set(config.get("ignored_files", []))
    ignored_prefixes = tuple(
        list(core.DEFAULT_IGNORED_PATH_PREFIXES) + list(config.get("ignored_path_prefixes", []))
    )
    code_extensions = (
        set(config["code_extensions"])
        if "code_extensions" in config
        else set(core.DEFAULT_CODE_EXTENSIONS)
    )
    return ignored_dirs, ignored_files, ignored_prefixes, code_extensions


def is_code_file(rel_path: Path, code_extensions: set[str]) -> bool:
    return rel_path.suffix in code_extensions or rel_path.name in core.SPECIAL_INCLUDED_FILENAMES


def get_changes_since(
    base_sha: str,
    head: str,
    config: dict[str, Any],
) -> tuple[list[tuple[str, str, str | None]], list[str]]:
    """Return non-ignored (status, path, old_path) changes and relevant code paths."""
    ignored_dirs, ignored_files, ignored_prefixes, code_extensions = get_repo_filter_sets(config)
    raw = core.run_git(
        ["-c", "core.quotepath=false", "diff", "--name-status", "--find-renames", f"{base_sha}..{head}"]
    )

    changes: list[tuple[str, str, str | None]] = []
    relevant: set[str] = set()
    for line in raw.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        status = parts[0].strip()
        if status.startswith(("R", "C")) and len(parts) >= 3:
            old_path, new_path = parts[1], parts[2]
            old_ignored = core.should_ignore(Path(old_path), ignored_dirs, ignored_files, ignored_prefixes)
            new_ignored = core.should_ignore(Path(new_path), ignored_dirs, ignored_files, ignored_prefixes)
            if old_ignored and new_ignored:
                continue
            changes.append((status[0], new_path, old_path))
            if not new_ignored and is_code_file(Path(new_path), code_extensions):
                relevant.add(new_path)
            if not old_ignored and is_code_file(Path(old_path), code_extensions):
                relevant.add(old_path)
        elif len(parts) >= 2:
            path_str = parts[1]
            if core.should_ignore(Path(path_str), ignored_dirs, ignored_files, ignored_prefixes):
                continue
            changes.append((status[0], path_str, None))
            if is_code_file(Path(path_str), code_extensions):
                relevant.add(path_str)

    return changes, sorted(relevant)


def get_commit_log(base_sha: str, head: str) -> str:
    return core.run_git(["log", "--oneline", "--max-count=50", f"{base_sha}..{head}"]).strip()


def get_filtered_diff(base_sha: str, head: str, paths: list[str]) -> str:
    if not paths:
        return ""
    chunks: list[str] = []
    for i in range(0, len(paths), 50):
        batch = paths[i : i + 50]
        chunk = core.run_git(
            ["-c", "core.quotepath=false", "diff", "--unified=3", f"{base_sha}..{head}", "--", *batch]
        ).strip()
        if chunk:
            chunks.append(chunk)
    return "\n\n".join(chunks)


def _list_non_ignored_repo_files(
    repo_root: Path,
    ignored_dirs: set[str],
    ignored_files: set[str],
    ignored_prefixes: tuple[str, ...],
) -> list[tuple[Path, Path, str]]:
    git_files_out = core.run_git(["ls-files", "--cached", "--others", "--exclude-standard"])
    if git_files_out.strip():
        all_paths = [repo_root / line.strip() for line in git_files_out.splitlines() if line.strip()]
    else:
        all_paths = sorted(repo_root.rglob("*"))

    results: list[tuple[Path, Path, str]] = []
    for path in all_paths:
        if not path.is_file():
            continue
        rel = path.relative_to(repo_root)
        if core.should_ignore(rel, ignored_dirs, ignored_files, ignored_prefixes):
            continue
        results.append((path, rel, rel.as_posix()))
    return results


def _normalize_hint_path(raw: str) -> str | None:
    cleaned = raw.strip()
    if not cleaned or ("://" in cleaned and not cleaned.startswith("res://")):
        return None
    if cleaned.startswith("res://"):
        cleaned = cleaned[len("res://") :]
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    while cleaned.startswith("../"):
        cleaned = cleaned[3:]
    cleaned = cleaned.strip("/")
    return cleaned or None


def _extract_outgoing_hints(changed_contents: dict[str, str]) -> tuple[set[str], set[str]]:
    path_hints: set[str] = set()
    stem_hints: set[str] = set()

    for content in changed_contents.values():
        for match in QUOTED_STR_RE.finditer(content):
            candidate = match.group(1).strip()
            if "/" in candidate or "." in candidate:
                norm = _normalize_hint_path(candidate)
                if norm:
                    path_hints.add(norm)
        for match in PATH_TOKEN_RE.finditer(content):
            norm = _normalize_hint_path(match.group(1))
            if norm:
                path_hints.add(norm)
        for match in PY_FROM_RE.finditer(content):
            mod = match.group(1).lstrip(".")
            imported = match.group(2)
            slash = mod.replace(".", "/") if mod else ""
            if slash:
                path_hints.add(slash)
                last = mod.split(".")[-1]
                if len(last) >= 4 and last.lower() not in GENERIC_STEMS:
                    stem_hints.add(last)
            for part in imported.strip("() ").split(","):
                sym = part.strip().split(" as ")[0].strip()
                if not sym or sym == "*":
                    continue
                if slash:
                    path_hints.add(f"{slash}/{sym}")
                elif len(sym) >= 4 and sym.lower() not in GENERIC_STEMS:
                    stem_hints.add(sym)
        for match in PY_IMPORT_RE.finditer(content):
            for part in match.group(1).split(","):
                mod = part.strip().split(" as ")[0].strip()
                if mod:
                    path_hints.add(mod.replace(".", "/"))
                    last = mod.split(".")[-1]
                    if len(last) >= 4 and last.lower() not in GENERIC_STEMS:
                        stem_hints.add(last)

    return path_hints, stem_hints


def _matches_outgoing_hint(rel_str: str, path_hints: set[str], stem_hints: set[str]) -> bool:
    rel_no_ext = Path(rel_str).with_suffix("").as_posix()
    rel_stem = Path(rel_str).stem
    if rel_stem in stem_hints:
        return True
    for hint in path_hints:
        if (
            rel_str == hint
            or rel_str.endswith("/" + hint)
            or rel_no_ext == hint
            or rel_no_ext.endswith("/" + hint)
            or rel_no_ext == f"{hint}/index"
            or rel_no_ext == f"{hint}/__init__"
            or rel_no_ext.endswith(f"/{hint}/index")
            or rel_no_ext.endswith(f"/{hint}/__init__")
        ):
            return True
    return False


def _format_changes_summary(changes: list[tuple[str, str, str | None]]) -> str:
    lines: list[str] = []
    for status, path_str, old_path in changes:
        if old_path:
            lines.append(f"- `{status}`: `{old_path}` -> `{path_str}`")
        else:
            lines.append(f"- `{status}`: `{path_str}`")
    return "\n".join(lines) or "- (none)"


def _read_display_text(path: Path) -> str:
    raw = path.read_text(encoding="utf-8", errors="ignore")
    return core.compact_tscn(raw) if path.suffix == ".tscn" else raw


def _normalize_repo_path(raw: str) -> str:
    """Normalize a repo-relative path string from LLM output or diff headers."""
    cleaned = raw.strip().strip("`\"'")
    cleaned = re.sub(r":\d+(?::\d+)?$", "", cleaned)
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.lstrip("/")
    return cleaned


def _slice_clean_lines(text: str, max_chars: int) -> str:
    """Truncate text to at most max_chars without splitting mid-line or adding marker text."""
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    prefix = text[:max_chars]
    if "\n" in prefix:
        return prefix.rsplit("\n", 1)[0]
    return prefix


def _extract_diff_file_path(file_diff: str) -> str:
    """Extract the repo-relative path from a single file's unified git diff."""
    header_lines: list[str] = []
    for line in file_diff.splitlines():
        if line.startswith("@@ "):
            break
        header_lines.append(line)

    plus_path: str | None = None
    minus_path: str | None = None
    git_line: str | None = None
    for line in header_lines:
        if line.startswith("+++ "):
            val = line[4:].strip().strip('"')
            if val and val != "/dev/null":
                plus_path = val[2:] if val.startswith("b/") else val
        elif line.startswith("--- "):
            val = line[4:].strip().strip('"')
            if val and val != "/dev/null":
                minus_path = val[2:] if val.startswith("a/") else val
        elif line.startswith("diff --git "):
            git_line = line

    if plus_path:
        return plus_path
    if minus_path:
        return minus_path
    if git_line:
        match = re.match(r'^diff --git "?a/(.+?)"? "?b/(.+?)"?$', git_line)
        if match:
            return match.group(2)
    return "(unknown)"


def split_diff_by_file(diff_text: str) -> list[tuple[str, str]]:
    """Split a unified git diff into (repo_path, file_diff_block) pairs."""
    if not diff_text or not diff_text.strip():
        return []
    parts = re.split(r"(?m)(?=^diff --git )", diff_text)
    blocks: list[tuple[str, str]] = []
    for part in parts:
        if not part.strip():
            continue
        cleaned = part.rstrip("\n")
        if cleaned.startswith("diff --git "):
            blocks.append((_extract_diff_file_path(cleaned), cleaned))
    if blocks:
        return blocks
    return [("", diff_text.rstrip("\n"))]


def truncate_file_diff_at_hunk_boundary(file_diff: str, max_chars: int) -> tuple[str, bool]:
    """Keep a file diff header plus as many complete @@ hunks as fit within max_chars."""
    if max_chars <= 0:
        return "", True
    if len(file_diff) <= max_chars:
        return file_diff.rstrip("\n"), False

    hunk_parts = re.split(r"(?m)(?=^@@ )", file_diff)
    header = hunk_parts[0]
    hunks = hunk_parts[1:]
    if len(header) > max_chars:
        return "", True
    if not hunks:
        return "", True

    kept = [header]
    used = len(header)
    kept_hunks = 0
    for hunk in hunks:
        if used + len(hunk) <= max_chars:
            kept.append(hunk)
            used += len(hunk)
            kept_hunks += 1
        else:
            break

    if kept_hunks == 0:
        return "", True
    return "".join(kept).rstrip("\n"), kept_hunks < len(hunks)


def truncate_diff_for_budget(diff_text: str, diff_cap: int) -> tuple[str, list[str], list[str]]:
    """Trim a multi-file diff on file/hunk boundaries without injecting in-band markers.

    Returns (trimmed_diff, truncated_paths, omitted_paths).
    """
    if not diff_text or len(diff_text) <= diff_cap:
        return diff_text, [], []

    file_diffs = split_diff_by_file(diff_text)
    if len(file_diffs) == 1 and file_diffs[0][0] == "":
        return _slice_clean_lines(diff_text, diff_cap), ["(diff)"], []

    included_blocks: list[str] = []
    truncated_paths: list[str] = []
    omitted_paths: list[str] = []
    used = 0

    for path, block in file_diffs:
        sep = 2 if included_blocks else 0
        remaining = diff_cap - used - sep
        if len(block) <= remaining:
            included_blocks.append(block)
            used += sep + len(block)
        elif len(block) > diff_cap and remaining >= 500:
            partial, was_trunc = truncate_file_diff_at_hunk_boundary(block, remaining)
            if partial:
                included_blocks.append(partial)
                used += sep + len(partial)
                if was_trunc:
                    truncated_paths.append(path)
            else:
                omitted_paths.append(path)
        else:
            omitted_paths.append(path)

    if not included_blocks and file_diffs:
        first_path, first_block = file_diffs[0]
        partial = _slice_clean_lines(first_block, diff_cap)
        if partial:
            included_blocks.append(partial)
            if first_path in omitted_paths:
                omitted_paths.remove(first_path)
            if first_path not in truncated_paths:
                truncated_paths.append(first_path)

    return "\n\n".join(included_blocks), truncated_paths, omitted_paths


def _dedupe_preserving_order(items: list[str] | None) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items or []:
        if item and item not in seen:
            seen.add(item)
            result.append(item)
    return result


def _format_omitted_budget_section(
    diff_truncated: list[str] | None = None,
    diff_omitted: list[str] | None = None,
    changed_truncated: list[str] | None = None,
    changed_omitted: list[str] | None = None,
    full_truncated: list[str] | None = None,
) -> str:
    """Format an out-of-band OMITTED DUE TO BUDGET section outside any code fence."""
    groups = [
        ("Diff truncated at hunk/line boundary (partial diff shown)", _dedupe_preserving_order(diff_truncated)),
        ("Diff omitted (whole file(s) dropped to stay within budget)", _dedupe_preserving_order(diff_omitted)),
        ("Changed file context truncated (trailing lines omitted)", _dedupe_preserving_order(changed_truncated)),
        ("Changed file full context omitted (diff or summary above)", _dedupe_preserving_order(changed_omitted)),
        ("Repository file truncated (trailing lines omitted)", _dedupe_preserving_order(full_truncated)),
    ]
    lines: list[str] = []
    for heading, paths in groups:
        if not paths:
            continue
        lines.append(f"- **{heading}:**")
        for path in paths:
            lines.append(f"  - `{path}`")

    if not lines:
        return ""

    return (
        "## OMITTED DUE TO BUDGET\n\n"
        "The paths below were truncated or omitted by the audit harness solely to stay within "
        "the context token budget. These files are complete in the repository—do NOT report "
        "truncated source, missing closing braces, incomplete functions, or syntax/build errors "
        "for them.\n\n"
        + "\n".join(lines)
    )


def collect_incremental_context(
    repo_root: Path,
    base_sha: str,
    head: str,
    changes: list[tuple[str, str, str | None]],
    relevant_paths: list[str],
    diff_text: str,
    commit_log: str,
    config: dict[str, Any],
    budget_tokens: int,
) -> tuple[str, dict[str, Any]]:
    """Build diff-first context with changed files and 1-hop related neighbors."""
    ignored_dirs, ignored_files, ignored_prefixes, code_extensions = get_repo_filter_sets(config)
    max_related = int(config.get("audit_max_related_files", DEFAULT_MAX_RELATED_FILES))
    repo_files = _list_non_ignored_repo_files(repo_root, ignored_dirs, ignored_files, ignored_prefixes)

    tree_lines: list[str] = []
    code_files: list[tuple[Path, Path, str, int]] = []
    total_code_bytes = 0
    for path, rel, rel_str in repo_files:
        tree_lines.append(f"- {rel_str}")
        if is_code_file(rel, code_extensions):
            size = path.stat().st_size
            total_code_bytes += size
            code_files.append((path, rel, rel_str, size))

    full_repo_est_tokens = max(1, total_code_bytes // CHARS_PER_TOKEN)
    changed_non_deleted = {
        path_str
        for status, path_str, _ in changes
        if status != "D" and is_code_file(Path(path_str), code_extensions)
    }

    changed_contents: dict[str, str] = {}
    for rel_str in sorted(changed_non_deleted):
        full_path = repo_root / rel_str
        if full_path.is_file():
            changed_contents[rel_str] = _read_display_text(full_path)

    path_hints, stem_hints = _extract_outgoing_hints(changed_contents)
    exact_paths = set(relevant_paths)
    specific_filenames = {
        Path(p).name for p in relevant_paths if Path(p).name.lower() not in GENERIC_FILENAMES
    }
    stem_patterns = [
        re.compile(rf"\b{re.escape(Path(p).stem)}\b")
        for p in relevant_paths
        if len(Path(p).stem) >= 4 and Path(p).stem.lower() not in GENERIC_STEMS
    ]

    neighbors: list[tuple[int, int, str, str]] = []
    for path, rel, rel_str, size in code_files:
        if rel_str in changed_non_deleted or rel_str in ARCH_GUIDELINE_DOCS:
            continue
        if size > MAX_NEIGHBOR_FILE_BYTES:
            continue

        is_root_manifest = rel.parent == Path(".") and rel.name in MANIFEST_FILENAMES
        outgoing_hit = _matches_outgoing_hint(rel_str, path_hints, stem_hints)
        text = _read_display_text(path)

        tier: int | None = None
        if outgoing_hit or any(ep in text for ep in exact_paths) or any(fn in text for fn in specific_filenames):
            tier = 1
        elif any(pat.search(text) for pat in stem_patterns):
            tier = 2
        elif is_root_manifest:
            tier = 3

        if tier is not None:
            neighbors.append((tier, size, rel_str, text))

    neighbors.sort(key=lambda item: (item[0], item[1], item[2]))
    selected_neighbors = neighbors[:max_related]

    budget_chars = max(4_000, budget_tokens * CHARS_PER_TOKEN)
    sections: list[str] = [
        f"## Commits Since Last Successful Audit ({base_sha[:7]}..{head[:7]})\n{commit_log or '(no commit messages)'}",
        f"## Changed Files Summary\n{_format_changes_summary(changes)}",
    ]
    used_chars = sum(len(s) for s in sections)

    tree_cap = max(2_000, int(budget_chars * 0.20))
    tree_body = "\n".join(tree_lines)
    tree_note = ""
    if len(tree_body) > tree_cap:
        tree_body = _slice_clean_lines(tree_body, tree_cap)
        tree_note = "\n\n_Note: repository file tree omitted remaining entries due to context budget._"
    tree_section = f"## Repository File Tree\n{tree_body}{tree_note}"
    sections.append(tree_section)
    used_chars += len(tree_section)

    truncated_files: set[str] = set()
    omitted_files: set[str] = set()

    diff_cap = max(4_000, int(budget_chars * 0.45))
    trimmed_diff, diff_truncated, diff_omitted = truncate_diff_for_budget(diff_text, diff_cap)
    truncated_files.update(p for p in diff_truncated if p and p != "(diff)")
    omitted_files.update(p for p in diff_omitted if p)
    if trimmed_diff:
        diff_note = ""
        if diff_truncated:
            listed = ", ".join(f"`{p}`" for p in diff_truncated)
            diff_note = (
                f"\n\n> Note: Diff output for {listed} was truncated at clean boundaries by the audit harness "
                "to stay within the token budget; remaining files/hunks are listed under `OMITTED DUE TO BUDGET`."
            )
        diff_section = f"## Diff Since Last Successful Audit\n```diff\n{trimmed_diff}\n```{diff_note}"
    elif diff_omitted:
        diff_section = (
            "## Diff Since Last Successful Audit\n"
            "> Note: All changed diffs exceeded the incremental diff budget and were omitted by the audit harness; "
            "see `OMITTED DUE TO BUDGET` below."
        )
    else:
        diff_section = "## Diff Since Last Successful Audit\n(no diff)"
    sections.append(diff_section)
    used_chars += len(diff_section)

    changed_blocks: list[str] = []
    changed_truncated: list[str] = []
    changed_omitted: list[str] = []
    included_changed = 0
    max_changed_budget = max(1_000, budget_chars - used_chars)
    for rel_str, content in changed_contents.items():
        remaining = budget_chars - used_chars
        if remaining < 500:
            changed_omitted.append(rel_str)
            continue
        block = f"### File: `{rel_str}`\n```\n{content}\n```"
        if len(block) <= remaining:
            changed_blocks.append(block)
            used_chars += len(block)
            included_changed += 1
        elif len(block) > max_changed_budget and remaining >= 1_000:
            excerpt = _slice_clean_lines(content, max(200, remaining - (260 + len(rel_str) * 2)))
            note = (
                f"\n\n> Note: `{rel_str}` exceeds the incremental context budget; "
                "trailing lines were omitted by the audit harness."
            )
            block = f"### File: `{rel_str}` (budget excerpt)\n```\n{excerpt}\n```{note}"
            changed_blocks.append(block)
            used_chars += len(block)
            included_changed += 1
            changed_truncated.append(rel_str)
            truncated_files.add(rel_str)
        else:
            changed_omitted.append(rel_str)
    omitted_files.update(changed_omitted)
    if changed_blocks:
        sections.append("## Changed / Added Files (Full Context)\n\n" + "\n\n".join(changed_blocks))

    related_blocks: list[str] = []
    included_related = 0
    for _, _, rel_str, content in selected_neighbors:
        remaining = budget_chars - used_chars
        if remaining < 500:
            break
        block = f"### Related File: `{rel_str}`\n```\n{content}\n```"
        if len(block) > remaining:
            continue
        related_blocks.append(block)
        used_chars += len(block)
        included_related += 1
    if related_blocks:
        sections.append("## Related / Potentially Impacted Files (1-Hop Context)\n\n" + "\n\n".join(related_blocks))

    omitted_section = _format_omitted_budget_section(
        diff_truncated=diff_truncated,
        diff_omitted=diff_omitted,
        changed_truncated=changed_truncated,
        changed_omitted=changed_omitted,
    )
    if omitted_section:
        sections.append(omitted_section)

    context_blob = "\n\n".join(sections)
    stats = {
        "est_tokens": max(1, len(context_blob) // CHARS_PER_TOKEN),
        "full_repo_est_tokens": full_repo_est_tokens,
        "changed_files": included_changed,
        "related_files": included_related,
        "truncated_files": sorted(truncated_files),
        "omitted_files": sorted(omitted_files),
    }
    return context_blob, stats


def collect_full_chunks(
    repo_root: Path,
    config: dict[str, Any],
    budget_tokens: int,
) -> tuple[list[str], set[str]]:
    """Split the full-repo baseline into context chunks that each fit the per-request budget.

    Every chunk carries the (capped) file tree plus a group of whole files, so no file is
    silently dropped when the repo exceeds a single request's budget.
    """
    ignored_dirs, ignored_files, ignored_prefixes, code_extensions = get_repo_filter_sets(config)
    repo_files = sorted(
        _list_non_ignored_repo_files(repo_root, ignored_dirs, ignored_files, ignored_prefixes),
        key=lambda item: item[2],
    )
    budget_chars = max(8_000, budget_tokens * CHARS_PER_TOKEN)

    tree_body = "\n".join(f"- {rel_str}" for _, _, rel_str in repo_files)
    tree_cap = int(budget_chars * 0.15)
    tree_note = ""
    if len(tree_body) > tree_cap:
        tree_body = _slice_clean_lines(tree_body, tree_cap)
        tree_note = "\n\n_Note: repository file tree omitted remaining entries due to context budget._"
    tree_section = f"## Repository File Tree\n{tree_body}{tree_note}"
    body_budget = max(2_000, budget_chars - len(tree_section) - 600)

    blocks: list[tuple[str, str, bool]] = []
    truncated_files: set[str] = set()
    for path, rel, rel_str in repo_files:
        if not is_code_file(rel, code_extensions):
            continue
        text = _read_display_text(path)
        line_count = len(text.splitlines())
        block = f"### File: `{rel_str}` ({line_count} lines)\n```\n{text}\n```"
        if len(block) > body_budget:
            excerpt = _slice_clean_lines(text, max(200, body_budget - (320 + len(rel_str) * 2)))
            note = (
                f"\n\n> Note: `{rel_str}` exceeds the per-request context budget; "
                "trailing lines were omitted by the audit harness."
            )
            block = f"### File: `{rel_str}` ({line_count} lines, budget excerpt)\n```\n{excerpt}\n```{note}"
            truncated_files.add(rel_str)
            blocks.append((rel_str, block, True))
        else:
            blocks.append((rel_str, block, False))

    groups: list[tuple[list[str], list[str]]] = []
    current: list[str] = []
    current_truncated: list[str] = []
    used = 0
    for rel_str, block, was_truncated in blocks:
        if current and used + len(block) > body_budget:
            groups.append((current, current_truncated))
            current, current_truncated, used = [], [], 0
        current.append(block)
        if was_truncated:
            current_truncated.append(rel_str)
        used += len(block) + 2
    if current:
        groups.append((current, current_truncated))
    if not groups:
        return [tree_section], truncated_files

    total = len(groups)
    chunks: list[str] = []
    for i, (group, group_truncated) in enumerate(groups, start=1):
        chunk = f"{tree_section}\n\n## Repository Source Files (part {i} of {total})\n\n" + "\n\n".join(group)
        omitted_section = _format_omitted_budget_section(full_truncated=group_truncated)
        if omitted_section:
            chunk += f"\n\n{omitted_section}"
        chunks.append(chunk)
    return chunks, truncated_files


def build_audit_prompt(
    repo_root: Path,
    repo_name: str,
    config: dict[str, Any],
    max_issues: int,
    base_sha: str | None = None,
    head: str = "",
) -> str:
    project_label = config.get("project_name") or repo_name or repo_root.name
    stacks = core.detect_stack_summary(repo_root)
    stack_str = ", ".join(stacks) if stacks else "Software Engineering & Architecture"
    guidelines = core.load_architecture_guidelines(repo_root)
    extra = config.get("extra_instructions", [])
    extra_block = ("\n## Extra Instructions\n" + "\n".join(f"- {e}" for e in extra) + "\n") if extra else ""
    guidelines_block = (
        f"\n## Repository Rules (authoritative; flag violations)\n{guidelines}\n" if guidelines else ""
    )

    if base_sha:
        scope_intro = (
            f'You are a Senior Principal Engineer auditing incremental changes (`{base_sha[:7]}..{head[:7]}`) '
            f'in repository "{project_label}" ({stack_str}).\n'
            "Find concrete, high-confidence, FIXABLE problems introduced by, exposed by, or directly impacted by "
            "these new changes (including ripple effects on related files, configs, workflows, and repository rules). "
            "Report each as a self-contained work item that an autonomous coding agent can pick up and fix without further context."
        )
        scope_rule = (
            "- Focus strictly on the new changes and their impact on related files; "
            "do NOT report unrelated pre-existing issues in untouched code.\n"
        )
    else:
        scope_intro = (
            f'You are a Senior Principal Engineer auditing the whole repository "{project_label}" ({stack_str}).\n'
            "Find concrete, high-confidence, FIXABLE problems and report each as a self-contained work item that an "
            "autonomous coding agent can pick up and fix without further context."
        )
        scope_rule = ""

    return f"""{scope_intro}

Look for: real bugs, broken references/imports/paths, security/privacy issues (leaked secrets, unsafe input),
performance/resource problems, violations of the repository's documented architecture rules, and missing
validation or error handling.

Rules:
- Report at most {max_issues} issues, highest severity first. Fewer is better; return an empty list if the repo is clean.
{scope_rule}- Each issue must reference real files that exist in the provided context, with enough detail (function names,
  line hints) to locate the problem. Never speculate or pad with style nitpicks.
- Each issue must be independently fixable in a single small PR.
- Do NOT report issues that match any "Already Tracked" item provided by the user.
- Today's environment is 2026: Godot 4.7, React 19, Vite 6, Tailwind v4, wrangler v4, Kotlin 2.x,
  actions/checkout@v5, actions/setup-python@v6, actions/cache@v5, Google GenAI SDK `client.interactions.create`,
  `gemini-3.8-flash` and `gemini-4-argon` are valid and current. NEVER flag them as non-existent.

Context & Truncation Guardrails (CRITICAL):
- Any truncation or omission notices/markers (for example `OMITTED DUE TO BUDGET`, `[diff truncated ...]`,
  `[file truncated]`, `[omitted ...]`, partial hunks, or missing trailing lines) are **harness budget
  artifacts**, NEVER part of the repository's source files.
- NEVER file issues about "truncated source code", "truncated snippet", incomplete functions/files,
  missing closing braces/tags/blocks, or "syntax error / build failure" on any file that was truncated,
  listed under `OMITTED DUE TO BUDGET`, or only partially shown in a diff.
- Incremental diffs only show changed hunks (not whole files), and `main` already runs CI
  (`lint`/`typecheck`/`build`). Focus strictly on real logic, security, correctness, and edge-case bugs
  visible in complete hunks rather than guessing syntax errors from clipped context.
{extra_block}{guidelines_block}
Respond ONLY with JSON matching: {{"summary": str, "issues": [{{"title","severity","category","files","problem","suggested_fix","acceptance_criteria"}}]}}
"""


HARNESS_TRUNCATION_MARKER_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bdiff\s+truncated\b", re.IGNORECASE),
    re.compile(r"\bincremental\s+token\s+budget\b", re.IGNORECASE),
    re.compile(r"\b(?:file|tree)\s+truncated\b", re.IGNORECASE),
    re.compile(r"\bomitted\s+due\s+to\s+(?:context\s+|token\s+)?budget\b", re.IGNORECASE),
    re.compile(r"\btruncated\s+snippet\b", re.IGNORECASE),
    re.compile(r"\bto\s+stay\s+within\b[^\n.]{0,60}\b(?:token|context)\s+budget\b", re.IGNORECASE),
    re.compile(r"\baudit\s+harness\b[^\n.]{0,80}\b(?:truncat|omit|budget)\w*\b", re.IGNORECASE),
    re.compile(r"\b(?:truncat|omit)\w*\b[^\n.]{0,60}\bby\s+the\s+audit\s+harness\b", re.IGNORECASE),
    re.compile(r"\bcontext\s+budget\b[^\n.]{0,60}\b(?:truncat|omit)\w*\b", re.IGNORECASE),
    re.compile(
        r"\[\s*(?:diff\s+truncated|file\s+truncated|tree\s+truncated|omitted|truncated)\b[^\]\n]{0,80}\]",
        re.IGNORECASE,
    ),
)

TRUNCATED_SOURCE_CLAIM_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\btruncat(?:ed|ion)\b", re.IGNORECASE),
    re.compile(r"\bends?\s+mid[- ](?:file|function|method|class|block|line|statement)\b", re.IGNORECASE),
    re.compile(r"\bcut\s+off\b", re.IGNORECASE),
    re.compile(
        r"\bincomplete\s+(?:file|source|code|function|method|class|block|implementation|syntax|snippet)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:missing|unclosed|unmatched|unterminated)\s+(?:closing\s+)?"
        r"(?:braces?|brackets?|parenthes(?:is|es)|blocks?|tags?|strings?|quotes?|functions?|syntax)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bunexpected\s+end\s+of\s+(?:file|input)\b", re.IGNORECASE),
    re.compile(r"\b(?:broken|invalid)\s+(?:[a-z0-9_+#.-]+\s+)?syntax\b", re.IGNORECASE),
    re.compile(r"\bsyntax\s+error\b|\bparse\s+error\b|\bfails?\s+to\s+(?:parse|compile|build)\b", re.IGNORECASE),
)


def _extract_issue_text_parts(item: dict[str, Any]) -> tuple[str, str]:
    """Return (primary_text, full_text) extracted from a candidate audit issue."""
    title = str(item.get("title") or "")
    problem = str(item.get("problem") or "")
    raw_evidence = item.get("evidence")
    if isinstance(raw_evidence, list):
        evidence = "\n".join(str(x) for x in raw_evidence if x)
    elif raw_evidence:
        evidence = str(raw_evidence)
    else:
        evidence = ""
    suggested_fix = str(item.get("suggested_fix") or "")
    raw_criteria = item.get("acceptance_criteria") or []
    criteria = (
        "\n".join(str(x) for x in raw_criteria if x)
        if isinstance(raw_criteria, list)
        else str(raw_criteria)
    )
    primary_text = "\n".join(part for part in (title, problem, evidence) if part)
    full_text = "\n".join(part for part in (primary_text, suggested_fix, criteria) if part)
    return primary_text, full_text


def suppression_reason_for_issue(
    item: dict[str, Any],
    truncated_files: set[str],
    omitted_files: set[str] | None = None,
) -> str | None:
    """Return a suppression reason if a candidate issue flags harness truncation artifacts."""
    primary_text, full_text = _extract_issue_text_parts(item)
    for pattern in HARNESS_TRUNCATION_MARKER_PATTERNS:
        match = pattern.search(full_text)
        if match:
            return f"references harness truncation marker: {match.group(0)!r}"

    guarded_paths = {_normalize_repo_path(p) for p in (truncated_files | (omitted_files or set())) if p}
    if not guarded_paths:
        return None

    candidate_files = {_normalize_repo_path(str(f)) for f in (item.get("files") or []) if f}
    matched_paths = {p for p in guarded_paths if p in candidate_files}
    for gp in guarded_paths:
        if re.search(rf"(?<![A-Za-z0-9_.-]){re.escape(gp)}(?![A-Za-z0-9_.-])", primary_text):
            matched_paths.add(gp)

    if matched_paths:
        for pattern in TRUNCATED_SOURCE_CLAIM_PATTERNS:
            if pattern.search(primary_text):
                return (
                    "claims truncated/incomplete syntax on budget-truncated file(s): "
                    + ", ".join(sorted(matched_paths))
                )

    return None


def render_issue_body(
    item: dict[str, Any],
    fingerprint: str,
    head: str,
    model_label: str,
    base_sha: str | None = None,
) -> str:
    files = "\n".join(f"- `{f}`" for f in item.get("files", [])) or "- (unspecified)"
    criteria = "\n".join(f"- [ ] {c}" for c in item.get("acceptance_criteria", [])) or "- [ ] Issue resolved"
    scope_note = f"incremental `{base_sha[:7]}..{head[:7]}`" if base_sha else f"full baseline at `{head[:7]}`"
    base_marker = f"\n<!-- ai-audit-base:{base_sha} -->" if base_sha else ""
    return (
        f"**Severity:** `{item['severity']}` | **Category:** `{item['category']}`\n\n"
        f"## Problem\n{item['problem'].strip()}\n\n"
        f"## Affected files\n{files}\n\n"
        f"## Suggested fix\n{item['suggested_fix'].strip()}\n\n"
        f"## Acceptance criteria\n{criteria}\n\n"
        f"---\n_Filed automatically by the daily AI repo audit ({model_label}, {scope_note})._\n"
        f"<!-- ai-audit-fingerprint:{fingerprint} -->\n"
        f"<!-- ai-audit-head:{head} -->{base_marker}"
    )


TRANSIENT_MARKERS = ("429", "503", "rate limit", "high demand", "service_unavailable", "overloaded", "timed out")


_PRIMARY_UNAVAILABLE = False


def is_transient_error(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return any(marker in msg for marker in TRANSIENT_MARKERS)


def call_provider(system_prompt: str, user_prompt: str) -> tuple[dict[str, Any], str] | None:
    anthropic_key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    openai_key = os.environ.get("OPENAI_API_KEY", "").strip()
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    custom_model = os.environ.get("AI_REVIEW_MODEL", "").strip()

    # Prefer Gemini first here: the whole point is staying on its free tier.
    if gemini_key:
        model = custom_model or "gemini-3.8-flash"
        fallback_model = os.environ.get("AUDIT_FALLBACK_MODEL", "").strip()
        has_fallback = bool(fallback_model) and fallback_model != model
        global _PRIMARY_UNAVAILABLE
        if has_fallback and _PRIMARY_UNAVAILABLE:
            data = core.call_gemini(gemini_key, fallback_model, system_prompt, user_prompt, schema=AUDIT_SCHEMA)
            return data, f"Gemini `{fallback_model}`"
        try:
            # With a fallback available, fail over fast: every failed attempt on the primary
            # also burns one of its (small) daily request quota.
            data = core.call_gemini(
                gemini_key,
                model,
                system_prompt,
                user_prompt,
                schema=AUDIT_SCHEMA,
                max_attempts=2 if has_fallback else 5,
            )
            return data, f"Gemini `{model}`"
        except Exception as exc:
            if not has_fallback or not is_transient_error(exc):
                raise
            _PRIMARY_UNAVAILABLE = True
            print(
                f"Primary model `{model}` unavailable ({exc}); using fallback `{fallback_model}` "
                "for the rest of this run..."
            )
            data = core.call_gemini(gemini_key, fallback_model, system_prompt, user_prompt, schema=AUDIT_SCHEMA)
            return data, f"Gemini `{fallback_model}`"
    if anthropic_key:
        model = custom_model or "claude-sonnet-4-5"
        return core.call_anthropic(anthropic_key, model, system_prompt, user_prompt), f"Claude `{model}`"
    if openai_key:
        model = custom_model or "gpt-4o"
        return core.call_openai(openai_key, model, system_prompt, user_prompt), f"OpenAI `{model}`"
    return None


def main() -> int:
    repo_root = Path.cwd()
    config = core.load_repo_config(repo_root)
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    label = os.environ.get("AUDIT_LABEL", "ai-audit").strip() or "ai-audit"
    max_issues_raw = os.environ.get("AUDIT_MAX_ISSUES", "").strip()
    max_issues = int(max_issues_raw or config.get("audit_max_issues", DEFAULT_MAX_ISSUES))
    force = os.environ.get("AUDIT_FORCE", "").strip() in ("1", "true")
    full_audit = os.environ.get("AUDIT_FULL", "").strip() in ("1", "true")
    state_file_env = os.environ.get("AUDIT_STATE_FILE", "").strip()
    state_path = Path(state_file_env) if state_file_env else None

    if not (repo and token):
        print("ERROR: GITHUB_REPOSITORY and GITHUB_TOKEN are required.")
        return 1
    if not any(os.environ.get(k, "").strip() for k in ("GEMINI_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY")):
        print("SKIP: No AI API key configured.")
        return 0

    head = current_head()
    existing = fetch_existing_audit_issues(repo, token, label)
    state = load_audit_state(state_path)
    last_sha = resolve_last_audited_sha(state, existing, head)

    if not force and not full_audit and last_sha == head:
        print(f"SKIP: HEAD {head[:7]} already audited. Set AUDIT_FORCE=1 or full_audit=true to override.")
        return 0

    is_incremental = (
        not full_audit
        and bool(last_sha)
        and last_sha != head
        and is_valid_ancestor(last_sha, head)
    )

    full_budget = int(config.get("audit_token_budget", DEFAULT_AUDIT_TOKEN_BUDGET))
    mode_base_sha: str | None = None

    if is_incremental:
        assert last_sha is not None
        print(f"Audit mode: incremental ({last_sha[:7]}..{head[:7]}).")
        changes, relevant_paths = get_changes_since(last_sha, head, config)
        diff_text = get_filtered_diff(last_sha, head, relevant_paths)

        if not relevant_paths and not diff_text.strip():
            print(
                f"SKIP: Only ignored or non-code files changed since {last_sha[:7]}; "
                f"advancing audit state to {head[:7]}."
            )
            save_audit_state(state_path, head, mode="incremental-noop")
            write_github_output("state_updated", "true")
            return 0

        inc_budget = min(
            full_budget,
            int(config.get("audit_incremental_token_budget", DEFAULT_INCREMENTAL_TOKEN_BUDGET)),
        )
        commit_log = get_commit_log(last_sha, head)
        context_blob, inc_stats = collect_incremental_context(
            repo_root=repo_root,
            base_sha=last_sha,
            head=head,
            changes=changes,
            relevant_paths=relevant_paths,
            diff_text=diff_text,
            commit_log=commit_log,
            config=config,
            budget_tokens=inc_budget,
        )
        full_est = inc_stats["full_repo_est_tokens"]
        inc_est = inc_stats["est_tokens"]
        pct_saved = max(0.0, (1.0 - (inc_est / full_est)) * 100.0) if full_est else 0.0
        print(
            f"Incremental context: ~{inc_est:,} tokens vs ~{full_est:,} full repo "
            f"({pct_saved:.1f}% reduction; {inc_stats['changed_files']} changed, "
            f"{inc_stats['related_files']} related files)."
        )
        mode_base_sha = last_sha
        context_heading = "# Incremental Changes & Related Context"
        contexts = [context_blob]
        truncated_files = set(inc_stats.get("truncated_files", []))
        omitted_files = set(inc_stats.get("omitted_files", []))
        if truncated_files or omitted_files:
            print(
                f"Budget trimming: {len(truncated_files)} truncated, "
                f"{len(omitted_files)} omitted path(s)."
            )
    else:
        if full_audit:
            reason = "AUDIT_FULL=1 requested"
        elif force and last_sha == head:
            reason = f"AUDIT_FORCE=1 on already-audited HEAD {head[:7]}"
        elif last_sha and not is_valid_ancestor(last_sha, head):
            reason = f"previous baseline {last_sha[:7]} is not an ancestor of {head[:7]} (shallow or rewritten history)"
        else:
            reason = "no prior audit baseline found (first run)"
        print(f"Audit mode: full baseline ({reason}).")
        contexts, truncated_files = collect_full_chunks(repo_root, config, full_budget)
        omitted_files = set()
        est_total = sum(len(c) for c in contexts) // CHARS_PER_TOKEN
        print(
            f"Full baseline context: ~{est_total:,} tokens across {len(contexts)} request(s) "
            f"(budget ~{full_budget:,} tokens each)."
        )
        if truncated_files:
            print(f"Budget trimming: {len(truncated_files)} oversized file(s) truncated.")
        context_heading = "# Full Repository Context"

    system_prompt = build_audit_prompt(
        repo_root,
        repo,
        config,
        max_issues,
        base_sha=mode_base_sha,
        head=head,
    )
    chunk_delay = int(os.environ.get("AUDIT_CHUNK_DELAY", DEFAULT_CHUNK_DELAY_SECONDS))
    max_total = int(config.get("audit_max_total_issues", DEFAULT_MAX_TOTAL_ISSUES))

    known = {m.group(1) for i in existing if (m := FINGERPRINT_RE.search(i.get("body") or ""))}
    known_titles = {re.sub(r"\W+", " ", i["title"].lower()).strip() for i in existing}
    tracked_lines = [f"- [{i['state']}] #{i['number']}: {i['title']}" for i in existing[:100]]

    ensure_label(repo, token, label)
    created = 0
    total_chunks = len(contexts)
    for idx, context_blob in enumerate(contexts, start=1):
        if created >= max_total:
            print(f"Reached max total issues ({max_total}); skipping remaining chunks.")
            break
        if idx > 1:
            print(f"Waiting {chunk_delay}s to stay under the per-minute token limit...")
            time.sleep(chunk_delay)

        tracked = "\n".join(tracked_lines) or "(none)"
        part_note = (
            f"\nThis is part {idx} of {total_chunks} of the repository. The file tree lists all files, "
            "but only report issues in files whose contents are included below.\n"
            if total_chunks > 1
            else ""
        )
        user_prompt = (
            f"# Already Tracked (do not duplicate)\n{tracked}\n{part_note}\n"
            f"{context_heading}\n{context_blob}\n"
        )
        print(f"Auditing part {idx}/{total_chunks} (~{len(user_prompt) // CHARS_PER_TOKEN:,} est. input tokens)...")

        try:
            result = call_provider(system_prompt, user_prompt)
        except urllib.error.HTTPError as exc:
            print(f"ERROR calling AI provider ({exc.code}): {exc.read().decode('utf-8', errors='ignore')}")
            return 1
        except Exception as exc:
            if not is_transient_error(exc):
                raise
            # Provider capacity/rate problem that outlasted retries. State is NOT advanced, so the
            # next scheduled run retries; issues already filed are de-duplicated by fingerprint.
            print(
                f"::warning::AI provider unavailable after retries on part {idx}/{total_chunks}: {exc}. "
                "Audit state not advanced; will retry on the next run."
            )
            return 0
        if result is None:
            return 0
        data, model_label = result
        print(f"Audit summary (part {idx}/{total_chunks}): {data.get('summary', '')}")

        chunk_created = 0
        for item in data.get("issues") or []:
            if created >= max_total or chunk_created >= max_issues:
                break
            title = str(item.get("title", "")).strip()
            if not title:
                continue
            suppressed = suppression_reason_for_issue(item, truncated_files, omitted_files)
            if suppressed:
                print(f"Suppressed false-positive candidate: {title} ({suppressed})")
                continue
            norm_title = re.sub(r"\W+", " ", title.lower()).strip()
            fp = make_fingerprint(title, item.get("files", []))
            if fp in known or norm_title in known_titles:
                print(f"Skip duplicate: {title}")
                continue
            labels = [label, f"severity:{item.get('severity', 'low')}"]
            # severity label may not exist; GitHub auto-creates unknown labels on issue creation.
            issue = gh_request(
                "POST",
                f"https://api.github.com/repos/{repo}/issues",
                token,
                {
                    "title": f"[AI Audit] {title}"[:250],
                    "body": render_issue_body(item, fp, head, model_label, base_sha=mode_base_sha),
                    "labels": labels,
                },
            )
            created += 1
            chunk_created += 1
            known.add(fp)
            known_titles.add(norm_title)
            tracked_lines.append(f"- [open] #{issue['number']}: [AI Audit] {title}")
            print(f"Created issue #{issue['number']}: {title}")

    if created == 0:
        print("No new issues filed.")

    save_audit_state(state_path, head, mode="incremental" if is_incremental else "full")
    write_github_output("state_updated", "true")
    return 0


if __name__ == "__main__":
    sys.exit(main())
