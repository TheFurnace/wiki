#!/usr/bin/env python3
"""
Portable zero-dependency Python 3 CLI for the Obsidian LLM Wiki plugin.

Uses only the Python 3 standard library for Linux, macOS, and Windows portability.
Designed for parallel-agent safety: append-only checkpoints, frontmatter-driven
queries/indices, lockfile-protected index/compact/commit operations, and opt-in
file-scoped git commits.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import math
import os
import re
import secrets
import shutil
import statistics
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any, Iterator

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
ASSETS_DIR = PLUGIN_ROOT / "assets"
TEMPLATES_DIR = ASSETS_DIR / "templates"
VIEWS_DIR = ASSETS_DIR / "views"

RAW_DIRS = ["raw/sources", "raw/captures", "raw/assets"]
TOP_CONTENT_DIRS = ["topics", "syntheses", "projects"]
IGNORED_DIRS = {".git", ".obsidian", ".wiki.lock", "__pycache__", "node_modules"}

VALID_WORK_KINDS = {"stream", "bug", "proposal", "plan", "research", "verification"}
VALID_WORK_STATUSES = {"active", "proposed", "blocked", "parked", "done", "archived"}
VALID_DECISION_STATUSES = {"accepted", "superseded", "draft"}
VALID_PROJECT_STATUSES = {"active", "paused", "archived"}
LIST_KEYS = {"tags", "sources", "aliases"}
BOOL_KEYS = {"compacted"}

STOPWORDS = {
    "a", "about", "an", "and", "are", "as", "at", "be", "been", "being", "but", "by",
    "can", "could", "did", "do", "does", "doing", "done", "for", "from", "had",
    "has", "have", "having", "he", "her", "here", "hers", "him", "his", "how",
    "i", "if", "in", "into", "is", "it", "its", "just", "me", "more", "most",
    "my", "no", "not", "now", "of", "off", "on", "once", "only", "or", "other",
    "our", "out", "over", "own", "same", "she", "should", "so", "some", "such",
    "than", "that", "the", "their", "them", "then", "there", "these", "they",
    "this", "those", "through", "to", "too", "under", "until", "up", "very",
    "was", "we", "were", "what", "when", "where", "which", "while", "who",
    "whom", "why", "will", "with", "would", "you", "your", "yours",
}

PROMPT_EXTRA_STOPWORDS = {
    "add", "also", "ask", "based", "build", "change", "check", "clean", "code",
    "continue", "create", "current", "currently", "debug", "delete", "detail",
    "edit", "error", "existing", "explain", "file", "files", "find", "fix",
    "get", "give", "go", "good", "help", "implement", "improve", "issue",
    "keep", "know", "let", "like", "line", "list", "look", "make", "need",
    "new", "next", "note", "notes", "ok", "okay", "open", "plan", "please",
    "proceed", "project", "read", "refactor", "related", "relevant", "remove",
    "repo", "review", "run", "see", "session", "set", "show", "simple", "start",
    "step", "still", "sure", "take", "tell", "test", "tests", "thank", "thanks",
    "thing", "think", "try", "update", "use", "using", "want", "way", "work",
    "write", "yes",
}

DEFAULT_HOOK_CONFIG: dict[str, Any] = {
    "enabled": True,
    "sessionStart": True,
    "preInvocation": True,
    "maxItems": 4,
    "minScore": 4.5,
    "maxChars": 1600,
}

REQUIRED_FIELDS: dict[str, tuple[str, ...]] = {
    "project": ("slug", "title", "summary", "status", "updated"),
    "work": ("project", "title", "summary", "kind", "status", "updated"),
    "decision": ("project", "title", "summary", "status", "updated"),
    "session": ("project", "title", "summary", "timestamp", "compacted", "updated"),
    "topic": ("title", "summary", "updated"),
    "synthesis": ("title", "summary", "question", "updated"),
}

DEFAULT_COMPACT_THRESHOLD = 5
LOCK_STALE_SECONDS = 120.0
PROJECT_CONFIG_REL = Path(".agents") / "wiki.json"


# ---------------------------------------------------------------------------
# Time, paths, config, and locking
# ---------------------------------------------------------------------------


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def today_utc() -> str:
    return utc_now().strftime("%Y-%m-%d")


def timestamp_utc() -> str:
    return utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")


def filename_timestamp_utc() -> str:
    return utc_now().strftime("%Y-%m-%dT%H%M%SZ")


def expand_path(raw: str | os.PathLike[str]) -> Path:
    return Path(os.path.expanduser(str(raw))).resolve()


def to_posix(rel: Path | str) -> str:
    return str(rel).replace("\\", "/")


def slugify(text: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return cleaned or "untitled"


def get_primary_config_path() -> Path:
    return Path.home() / ".agents" / "wiki.json"


def _legacy_config_path() -> Path:
    if os.name == "nt" and os.environ.get("APPDATA"):
        return Path(os.environ["APPDATA"]) / "wiki" / "config.json"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "wiki" / "config.json"


def get_config_path() -> Path:
    if os.environ.get("WIKI_CONFIG"):
        return expand_path(os.environ["WIKI_CONFIG"])
    primary = get_primary_config_path()
    if primary.is_file():
        return primary
    legacy = _legacy_config_path()
    if legacy.is_file():
        return legacy
    return primary


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def load_config() -> dict[str, Any]:
    return _read_json_dict(get_config_path())


def _resolve_vault_value(raw: str, base_dir: Path | None = None) -> Path:
    expanded = os.path.expanduser(str(raw).strip())
    p = Path(expanded)
    if p.is_absolute() or base_dir is None:
        return p.resolve()
    return (base_dir / p).resolve()


def _path_is_within(child: Path, parent: Path) -> bool:
    c = child.resolve()
    p = parent.resolve()
    if os.name == "nt":
        c = Path(str(c).lower())
        p = Path(str(p).lower())
    try:
        c.relative_to(p)
        return True
    except ValueError:
        return False


def _find_project_config(
    target_cwd: Path,
    global_cfg_path: Path,
    canonical_root: Path | None = None,
) -> Path | None:
    skip_paths = {get_primary_config_path().resolve(), global_cfg_path.resolve()}

    def _walk_up(start: Path) -> Path | None:
        cur = start.resolve()
        if cur.is_file():
            cur = cur.parent
        for directory in (cur, *cur.parents):
            cand = directory / PROJECT_CONFIG_REL
            if cand.is_file():
                try:
                    resolved = cand.resolve()
                except OSError:
                    continue
                if resolved in skip_paths:
                    continue
                return resolved
        return None

    found = _walk_up(target_cwd)
    if found is not None:
        return found
    if canonical_root is not None and canonical_root.resolve() != target_cwd.resolve():
        return _walk_up(canonical_root)
    return None


def _normalize_override_entry(raw_entry: Any) -> dict[str, Any] | None:
    if isinstance(raw_entry, str) and raw_entry.strip():
        return {"vaultDir": raw_entry.strip()}
    if isinstance(raw_entry, dict):
        return raw_entry
    return None


def _match_global_override(
    global_cfg: dict[str, Any],
    target_cwd: Path,
    canonical_root: Path | None = None,
) -> tuple[str | None, Path | None, dict[str, Any]]:
    raw_overrides = global_cfg.get("overrides")
    if not isinstance(raw_overrides, dict) or not raw_overrides:
        return None, None, {}

    candidates: list[tuple[int, Path]] = [(1, target_cwd.resolve())]
    if canonical_root is not None and canonical_root.resolve() != target_cwd.resolve():
        candidates.append((0, canonical_root.resolve()))

    best_rank: tuple[int, int, int] | None = None
    best_result: tuple[str, Path, dict[str, Any]] | None = None

    for raw_key, raw_entry in raw_overrides.items():
        if not isinstance(raw_key, str) or not raw_key.strip():
            continue
        entry = _normalize_override_entry(raw_entry)
        if entry is None:
            continue
        rule_path = expand_path(raw_key)
        for cand_priority, cand_path in candidates:
            if _path_is_within(cand_path, rule_path):
                rank = (len(rule_path.parts), len(str(rule_path)), cand_priority)
                if best_rank is None or rank > best_rank:
                    best_rank = rank
                    best_result = (raw_key, rule_path, entry)

    if best_result is None:
        return None, None, {}
    return best_result


def _merge_hook_config(base: dict[str, Any], raw: Any) -> dict[str, Any]:
    merged = dict(base)
    if not isinstance(raw, dict):
        return merged
    for key in ("enabled", "sessionStart", "preInvocation"):
        if isinstance(raw.get(key), bool):
            merged[key] = raw[key]
    if isinstance(raw.get("maxItems"), int) and not isinstance(raw.get("maxItems"), bool) and raw["maxItems"] > 0:
        merged["maxItems"] = raw["maxItems"]
    if (
        isinstance(raw.get("minScore"), (int, float))
        and not isinstance(raw.get("minScore"), bool)
        and raw["minScore"] >= 0
    ):
        merged["minScore"] = float(raw["minScore"])
    if isinstance(raw.get("maxChars"), int) and not isinstance(raw.get("maxChars"), bool) and raw["maxChars"] >= 200:
        merged["maxChars"] = raw["maxChars"]
    return merged


def _apply_config_layer(
    state: dict[str, Any],
    layer: dict[str, Any],
    *,
    source: str,
    base_dir: Path | None,
) -> None:
    if isinstance(layer.get("vaultDir"), str) and layer["vaultDir"].strip():
        state["wikiDir"] = _resolve_vault_value(layer["vaultDir"], base_dir=base_dir)
        state["wikiDirSource"] = source
    if (
        isinstance(layer.get("compactThreshold"), int)
        and not isinstance(layer.get("compactThreshold"), bool)
        and layer["compactThreshold"] > 0
    ):
        state["compactThreshold"] = int(layer["compactThreshold"])
    if isinstance(layer.get("autoCommit"), bool):
        state["autoCommit"] = layer["autoCommit"]
    if "hooks" in layer:
        state["hooks"] = _merge_hook_config(state["hooks"], layer.get("hooks"))


def resolve_effective_config(
    explicit_vault: str | None = None,
    cwd: str | Path | None = None,
) -> dict[str, Any]:
    target_cwd = expand_path(cwd) if cwd else Path.cwd().resolve()
    cfg_path = get_config_path()
    global_cfg = _read_json_dict(cfg_path)

    state: dict[str, Any] = {
        "wikiDir": (Path.home() / "wiki").resolve(),
        "wikiDirSource": "default",
        "cwd": target_cwd,
        "configPath": cfg_path,
        "configExists": cfg_path.is_file(),
        "projectConfigPath": None,
        "matchedOverride": None,
        "compactThreshold": DEFAULT_COMPACT_THRESHOLD,
        "autoCommit": False,
        "hooks": dict(DEFAULT_HOOK_CONFIG),
    }

    # Layer 1: Global user config top-level
    if global_cfg:
        _apply_config_layer(state, global_cfg, source="global-config", base_dir=cfg_path.parent)

    # Resolve canonical repo root only when needed (to let git worktrees inherit overrides/project configs)
    has_global_overrides = isinstance(global_cfg.get("overrides"), dict) and bool(global_cfg.get("overrides"))
    local_cfg_direct = _find_project_config(target_cwd, cfg_path, canonical_root=None)
    canonical_root: Path | None = None
    if target_cwd.exists() and (local_cfg_direct is None or has_global_overrides):
        _, is_git_repo, worktree_root, canon = get_canonical_repo_root(target_cwd)
        if is_git_repo and canon != worktree_root:
            canonical_root = canon

    # Layer 2: Global user config `overrides` (most specific matching directory / canonical repo root)
    matched_key, matched_root, override_entry = _match_global_override(
        global_cfg, target_cwd, canonical_root=canonical_root
    )
    if matched_key is not None:
        state["matchedOverride"] = matched_key
        _apply_config_layer(state, override_entry, source="global-override", base_dir=matched_root)

    # Layer 3: Project-local `.agents/wiki.json` (nearest ancestor from cwd, else canonical repo root)
    project_cfg_path = local_cfg_direct or _find_project_config(
        target_cwd, cfg_path, canonical_root=canonical_root
    )
    if project_cfg_path is not None:
        state["projectConfigPath"] = project_cfg_path
        project_cfg = _read_json_dict(project_cfg_path)
        if project_cfg:
            _apply_config_layer(
                state,
                project_cfg,
                source="project-config",
                base_dir=project_cfg_path.parent.parent,
            )

    # Layer 4: Environment variable WIKI_DIR
    if os.environ.get("WIKI_DIR"):
        state["wikiDir"] = expand_path(os.environ["WIKI_DIR"])
        state["wikiDirSource"] = "env"

    # Layer 5: Explicit CLI --vault flag
    if explicit_vault:
        state["wikiDir"] = expand_path(explicit_vault)
        state["wikiDirSource"] = "cli"

    state["isOverridden"] = state["wikiDirSource"] in {"project-config", "global-override"}
    return state


def resolve_wiki_dir(explicit: str | None = None, cwd: str | Path | None = None) -> Path:
    return resolve_effective_config(explicit_vault=explicit, cwd=cwd)["wikiDir"]


def resolve_compact_threshold(explicit: int | None = None, cwd: str | Path | None = None) -> int:
    if explicit is not None:
        return max(1, int(explicit))
    return int(resolve_effective_config(cwd=cwd)["compactThreshold"])


def resolve_auto_commit(cwd: str | Path | None = None) -> bool:
    return bool(resolve_effective_config(cwd=cwd)["autoCommit"])


def resolve_hook_config(cwd: str | Path | None = None) -> dict[str, Any]:
    return dict(resolve_effective_config(cwd=cwd)["hooks"])


@contextlib.contextmanager
def vault_lock(wiki_dir: Path, timeout: float = 15.0) -> Iterator[None]:
    """Cross-platform atomic directory lock with stale-lock recovery."""
    wiki_dir.mkdir(parents=True, exist_ok=True)
    lock_dir = wiki_dir / ".wiki.lock"
    owner_file = lock_dir / "owner.json"
    deadline = time.monotonic() + timeout
    acquired = False

    while not acquired:
        try:
            os.mkdir(lock_dir)
            acquired = True
            try:
                owner_file.write_text(
                    json.dumps({"pid": os.getpid(), "acquiredAt": timestamp_utc()}) + "\n",
                    encoding="utf-8",
                )
            except OSError:
                pass
        except FileExistsError:
            try:
                age = time.time() - lock_dir.stat().st_mtime
                if age > LOCK_STALE_SECONDS:
                    shutil.rmtree(lock_dir, ignore_errors=True)
                    continue
            except FileNotFoundError:
                continue
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out waiting for vault lock at {lock_dir}")
            time.sleep(0.05)

    try:
        yield
    finally:
        shutil.rmtree(lock_dir, ignore_errors=True)


def atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    try:
        tmp_path.write_text(content, encoding="utf-8")
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


# ---------------------------------------------------------------------------
# YAML Frontmatter parser & serializer (clean stdlib subset)
# ---------------------------------------------------------------------------


def _parse_scalar(raw: str) -> Any:
    val = raw.strip()
    if not val:
        return ""
    if (val.startswith('"') and val.endswith('"') and len(val) >= 2) or (
        val.startswith("'") and val.endswith("'") and len(val) >= 2
    ):
        quote = val[0]
        inner = val[1:-1]
        if quote == '"':
            inner = inner.replace('\\"', '"').replace("\\\\", "\\")
        else:
            inner = inner.replace("''", "'")
        return inner
    lower = val.lower()
    if lower == "true":
        return True
    if lower == "false":
        return False
    if lower in {"null", "~"}:
        return ""
    return val


def parse_frontmatter(text: str) -> tuple[bool, dict[str, Any], str]:
    normalized = text.lstrip("\ufeff").replace("\r\n", "\n")
    if not normalized.startswith("---\n"):
        return False, {}, normalized

    end_idx = normalized.find("\n---\n", 4)
    body_start = end_idx + 5
    if end_idx == -1:
        if normalized.endswith("\n---"):
            end_idx = len(normalized) - 4
            body_start = len(normalized)
        else:
            return False, {}, normalized

    raw_yaml = normalized[4:end_idx]
    body = normalized[body_start:]
    data: dict[str, Any] = {}
    current_list_key: str | None = None

    for line in raw_yaml.split("\n"):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        list_match = re.match(r"^\s+-\s+(.*)$", line)
        if list_match and current_list_key is not None:
            if not isinstance(data.get(current_list_key), list):
                data[current_list_key] = []
            data[current_list_key].append(str(_parse_scalar(list_match.group(1))))
            continue

        kv_match = re.match(r"^([A-Za-z0-9_-]+):\s*(.*)$", line)
        if kv_match:
            key = kv_match.group(1)
            val = kv_match.group(2).strip()
            current_list_key = None
            if val == "[]":
                data[key] = []
            elif val == "":
                if key in LIST_KEYS:
                    data[key] = []
                else:
                    data[key] = ""
                current_list_key = key
            elif val.startswith("[") and val.endswith("]"):
                inner = val[1:-1].strip()
                if not inner:
                    data[key] = []
                else:
                    data[key] = [str(_parse_scalar(part)) for part in _split_inline_list(inner)]
            else:
                data[key] = _parse_scalar(val)

    return True, data, body


def _split_inline_list(inner: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    escape = False
    for ch in inner:
        if escape:
            buf.append(ch)
            escape = False
            continue
        if ch == "\\" and quote == '"':
            buf.append(ch)
            escape = True
            continue
        if ch in {'"', "'"}:
            if quote is None:
                quote = ch
            elif quote == ch:
                quote = None
            buf.append(ch)
            continue
        if ch == "," and quote is None:
            token = "".join(buf).strip()
            if token:
                parts.append(token)
            buf = []
            continue
        buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _format_scalar(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if val is None:
        return '""'
    s = str(val)
    if s == "":
        return '""'
    needs_quote = (
        s != s.strip()
        or s.lower() in {"true", "false", "null", "~", "yes", "no"}
        or bool(re.search(r'[:#\[\]\{\}",\'\n\r]|^[&*!|>%@`-]', s))
        or bool(re.match(r"^-?\d+(\.\d+)?$", s))
    )
    if needs_quote:
        escaped = s.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return s


def dump_frontmatter(data: dict[str, Any]) -> str:
    lines = ["---"]
    for key, val in data.items():
        if isinstance(val, list):
            if not val:
                lines.append(f"{key}: []")
            else:
                lines.append(f"{key}:")
                for item in val:
                    lines.append(f"  - {_format_scalar(item)}")
        else:
            lines.append(f"{key}: {_format_scalar(val)}")
    lines.append("---")
    return "\n".join(lines) + "\n"


def render_template(template_text: str, values: dict[str, str]) -> str:
    rendered = template_text
    for key, val in values.items():
        escaped = str(val).replace("\\", "\\\\").replace('"', '\\"')
        rendered = rendered.replace(f'"{{{{{key}}}}}"', f'"{escaped}"')
        rendered = rendered.replace(f"{{{{{key}}}}}", str(val))
    return rendered


# ---------------------------------------------------------------------------
# Wikilinks & Vault Walking
# ---------------------------------------------------------------------------


def extract_wikilinks(markdown: str) -> list[str]:
    links: list[str] = []
    normalized = markdown.replace("\r\n", "\n")
    in_fence = False
    fence_char = ""

    for line in normalized.split("\n"):
        fence_match = re.match(r"^\s*(```+|~~~+)", line)
        if fence_match:
            marker = fence_match.group(1)[0]
            if not in_fence:
                in_fence = True
                fence_char = marker
            elif marker == fence_char:
                in_fence = False
                fence_char = ""
            continue
        if in_fence:
            continue

        stripped = re.sub(r"`[^`]*`", "", line)
        for match in re.finditer(r"!?\[\[([^\]]+)\]\]", stripped):
            raw_inner = match.group(1).strip()
            target_with_anchor = raw_inner.split("|", 1)[0]
            target_path = target_with_anchor.split("#", 1)[0].strip()
            if target_path:
                links.append(target_path)
    return links


def walk_files(root_dir: Path, extensions: tuple[str, ...] | None = None) -> list[tuple[Path, str]]:
    results: list[tuple[Path, str]] = []
    if not root_dir.exists():
        return results

    for current, dirs, files in os.walk(root_dir):
        dirs[:] = sorted(d for d in dirs if d not in IGNORED_DIRS)
        cur_path = Path(current)
        for name in sorted(files):
            full = cur_path / name
            rel = to_posix(full.relative_to(root_dir))
            if extensions is None or rel.lower().endswith(extensions):
                results.append((full, rel))
    results.sort(key=lambda item: item[1])
    return results


class VaultIndex:
    def __init__(self, wiki_dir: Path):
        self.wiki_dir = wiki_dir
        self.all_files = walk_files(wiki_dir)
        self.by_rel: dict[str, str] = {}
        self.by_rel_no_ext: dict[str, str] = {}
        self.by_stem: dict[str, list[str]] = {}
        self.by_name: dict[str, list[str]] = {}

        for _, rel in self.all_files:
            low = rel.lower()
            self.by_rel[low] = rel
            no_ext = low[:-3] if low.endswith(".md") else low
            self.by_rel_no_ext[no_ext] = rel
            name = os.path.basename(low)
            self.by_name.setdefault(name, []).append(rel)
            stem = os.path.basename(no_ext)
            self.by_stem.setdefault(stem, []).append(rel)

    def resolve(self, target: str) -> list[str]:
        clean = to_posix(target).lstrip("/").lower()
        without_md = clean[:-3] if clean.endswith(".md") else clean
        if clean in self.by_rel:
            return [self.by_rel[clean]]
        if without_md in self.by_rel_no_ext:
            return [self.by_rel_no_ext[without_md]]
        if "/" not in clean:
            if clean in self.by_name:
                return list(self.by_name[clean])
            if without_md in self.by_stem:
                return list(self.by_stem[without_md])
        return []


# ---------------------------------------------------------------------------
# Git Helpers (worktree-aware)
# ---------------------------------------------------------------------------


def run_git(args: list[str], cwd: Path) -> dict[str, Any]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError as exc:
        return {"ok": False, "available": False, "stdout": "", "stderr": str(exc)}
    return {
        "ok": proc.returncode == 0,
        "available": True,
        "stdout": (proc.stdout or "").strip(),
        "stderr": (proc.stderr or "").strip(),
    }


def normalize_repo_key(repo_path: str | Path) -> str:
    if not repo_path:
        return ""
    resolved = str(expand_path(repo_path)).rstrip("/\\")
    return resolved.lower() if os.name == "nt" else resolved


def normalize_remote_key(remote_url: str) -> str:
    cleaned = (remote_url or "").strip().lower()
    if cleaned.endswith(".git"):
        cleaned = cleaned[:-4]
    cleaned = re.sub(r"^https?://", "", cleaned)
    cleaned = re.sub(r"^ssh://", "", cleaned)
    cleaned = re.sub(r"^git@([^:]+):", r"\1/", cleaned)
    return cleaned.rstrip("/")


def get_canonical_repo_root(target_cwd: Path) -> tuple[bool, bool, Path, Path]:
    """Return (git_available, is_git_repo, worktree_root, canonical_root)."""
    top = run_git(["rev-parse", "--show-toplevel"], target_cwd)
    if not top["available"]:
        return False, False, target_cwd, target_cwd
    if not top["ok"] or not top["stdout"]:
        return True, False, target_cwd, target_cwd

    worktree_root = Path(top["stdout"]).resolve()
    common = run_git(["rev-parse", "--git-common-dir"], target_cwd)
    canonical_root = worktree_root
    if common["ok"] and common["stdout"]:
        common_path = Path(common["stdout"])
        if not common_path.is_absolute():
            common_path = (target_cwd / common_path).resolve()
        else:
            common_path = common_path.resolve()
        canonical_root = common_path.parent if common_path.name == ".git" else common_path

    return True, True, worktree_root, canonical_root


def iter_project_hubs(wiki_dir: Path) -> list[tuple[Path, str, dict[str, Any]]]:
    projects_dir = wiki_dir / "projects"
    if not projects_dir.is_dir():
        return []
    hubs: list[tuple[Path, str, dict[str, Any]]] = []
    for entry in sorted(projects_dir.iterdir()):
        if not entry.is_dir():
            continue
        hub_path = entry / f"{entry.name}.md"
        if hub_path.is_file():
            _, data, _ = parse_frontmatter(hub_path.read_text(encoding="utf-8"))
            hubs.append((hub_path, entry.name, data))
    return hubs


def resolve_project_slug(wiki_dir: Path, canonical_root: Path, remote_url: str = "") -> str:
    norm_repo = normalize_repo_key(canonical_root)
    norm_remote = normalize_remote_key(remote_url)

    for _, folder_slug, data in iter_project_hubs(wiki_dir):
        if data.get("repo") and normalize_repo_key(str(data["repo"])) == norm_repo:
            return str(data.get("slug") or folder_slug)
        if norm_remote and data.get("remote") and normalize_remote_key(str(data["remote"])) == norm_remote:
            return str(data.get("slug") or folder_slug)

    base_slug = slugify(canonical_root.name)
    candidate_hub = wiki_dir / "projects" / base_slug / f"{base_slug}.md"
    if not candidate_hub.is_file():
        return base_slug

    _, data, _ = parse_frontmatter(candidate_hub.read_text(encoding="utf-8"))
    if not data.get("repo") or normalize_repo_key(str(data["repo"])) == norm_repo:
        return base_slug

    remote_match = re.search(r"[:/]([^/:]+)/[^/]+?(?:\.git)?$", remote_url or "")
    qualifier = slugify(remote_match.group(1)) if remote_match else slugify(canonical_root.parent.name)
    return f"{qualifier}-{base_slug}"


# ---------------------------------------------------------------------------
# Vault Operations
# ---------------------------------------------------------------------------


def _write_if_missing(dest: Path, content: str) -> bool:
    if dest.exists():
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(content, encoding="utf-8")
    return True


def _ensure_git_identity(repo_dir: Path) -> None:
    if not run_git(["config", "user.name"], repo_dir)["stdout"]:
        run_git(["config", "user.name", "Obsidian Wiki"], repo_dir)
    if not run_git(["config", "user.email"], repo_dir)["stdout"]:
        run_git(["config", "user.email", "wiki@local"], repo_dir)


def build_vault_agents_md() -> str:
    rules_file = PLUGIN_ROOT / "rules" / "AGENTS.md"
    if rules_file.is_file():
        return rules_file.read_text(encoding="utf-8")
    return (
        "# Obsidian LLM Wiki Contract\n\n"
        "- `raw/` is immutable ground truth.\n"
        "- Routine checkpoints create append-only notes in `projects/<slug>/sessions/` and never edit project hubs.\n"
        "- Run `wiki-compact` to rewrite project hubs and mark processed sessions `compacted: true`.\n"
        "- Edit `topics/` in place for corrections/refinements rather than appending dated logs.\n"
    )


def init_vault(vault_dir: str | None = None, init_git: bool = False, cwd: str | None = None) -> dict[str, Any]:
    wiki_dir = resolve_wiki_dir(vault_dir, cwd=cwd)
    created: list[str] = []

    for sub in [*RAW_DIRS, *TOP_CONTENT_DIRS, "views", "_templates", ".obsidian"]:
        target = wiki_dir / sub
        if not target.exists():
            target.mkdir(parents=True, exist_ok=True)
            created.append(to_posix(target.relative_to(wiki_dir)) + "/")

    if TEMPLATES_DIR.is_dir():
        for src in sorted(TEMPLATES_DIR.iterdir()):
            if src.is_file():
                dest = wiki_dir / "_templates" / src.name
                if _write_if_missing(dest, src.read_text(encoding="utf-8")):
                    created.append(f"_templates/{src.name}")

    today = today_utc()
    if VIEWS_DIR.is_dir():
        for src in sorted(VIEWS_DIR.iterdir()):
            if not src.is_file():
                continue
            if src.name == "Home.md":
                rendered = render_template(src.read_text(encoding="utf-8"), {"updated": today})
                if _write_if_missing(wiki_dir / "Home.md", rendered):
                    created.append("Home.md")
            else:
                dest = wiki_dir / "views" / src.name
                if _write_if_missing(dest, src.read_text(encoding="utf-8")):
                    created.append(f"views/{src.name}")

    if _write_if_missing(wiki_dir / "AGENTS.md", build_vault_agents_md()):
        created.append("AGENTS.md")

    obs_app = {
        "useMarkdownLinks": False,
        "newFileLocation": "folder",
        "newFileFolderPath": "topics",
        "attachmentFolderPath": "raw/assets",
    }
    if _write_if_missing(wiki_dir / ".obsidian" / "app.json", json.dumps(obs_app, indent=2) + "\n"):
        created.append(".obsidian/app.json")

    core_plugins = {
        "file-explorer": True,
        "global-search": True,
        "graph": True,
        "backlink": True,
        "outgoing-link": True,
        "tag-pane": True,
        "templates": True,
        "properties": True,
        "bases": True,
    }
    if _write_if_missing(
        wiki_dir / ".obsidian" / "core-plugins.json",
        json.dumps(core_plugins, indent=2) + "\n",
    ):
        created.append(".obsidian/core-plugins.json")

    gitignore = "\n".join(
        [
            ".obsidian/workspace.json",
            ".obsidian/workspace-mobile.json",
            ".obsidian/plugins/*/data.json",
            ".wiki.lock/",
            ".DS_Store",
            "Thumbs.db",
            "",
        ]
    )
    if _write_if_missing(wiki_dir / ".gitignore", gitignore):
        created.append(".gitignore")

    index_res = rebuild_index(vault_dir=str(wiki_dir))
    if not (wiki_dir / "index.md").exists():
        created.append("index.md")
    elif index_res.get("written"):
        if "index.md" not in created:
            created.append("index.md")

    git_status = "skipped"
    if init_git:
        if not (wiki_dir / ".git").exists():
            init_res = run_git(["init"], wiki_dir)
            if not init_res["available"]:
                git_status = "git-unavailable"
            elif init_res["ok"]:
                _ensure_git_identity(wiki_dir)
                run_git(["add", "-A"], wiki_dir)
                c_res = run_git(["commit", "-m", "chore(wiki): initialize obsidian wiki vault"], wiki_dir)
                git_status = "initialized-and-committed" if c_res["ok"] else f"initialized-no-commit ({c_res['stderr']})"
            else:
                git_status = f"init-failed ({init_res['stderr']})"
        else:
            git_status = "already-git-repo"

    return {"wikiDir": str(wiki_dir), "created": created, "gitStatus": git_status}


def get_vault_info(vault_dir: str | None = None, cwd: str | None = None) -> dict[str, Any]:
    eff = resolve_effective_config(explicit_vault=vault_dir, cwd=cwd)
    wiki_dir = eff["wikiDir"]
    cfg_path = eff["configPath"]
    vault_exists = wiki_dir.is_dir()

    counts = {
        "projects": 0,
        "activeWork": 0,
        "topics": 0,
        "syntheses": 0,
        "uncompactedSessions": 0,
    }
    if vault_exists:
        for note in list_notes(vault_dir=str(wiki_dir))["notes"]:
            t = note.get("type")
            if t == "project":
                counts["projects"] += 1
            elif t == "work" and note.get("status") not in {"done", "archived"}:
                counts["activeWork"] += 1
            elif t == "topic":
                counts["topics"] += 1
            elif t == "synthesis":
                counts["syntheses"] += 1
            elif t == "session" and note.get("compacted") is False:
                counts["uncompactedSessions"] += 1

    return {
        "wikiDir": str(wiki_dir),
        "wikiDirSource": eff["wikiDirSource"],
        "isOverridden": eff["isOverridden"],
        "cwd": str(eff["cwd"]),
        "configPath": str(cfg_path),
        "configExists": eff["configExists"],
        "projectConfigPath": str(eff["projectConfigPath"]) if eff["projectConfigPath"] else None,
        "matchedOverride": eff["matchedOverride"],
        "vaultExists": vault_exists,
        "compactThreshold": eff["compactThreshold"],
        "autoCommit": eff["autoCommit"],
        "hooks": eff["hooks"],
        "isGitRepo": (wiki_dir / ".git").exists(),
        "counts": counts,
    }


def sync_assets(
    vault_dir: str | None = None,
    scope: str = "all",
    dry_run: bool = False,
    cwd: str | None = None,
) -> dict[str, Any]:
    if scope not in {"all", "views", "templates"}:
        raise ValueError(f"Invalid --scope '{scope}'. Expected one of: all, views, templates")

    wiki_dir = resolve_wiki_dir(vault_dir, cwd=cwd)
    pairs: list[tuple[Path, str]] = []
    if scope in {"all", "views"} and VIEWS_DIR.is_dir():
        for src in sorted(VIEWS_DIR.glob("*.base")):
            if src.is_file():
                pairs.append((src, f"views/{src.name}"))
    if scope in {"all", "templates"} and TEMPLATES_DIR.is_dir():
        for src in sorted(TEMPLATES_DIR.glob("*.md")):
            if src.is_file():
                pairs.append((src, f"_templates/{src.name}"))

    updated: list[str] = []
    unchanged: list[str] = []
    to_write: list[tuple[Path, str, str]] = []

    for src, dest_rel in pairs:
        src_text = src.read_text(encoding="utf-8")
        dest = wiki_dir / dest_rel
        cur_text = dest.read_text(encoding="utf-8") if dest.is_file() else None
        if cur_text == src_text:
            unchanged.append(dest_rel)
        else:
            updated.append(dest_rel)
            to_write.append((dest, dest_rel, src_text))

    if not dry_run and to_write:
        with vault_lock(wiki_dir):
            for dest, _, src_text in to_write:
                atomic_write(dest, src_text)

    return {
        "wikiDir": str(wiki_dir),
        "scope": scope,
        "dryRun": dry_run,
        "updated": updated,
        "unchanged": unchanged,
    }


def list_notes(
    vault_dir: str | None = None,
    note_type: str | None = None,
    project: str | None = None,
    status: str | None = None,
    kind: str | None = None,
    branch: str | None = None,
    compacted: str | None = None,
    tag: str | None = None,
    domain: str | None = None,
    sort_by: str = "updated",
    limit: int | None = None,
    cwd: str | None = None,
) -> dict[str, Any]:
    wiki_dir = resolve_wiki_dir(vault_dir, cwd=cwd)
    notes: list[dict[str, Any]] = []

    compacted_filter: bool | None = None
    if compacted is not None:
        compacted_filter = compacted.lower() == "true"

    for full, rel in walk_files(wiki_dir, extensions=(".md",)):
        if rel.startswith("_templates/") or rel.startswith("raw/"):
            continue
        if rel in {"AGENTS.md", "index.md", "Home.md"} and note_type is None:
            continue
        raw = full.read_text(encoding="utf-8")
        has_fm, data, _ = parse_frontmatter(raw)
        if not has_fm:
            continue

        t = str(data.get("type", ""))
        if note_type and t != note_type:
            continue
        if project and str(data.get("project") or data.get("slug") or "") != project:
            continue
        if status and str(data.get("status", "")) != status:
            continue
        if kind and str(data.get("kind", "")) != kind:
            continue
        if branch and str(data.get("branch", "")) != branch:
            continue
        if domain and str(data.get("domain", "")).lower() != domain.lower():
            continue
        if compacted_filter is not None:
            c_val = data.get("compacted")
            if not isinstance(c_val, bool) or c_val != compacted_filter:
                continue
        if tag:
            tags = data.get("tags") if isinstance(data.get("tags"), list) else []
            if tag.lower() not in [str(x).lower() for x in tags]:
                continue

        stat = full.stat()
        tags_list = data.get("tags") if isinstance(data.get("tags"), list) else []
        notes.append(
            {
                "relPath": rel,
                "type": t,
                "project": data.get("project") or (data.get("slug") if t == "project" else ""),
                "title": data.get("title") or full.stem,
                "summary": data.get("summary", ""),
                "status": data.get("status", ""),
                "kind": data.get("kind", ""),
                "branch": data.get("branch", ""),
                "parent": data.get("parent", ""),
                "domain": data.get("domain", ""),
                "tags": [str(x) for x in tags_list],
                "compacted": data.get("compacted") if "compacted" in data else None,
                "timestamp": data.get("timestamp", ""),
                "updated": str(data.get("updated", "")),
                "mtime": stat.st_mtime,
            }
        )

    if sort_by == "name":
        notes.sort(key=lambda n: n["relPath"])
    elif sort_by == "mtime":
        notes.sort(key=lambda n: n["mtime"], reverse=True)
    else:
        notes.sort(key=lambda n: (n["timestamp"] or n["updated"], n["relPath"]), reverse=True)

    if limit is not None and limit > 0:
        notes = notes[:limit]

    for n in notes:
        n.pop("mtime", None)

    return {"wikiDir": str(wiki_dir), "count": len(notes), "notes": notes}


def _resolve_link_ref(v_idx: VaultIndex, raw_ref: str) -> list[str]:
    if not raw_ref:
        return []
    links = extract_wikilinks(raw_ref)
    target = links[0] if links else raw_ref.strip()
    return v_idx.resolve(target) if target else []


def _build_vault_graph(
    wiki_dir: Path,
) -> tuple[VaultIndex, dict[str, dict[str, Any]], dict[str, set[str]], dict[str, set[str]]]:
    """Single-pass compiled note metadata + outbound/inbound wikilink graph."""
    v_idx = VaultIndex(wiki_dir)
    nodes: dict[str, dict[str, Any]] = {}
    outbound: dict[str, set[str]] = {}
    inbound: dict[str, set[str]] = {}

    for full, rel in v_idx.all_files:
        if not rel.endswith(".md") or rel.startswith("_templates/") or rel.startswith("raw/"):
            continue
        if rel in {"AGENTS.md", "index.md", "Home.md"}:
            continue
        raw = full.read_text(encoding="utf-8", errors="replace")
        has_fm, data, _ = parse_frontmatter(raw)
        if not has_fm:
            continue
        t = str(data.get("type", ""))
        tags_list = data.get("tags") if isinstance(data.get("tags"), list) else []
        nodes[rel] = {
            "relPath": rel,
            "type": t,
            "project": data.get("project") or (data.get("slug") if t == "project" else ""),
            "title": data.get("title") or full.stem,
            "summary": data.get("summary", ""),
            "status": data.get("status", ""),
            "kind": data.get("kind", ""),
            "branch": data.get("branch", ""),
            "parent": data.get("parent", ""),
            "domain": data.get("domain", ""),
            "tags": [str(x) for x in tags_list],
            "compacted": data.get("compacted") if "compacted" in data else None,
            "timestamp": data.get("timestamp", ""),
            "updated": str(data.get("updated", "")),
        }
        out_set = outbound.setdefault(rel, set())
        for link in extract_wikilinks(raw):
            for resolved in v_idx.resolve(link):
                if resolved != rel and resolved.endswith(".md"):
                    out_set.add(resolved)
                    inbound.setdefault(resolved, set()).add(rel)

    return v_idx, nodes, outbound, inbound


def get_context(
    cwd: str | None = None,
    vault_dir: str | None = None,
    project_override: str | None = None,
    compact_threshold: int | None = None,
    query: str = "",
) -> dict[str, Any]:
    target_cwd = expand_path(cwd) if cwd else Path.cwd().resolve()
    eff = resolve_effective_config(explicit_vault=vault_dir, cwd=target_cwd)
    wiki_dir = eff["wikiDir"]
    threshold = max(1, int(compact_threshold)) if compact_threshold is not None else int(eff["compactThreshold"])

    git_available, is_git_repo, worktree_root, canonical_root = get_canonical_repo_root(target_cwd)
    branch = ""
    remote = ""
    status_short: list[str] = []
    recent_commits: list[str] = []

    if is_git_repo:
        br = run_git(["branch", "--show-current"], worktree_root)
        branch = br["stdout"] if br["ok"] else ""
        rem = run_git(["remote", "get-url", "origin"], worktree_root)
        remote = rem["stdout"] if rem["ok"] else ""
        st = run_git(["status", "--short", "--branch"], worktree_root)
        status_short = st["stdout"].splitlines() if st["ok"] and st["stdout"] else []
        lg = run_git(["log", "-5", "--oneline"], worktree_root)
        recent_commits = lg["stdout"].splitlines() if lg["ok"] and lg["stdout"] else []

    project_slug = slugify(project_override) if project_override else resolve_project_slug(wiki_dir, canonical_root, remote)
    hub_rel = f"projects/{project_slug}/{project_slug}.md"
    hub_path = wiki_dir / hub_rel
    hub_exists = hub_path.is_file()

    v_idx, nodes, outbound, inbound = _build_vault_graph(wiki_dir)
    project_summary = str(nodes[hub_rel].get("summary", "")) if hub_rel in nodes else ""

    work_all = [n for n in nodes.values() if n["type"] == "work" and n["project"] == project_slug]
    work_all.sort(key=lambda n: (n["timestamp"] or n["updated"], n["relPath"]), reverse=True)
    active_work = [w for w in work_all if w["status"] not in {"done", "archived"}]
    branch_work = [w for w in active_work if branch and w.get("branch") == branch]

    branch_work_paths = {w["relPath"] for w in branch_work}
    branch_child_work: list[dict[str, Any]] = []
    if branch_work_paths:
        for w in active_work:
            if w["relPath"] in branch_work_paths:
                continue
            parent_ref = str(w.get("parent", ""))
            if not parent_ref:
                continue
            resolved_parents = _resolve_link_ref(v_idx, parent_ref)
            if any(rp in branch_work_paths for rp in resolved_parents):
                branch_child_work.append(w)

    accepted_decisions = [
        n
        for n in nodes.values()
        if n["type"] == "decision" and n["project"] == project_slug and n["status"] == "accepted"
    ]
    accepted_decisions.sort(key=lambda n: (n["timestamp"] or n["updated"], n["relPath"]), reverse=True)

    uncompacted_sessions = [
        n
        for n in nodes.values()
        if n["type"] == "session" and n["project"] == project_slug and n.get("compacted") is False
    ]
    uncompacted_sessions.sort(key=lambda n: n["relPath"])

    # Graph-connected topics and syntheses (outbound from project artifacts + inbound backlinks)
    related_via: dict[str, tuple[int, str]] = {}

    def _record_related(target_rel: str, priority: int, via: str) -> None:
        node = nodes.get(target_rel)
        if not node or node["type"] not in {"topic", "synthesis"}:
            return
        prev = related_via.get(target_rel)
        if prev is None or priority < prev[0]:
            related_via[target_rel] = (priority, via)

    if hub_exists:
        for target_rel in outbound.get(hub_rel, ()):
            _record_related(target_rel, 0, "project-hub")
        for w in [*branch_work, *branch_child_work]:
            for target_rel in outbound.get(w["relPath"], ()):
                _record_related(target_rel, 1, "branch-work")
        for w in active_work:
            for target_rel in outbound.get(w["relPath"], ()):
                _record_related(target_rel, 2, "active-work")
        for d in accepted_decisions:
            for target_rel in outbound.get(d["relPath"], ()):
                _record_related(target_rel, 3, "decision")
        for s in uncompacted_sessions:
            for target_rel in outbound.get(s["relPath"], ()):
                _record_related(target_rel, 4, "session")

        project_anchor_paths = {hub_rel} | {w["relPath"] for w in active_work} | {d["relPath"] for d in accepted_decisions}
        for anchor in project_anchor_paths:
            for src_rel in inbound.get(anchor, ()):
                _record_related(src_rel, 5, "backlink")

    def _pack_related(note_type: str) -> list[dict[str, Any]]:
        items: list[tuple[int, str, dict[str, Any]]] = []
        for rel, (prio, via) in related_via.items():
            node = nodes[rel]
            if node["type"] != note_type:
                continue
            items.append(
                (
                    prio,
                    rel,
                    {
                        "relPath": rel,
                        "title": node["title"],
                        "summary": node["summary"],
                        "domain": node["domain"],
                        "tags": node["tags"],
                        "updated": node["updated"],
                        "via": via,
                    },
                )
            )
        items.sort(key=lambda item: item[2]["updated"] or "", reverse=True)
        items.sort(key=lambda item: (item[0], item[1]))
        return [entry for _, _, entry in items]

    related_topics = _pack_related("topic")
    related_syntheses = _pack_related("synthesis")

    available_projects: list[dict[str, Any]] = []
    available_domains: dict[str, int] = {}
    if not is_git_repo or not hub_exists:
        proj_nodes = [n for n in nodes.values() if n["type"] == "project" and n["status"] != "archived"]
        proj_nodes.sort(key=lambda n: n["project"] or n["relPath"])
        for p in proj_nodes:
            available_projects.append(
                {
                    "slug": p["project"],
                    "relPath": p["relPath"],
                    "title": p["title"],
                    "summary": p["summary"],
                    "status": p["status"],
                }
            )
        dom_counts: Counter[str] = Counter()
        for n in nodes.values():
            if n["type"] == "topic":
                dom = n["domain"] or "general"
                dom_counts[dom] += 1
        available_domains = dict(sorted(dom_counts.items()))

    uncompacted_count = len(uncompacted_sessions)
    compaction_recommended = uncompacted_count >= threshold

    result: dict[str, Any] = {
        "cwd": str(target_cwd),
        "wikiDir": str(wiki_dir),
        "wikiDirSource": eff["wikiDirSource"],
        "isOverridden": eff["isOverridden"],
        "projectConfigPath": str(eff["projectConfigPath"]) if eff["projectConfigPath"] else None,
        "matchedOverride": eff["matchedOverride"],
        "gitAvailable": git_available,
        "isGitRepo": is_git_repo,
        "isWorktree": is_git_repo and worktree_root != canonical_root,
        "worktreeRoot": str(worktree_root),
        "repoRoot": str(canonical_root),
        "branch": branch,
        "remote": remote,
        "isDirty": any(not line.startswith("##") for line in status_short),
        "statusShort": status_short,
        "recentCommits": recent_commits,
        "projectSlug": project_slug,
        "projectSummary": project_summary,
        "projectHubPath": str(hub_path),
        "projectHubRelPath": hub_rel,
        "projectHubExists": hub_exists,
        "branchWork": branch_work,
        "branchChildWork": branch_child_work,
        "activeWork": active_work,
        "acceptedDecisions": accepted_decisions,
        "uncompactedSessions": uncompacted_sessions,
        "relatedTopics": related_topics,
        "relatedSyntheses": related_syntheses,
        "availableProjects": available_projects,
        "availableDomains": available_domains,
        "uncompactedCount": uncompacted_count,
        "compactThreshold": threshold,
        "compactionRecommended": compaction_recommended,
        "compactionMessage": (
            f"{uncompacted_count} uncompacted sessions (threshold {threshold}) — consider running wiki-compact."
            if compaction_recommended
            else ""
        ),
    }

    if query.strip():
        surf = surface_context(
            query=query,
            cwd=str(target_cwd),
            vault_dir=str(wiki_dir),
            project_override=project_override,
            limit=6,
            hops=1,
            _precomputed_ctx=result,
        )
        result["queryMatches"] = surf["matches"]
        result["queryNeighbors"] = surf["neighbors"]

    return result


def create_note(
    note_type: str,
    *,
    vault_dir: str | None = None,
    title: str = "",
    slug: str = "",
    project: str = "",
    summary: str = "",
    kind: str = "stream",
    status: str = "",
    branch: str = "",
    parent: str = "",
    supersedes: str = "",
    work: str = "",
    harness: str = "",
    domain: str = "",
    question: str = "",
    repo: str = "",
    remote: str = "",
    primary_branch: str = "main",
    sources: list[str] | None = None,
    tags: list[str] | None = None,
    overwrite: bool = False,
    cwd: str | None = None,
) -> dict[str, Any]:
    wiki_dir = resolve_wiki_dir(vault_dir, cwd=cwd)
    today = today_utc()
    ts = timestamp_utc()

    if note_type == "project":
        proj_slug = slugify(slug or title or Path(repo).name)
        proj_dir = wiki_dir / "projects" / proj_slug
        for sub in ("work", "decisions", "sessions"):
            (proj_dir / sub).mkdir(parents=True, exist_ok=True)
        dest = proj_dir / f"{proj_slug}.md"
        tpl = (TEMPLATES_DIR / "project.md").read_text(encoding="utf-8")
        content = render_template(
            tpl,
            {
                "slug": proj_slug,
                "title": title or proj_slug,
                "summary": summary or f"Project hub for {title or proj_slug}.",
                "repo": repo,
                "remote": remote,
                "primary_branch": primary_branch or "main",
                "updated": today,
            },
        )
    elif note_type == "work":
        if not project:
            raise ValueError("--project is required for work notes")
        proj_slug = slugify(project)
        if kind not in VALID_WORK_KINDS:
            raise ValueError(f"Invalid --kind '{kind}'. Expected one of: {', '.join(sorted(VALID_WORK_KINDS))}")
        item_status = status or ("proposed" if kind == "proposal" else "active")
        if item_status not in VALID_WORK_STATUSES:
            raise ValueError(
                f"Invalid --status '{item_status}'. Expected one of: {', '.join(sorted(VALID_WORK_STATUSES))}"
            )
        item_slug = slugify(slug or title)
        dest = wiki_dir / "projects" / proj_slug / "work" / f"{item_slug}.md"
        tpl = (TEMPLATES_DIR / "work.md").read_text(encoding="utf-8")
        content = render_template(
            tpl,
            {
                "project": proj_slug,
                "title": title or item_slug,
                "summary": summary or f"{kind.capitalize()}: {title or item_slug}",
                "kind": kind,
                "status": item_status,
                "branch": branch,
                "parent": parent,
                "updated": today,
            },
        )
    elif note_type == "decision":
        if not project:
            raise ValueError("--project is required for decision notes")
        proj_slug = slugify(project)
        dec_status = status or "accepted"
        if dec_status not in VALID_DECISION_STATUSES:
            raise ValueError(
                f"Invalid --status '{dec_status}'. Expected one of: {', '.join(sorted(VALID_DECISION_STATUSES))}"
            )
        dec_slug = slugify(slug or title)
        dest = wiki_dir / "projects" / proj_slug / "decisions" / f"{today}-{dec_slug}.md"
        tpl = (TEMPLATES_DIR / "decision.md").read_text(encoding="utf-8")
        content = render_template(
            tpl,
            {
                "project": proj_slug,
                "title": title or dec_slug,
                "summary": summary or (title or dec_slug),
                "status": dec_status,
                "supersedes": supersedes,
                "work": work,
                "updated": today,
            },
        )
    elif note_type == "session":
        if not project:
            raise ValueError("--project is required for session notes")
        proj_slug = slugify(project)
        topic_slug = slugify(slug or title or "checkpoint")
        rand_id = secrets.token_hex(2)
        fname = f"{filename_timestamp_utc()}-{rand_id}--{topic_slug}.md"
        dest = wiki_dir / "projects" / proj_slug / "sessions" / fname
        tpl = (TEMPLATES_DIR / "session.md").read_text(encoding="utf-8")
        content = render_template(
            tpl,
            {
                "project": proj_slug,
                "title": title or topic_slug,
                "summary": summary or f"Session checkpoint for {title or topic_slug}.",
                "timestamp": ts,
                "branch": branch,
                "work": work,
                "harness": harness,
                "updated": today,
            },
        )
    elif note_type == "topic":
        topic_slug = slugify(slug or title)
        dest = wiki_dir / "topics" / f"{topic_slug}.md"
        tpl = (TEMPLATES_DIR / "topic.md").read_text(encoding="utf-8")
        content = render_template(
            tpl,
            {
                "title": title or topic_slug,
                "summary": summary or (title or topic_slug),
                "domain": domain,
                "updated": today,
            },
        )
        if sources:
            has_fm, data, body = parse_frontmatter(content)
            if has_fm:
                data["sources"] = list(sources)
                content = dump_frontmatter(data) + body
    elif note_type == "synthesis":
        syn_slug = slugify(slug or title or question)
        dest = wiki_dir / "syntheses" / f"{syn_slug}.md"
        tpl = (TEMPLATES_DIR / "synthesis.md").read_text(encoding="utf-8")
        content = render_template(
            tpl,
            {
                "title": title or syn_slug,
                "summary": summary or (question or title or syn_slug),
                "question": question or title or syn_slug,
                "updated": today,
            },
        )
        if sources:
            has_fm, data, body = parse_frontmatter(content)
            if has_fm:
                data["sources"] = list(sources)
                content = dump_frontmatter(data) + body
    else:
        raise ValueError(f"Unsupported note type: {note_type}")

    if tags:
        parsed_tags: list[str] = []
        for raw_item in tags:
            for piece in str(raw_item).split(","):
                cleaned = piece.strip()
                if cleaned:
                    parsed_tags.append(cleaned)
        if parsed_tags:
            has_fm, data, body = parse_frontmatter(content)
            if has_fm:
                existing = data.get("tags")
                if not isinstance(existing, list):
                    existing = [existing] if existing else []
                merged = [str(x) for x in existing]
                seen = {x.lower() for x in merged}
                for tag_val in parsed_tags:
                    if tag_val.lower() not in seen:
                        merged.append(tag_val)
                        seen.add(tag_val.lower())
                data["tags"] = merged
                content = dump_frontmatter(data) + body

    if dest.exists() and not overwrite:
        raise FileExistsError(f"Note already exists: {dest}")

    atomic_write(dest, content)
    return {
        "wikiDir": str(wiki_dir),
        "type": note_type,
        "path": str(dest),
        "relPath": to_posix(dest.relative_to(wiki_dir)),
    }


def set_fields(
    files: list[str],
    assignments: list[str],
    vault_dir: str | None = None,
    touch_updated: bool = True,
    cwd: str | None = None,
) -> dict[str, Any]:
    wiki_dir = resolve_wiki_dir(vault_dir, cwd=cwd)
    updated_files: list[str] = []

    parsed_ops: list[tuple[str, str, Any]] = []
    for expr in assignments:
        if "+=" in expr:
            key, raw_val = expr.split("+=", 1)
            parsed_ops.append(("append", key.strip(), _parse_scalar(raw_val)))
        elif "=" in expr:
            key, raw_val = expr.split("=", 1)
            k = key.strip()
            v = _parse_scalar(raw_val)
            if k in BOOL_KEYS and isinstance(v, str):
                v = v.lower() == "true"
            parsed_ops.append(("set", k, v))
        else:
            raise ValueError(f"Invalid assignment '{expr}'. Expected key=value or key+=value")

    for f in files:
        p = Path(f)
        full = p.resolve() if p.is_absolute() else (wiki_dir / f).resolve()
        if not full.is_file():
            raise FileNotFoundError(f"File not found: {full}")
        raw = full.read_text(encoding="utf-8")
        has_fm, data, body = parse_frontmatter(raw)
        if not has_fm:
            raise ValueError(f"Missing YAML frontmatter in {full}")

        touched_explicitly = False
        for op, key, val in parsed_ops:
            if key == "updated":
                touched_explicitly = True
            if op == "append":
                cur = data.get(key)
                if not isinstance(cur, list):
                    cur = [cur] if cur else []
                if str(val) not in [str(x) for x in cur]:
                    cur.append(str(val))
                data[key] = cur
            else:
                data[key] = val

        if touch_updated and not touched_explicitly:
            data["updated"] = today_utc()

        atomic_write(full, dump_frontmatter(data) + body)
        try:
            updated_files.append(to_posix(full.relative_to(wiki_dir)))
        except ValueError:
            updated_files.append(str(full))

    return {"wikiDir": str(wiki_dir), "updated": updated_files}


def rebuild_index(vault_dir: str | None = None, cwd: str | None = None) -> dict[str, Any]:
    wiki_dir = resolve_wiki_dir(vault_dir, cwd=cwd)
    projects = list_notes(vault_dir=str(wiki_dir), note_type="project", sort_by="name")["notes"]
    active_work = [
        w
        for w in list_notes(vault_dir=str(wiki_dir), note_type="work", sort_by="updated")["notes"]
        if w["status"] not in {"done", "archived"}
    ]
    topics = list_notes(vault_dir=str(wiki_dir), note_type="topic", sort_by="name")["notes"]
    syntheses = list_notes(vault_dir=str(wiki_dir), note_type="synthesis", sort_by="name")["notes"]

    today = today_utc()
    lines = [
        "---",
        "type: index",
        'title: "Wiki Index"',
        'summary: "Deterministically generated catalog of compiled wiki notes."',
        f'updated: "{today}"',
        "---",
        "",
        "# Wiki Index",
        "",
        "Generated automatically from YAML frontmatter via `wiki.py index`. Do not hand-edit.",
        "For interactive dashboards in Obsidian, open [[Home]].",
        "",
        "## Projects",
    ]
    if projects:
        for p in projects:
            target = p["relPath"][:-3]
            status_tag = f" ({p['status']})" if p["status"] else ""
            summary = f" — {p['summary']}" if p["summary"] else ""
            lines.append(f"- [[{target}|{p['title']}]]{status_tag}{summary}")
    else:
        lines.append("- _None yet._")

    lines.extend(["", "## Active Work"])
    if active_work:
        for w in active_work:
            target = w["relPath"][:-3]
            meta = ", ".join(x for x in (w["project"], w["kind"], w["status"]) if x)
            summary = f" — {w['summary']}" if w["summary"] else ""
            lines.append(f"- [[{target}|{w['title']}]] [{meta}]{summary}")
    else:
        lines.append("- _None active._")

    lines.extend(["", "## Topics"])
    if topics:
        for t in topics:
            target = t["relPath"][:-3]
            dom = f" [{t['domain']}]" if t["domain"] else ""
            summary = f" — {t['summary']}" if t["summary"] else ""
            lines.append(f"- [[{target}|{t['title']}]]{dom}{summary}")
    else:
        lines.append("- _None yet._")

    lines.extend(["", "## Syntheses"])
    if syntheses:
        for s in syntheses:
            target = s["relPath"][:-3]
            summary = f" — {s['summary']}" if s["summary"] else ""
            lines.append(f"- [[{target}|{s['title']}]]{summary}")
    else:
        lines.append("- _None yet._")

    lines.append("")
    content = "\n".join(lines)

    with vault_lock(wiki_dir):
        atomic_write(wiki_dir / "index.md", content)

    return {
        "wikiDir": str(wiki_dir),
        "indexPath": str(wiki_dir / "index.md"),
        "written": True,
        "counts": {
            "projects": len(projects),
            "activeWork": len(active_work),
            "topics": len(topics),
            "syntheses": len(syntheses),
        },
    }


# ---------------------------------------------------------------------------
# Tokenization, Ranked BM25F Search, and Graph-Aware Context Surfacing
# ---------------------------------------------------------------------------


def _normalize_token(tok: str) -> str:
    t = tok.lower()
    if len(t) > 4 and t.endswith("ies"):
        return t[:-3] + "y"
    if len(t) > 4 and t.endswith(("sses", "xes", "zes", "ches", "shes")):
        return t[:-2]
    if len(t) > 3 and t.endswith("s") and not t.endswith(("ss", "us", "is", "os", "as")):
        return t[:-1]
    return t


def tokenize_text(text: str) -> list[str]:
    """Extract normalized tokens while preserving compound identifiers and sub-parts."""
    if not text:
        return []
    tokens: list[str] = []
    for match in re.finditer(r"[a-zA-Z0-9]+(?:[._-][a-zA-Z0-9]+)*", text.lower()):
        compound = match.group(0)
        if len(compound) >= 2:
            tokens.append(_normalize_token(compound))
        parts = re.split(r"[._-]+", compound)
        if len(parts) > 1:
            for part in parts:
                if len(part) >= 2:
                    tokens.append(_normalize_token(part))
    return tokens


def extract_query_terms(query: str, *, prompt_mode: bool = False) -> list[str]:
    raw_tokens = tokenize_text(query)
    seen: set[str] = set()
    deduped: list[str] = []
    for tok in raw_tokens:
        if tok not in seen:
            seen.add(tok)
            deduped.append(tok)

    stop = STOPWORDS | PROMPT_EXTRA_STOPWORDS if prompt_mode else STOPWORDS
    filtered = [t for t in deduped if t not in stop and not t.isdigit()]
    if filtered:
        return filtered
    return [] if prompt_mode else deduped


def _type_weight(doc: dict[str, Any]) -> float:
    t = doc["type"]
    status = doc["status"]
    if t in {"topic", "synthesis"}:
        return 1.20
    if t == "decision":
        if status == "accepted":
            return 1.15
        if status == "superseded":
            return 0.65
        return 0.90
    if t == "project":
        return 1.10 if status in {"", "active"} else 0.75
    if t == "work":
        if status in {"active", "blocked"}:
            return 1.15
        if status in {"done", "archived"}:
            return 0.70
        return 1.00
    if t == "session":
        return 0.95 if doc.get("compacted") is False else 0.55
    if t == "raw":
        return 0.75
    return 0.90


def _load_searchable_docs(
    wiki_dir: Path,
    *,
    scope: str = "all",
    include_meta_for_type: str | None = None,
    build_graph: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], dict[str, set[str]], dict[str, set[str]]]:
    v_idx = VaultIndex(wiki_dir) if build_graph else None
    file_iter = (
        [(full, rel) for full, rel in v_idx.all_files if rel.lower().endswith((".md", ".txt"))]
        if v_idx is not None
        else walk_files(wiki_dir, extensions=(".md", ".txt"))
    )
    docs: list[dict[str, Any]] = []
    nodes: dict[str, dict[str, Any]] = {}
    outbound: dict[str, set[str]] = {}
    inbound: dict[str, set[str]] = {}

    for full, rel in file_iter:
        if rel.startswith("_templates/"):
            continue
        if rel in {"index.md", "Home.md", "AGENTS.md"} and include_meta_for_type is None:
            continue
        if scope == "wiki" and rel.startswith("raw/"):
            continue
        if scope == "raw" and not rel.startswith("raw/"):
            continue

        raw = full.read_text(encoding="utf-8", errors="replace")
        has_fm, data, body = parse_frontmatter(raw)
        t = str(data.get("type") or ("raw" if rel.startswith("raw/") else "note"))
        title = str(data.get("title") or full.stem)
        summary = str(data.get("summary", ""))
        question = str(data.get("question", ""))
        domain = str(data.get("domain", ""))
        project = str(data.get("project") or (data.get("slug") if t == "project" else ""))
        branch = str(data.get("branch", ""))
        status = str(data.get("status", ""))
        kind = str(data.get("kind", ""))
        tags_raw = data.get("tags")
        tags = [str(x) for x in tags_raw] if isinstance(tags_raw, list) else []
        aliases_raw = data.get("aliases")
        if isinstance(aliases_raw, list):
            aliases = [str(x) for x in aliases_raw]
        elif isinstance(aliases_raw, str) and aliases_raw:
            aliases = [aliases_raw]
        else:
            aliases = []

        heading_lines = [m.group(1) for m in re.finditer(r"(?m)^#{1,4}\s+(.+)$", body)]

        title_counts = Counter(tokenize_text(f"{title} {full.stem}"))
        meta_counts = Counter(tokenize_text(" ".join([*aliases, *tags, domain, project, branch])))
        summary_counts = Counter(tokenize_text(f"{summary} {question}"))
        heading_counts = Counter(tokenize_text(" ".join(heading_lines)))
        body_counts = Counter(tokenize_text(body))

        weighted_tf: dict[str, float] = {}
        for counts, weight in (
            (title_counts, 6.0),
            (meta_counts, 3.0),
            (summary_counts, 2.5),
            (heading_counts, 1.5),
            (body_counts, 1.0),
        ):
            for tok, cnt in counts.items():
                weighted_tf[tok] = weighted_tf.get(tok, 0.0) + cnt * weight

        weighted_len = max(1.0, sum(weighted_tf.values()))
        title_terms = set(title_counts)
        high_signal_terms = title_terms | set(meta_counts) | set(summary_counts)

        doc_entry = {
            "relPath": rel,
            "full": full,
            "raw": raw,
            "type": t,
            "project": project,
            "title": title,
            "summary": summary,
            "status": status,
            "kind": kind,
            "branch": branch,
            "domain": domain,
            "tags": tags,
            "aliases": aliases,
            "compacted": data.get("compacted") if "compacted" in data else None,
            "updated": str(data.get("updated", "")),
            "weighted_tf": weighted_tf,
            "weighted_len": weighted_len,
            "title_terms": title_terms,
            "high_signal_terms": high_signal_terms,
        }
        docs.append(doc_entry)

        if v_idx is not None and rel.endswith(".md") and not rel.startswith("raw/") and has_fm:
            nodes[rel] = doc_entry
            out_set = outbound.setdefault(rel, set())
            for link in extract_wikilinks(raw):
                for resolved in v_idx.resolve(link):
                    if resolved != rel and resolved.endswith(".md"):
                        out_set.add(resolved)
                        inbound.setdefault(resolved, set()).add(rel)

    return docs, nodes, outbound, inbound


def _extract_hit_lines(
    raw: str,
    rel: str,
    query_terms: list[str],
    literal_phrase: str,
    max_hits: int = 5,
) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    rel_lower = rel.lower()
    rel_tokens = set(tokenize_text(rel))
    if (literal_phrase and literal_phrase in rel_lower) or any(
        q in rel_tokens or (len(q) >= 4 and any(t.startswith(q) for t in rel_tokens)) for q in query_terms
    ):
        hits.append({"line": 0, "text": f"[filename] {rel}"})

    scored_lines: list[tuple[int, int, str]] = []
    for idx, line in enumerate(raw.replace("\r\n", "\n").split("\n"), start=1):
        stripped = line.strip()
        if not stripped or stripped == "---":
            continue
        low = stripped.lower()
        line_score = 0
        if literal_phrase and len(literal_phrase) >= 2 and literal_phrase in low:
            line_score += 10
        if query_terms:
            line_tokens = set(tokenize_text(stripped))
            matched_on_line = sum(
                1
                for q in query_terms
                if q in line_tokens or (len(q) >= 4 and any(t.startswith(q) for t in line_tokens))
            )
            line_score += matched_on_line * 2
        if line_score > 0:
            scored_lines.append((line_score, idx, stripped[:180]))

    scored_lines.sort(key=lambda item: (-item[0], item[1]))
    remaining = max(0, max_hits - len(hits))
    for _, idx, text in scored_lines[:remaining]:
        hits.append({"line": idx, "text": text})
    return hits


def _score_documents(
    docs: list[dict[str, Any]],
    query: str,
    *,
    note_type: str | None = None,
    project: str | None = None,
    domain: str | None = None,
    tag: str | None = None,
    include_compacted: bool = True,
    exclude: set[str] | None = None,
    boost_project: str | None = None,
    boost_paths: set[str] | None = None,
    prompt_mode: bool = False,
    min_score: float = 0.0,
) -> tuple[list[str], list[dict[str, Any]]]:
    query_terms = extract_query_terms(query, prompt_mode=prompt_mode)
    literal_phrase = query.strip().lower()
    if not query_terms and (prompt_mode or not literal_phrase):
        return query_terms, []

    total_docs = len(docs)
    if total_docs == 0:
        return query_terms, []

    df: Counter[str] = Counter()
    for d in docs:
        for tok in d["weighted_tf"]:
            df[tok] += 1

    avg_dl = sum(d["weighted_len"] for d in docs) / total_docs
    k1 = 1.5
    b = 0.75
    exclude_set = exclude or set()
    boost_path_set = boost_paths or set()
    scored: list[dict[str, Any]] = []

    for d in docs:
        rel = d["relPath"]
        if rel in exclude_set:
            continue
        if note_type and d["type"] != note_type:
            continue
        if project and d["project"] != project:
            continue
        if domain and d["domain"].lower() != domain.lower():
            continue
        if tag and tag.lower() not in [x.lower() for x in d["tags"]]:
            continue
        if not include_compacted and d["type"] == "session" and d.get("compacted") is True:
            continue
        if prompt_mode:
            if d["type"] == "session" and d.get("compacted") is True:
                continue
            if d["type"] == "work" and d["status"] in {"done", "archived"}:
                continue
            if d["type"] == "decision" and d["status"] == "superseded":
                continue
            if d["type"] == "raw":
                continue

        wtf = d["weighted_tf"]
        doc_len = d["weighted_len"]
        title_terms = d["title_terms"]
        hs_terms = d["high_signal_terms"]

        bm25 = 0.0
        matched_terms: list[str] = []
        title_matched: list[str] = []
        high_signal_matched: list[str] = []
        best_idf = 0.0

        for q in query_terms:
            tf = wtf.get(q, 0.0)
            matched_key = q
            if tf <= 0.0 and len(q) >= 4:
                best_pref_tf = 0.0
                best_pref_key = ""
                for tok, tok_tf in wtf.items():
                    if tok.startswith(q) and tok_tf > best_pref_tf:
                        best_pref_tf = tok_tf
                        best_pref_key = tok
                if best_pref_tf > 0.0:
                    tf = best_pref_tf * 0.65
                    matched_key = best_pref_key

            if tf <= 0.0:
                continue

            matched_terms.append(q)
            if q in title_terms or matched_key in title_terms:
                title_matched.append(q)
            if q in hs_terms or matched_key in hs_terms:
                high_signal_matched.append(q)

            doc_freq = df.get(matched_key, 1)
            idf = math.log(1.0 + (total_docs - doc_freq + 0.5) / (doc_freq + 0.5))
            if idf > best_idf:
                best_idf = idf
            denom = tf + k1 * (1.0 - b + b * (doc_len / avg_dl))
            bm25 += idf * (tf * (k1 + 1.0)) / denom

        literal_hit = False
        if not prompt_mode and len(literal_phrase) >= 2:
            if (
                literal_phrase in rel.lower()
                or literal_phrase in d["title"].lower()
                or literal_phrase in d["summary"].lower()
                or literal_phrase in d["raw"].lower()
            ):
                literal_hit = True

        if bm25 <= 0.0 and not literal_hit:
            continue

        score = bm25 if bm25 > 0.0 else 2.0
        if literal_hit and len(query_terms) >= 2:
            score = score * 1.30 + 1.0
        if len(title_matched) >= 2:
            score += 1.75 * len(title_matched)
        elif len(title_matched) == 1 and len(query_terms) <= 2:
            score += 1.0

        if query_terms:
            if prompt_mode:
                denom_terms = min(len(query_terms), 4)
                coverage = min(1.0, len(matched_terms) / max(1, denom_terms))
            else:
                coverage = len(matched_terms) / len(query_terms)
            score *= 0.45 + 0.55 * coverage

        score *= _type_weight(d)

        if (boost_project and d["project"] == boost_project) or rel in boost_path_set:
            score *= 1.20

        if prompt_mode:
            has_high_signal = len(high_signal_matched) >= 1 and (len(matched_terms) >= 2 or best_idf >= 1.5)
            if not has_high_signal:
                continue

        if score < min_score:
            continue

        scored.append(
            {
                "doc": d,
                "score": round(score, 3),
                "matchedTerms": matched_terms,
                "highSignalTerms": high_signal_matched,
            }
        )

    scored.sort(key=lambda item: (-item["score"], item["doc"]["updated"] == "", item["doc"]["relPath"]))
    return query_terms, scored


def search_wiki(
    query: str,
    vault_dir: str | None = None,
    scope: str = "all",
    note_type: str | None = None,
    project: str | None = None,
    domain: str | None = None,
    tag: str | None = None,
    include_compacted: bool = True,
    limit: int = 30,
    cwd: str | None = None,
) -> dict[str, Any]:
    wiki_dir = resolve_wiki_dir(vault_dir, cwd=cwd)
    docs, _, _, _ = _load_searchable_docs(wiki_dir, scope=scope, include_meta_for_type=note_type, build_graph=False)
    query_terms, scored = _score_documents(
        docs,
        query,
        note_type=note_type,
        project=project,
        domain=domain,
        tag=tag,
        include_compacted=include_compacted,
        prompt_mode=False,
    )

    literal_phrase = query.strip().lower()
    matches: list[dict[str, Any]] = []
    for item in scored[:limit]:
        d = item["doc"]
        hits = _extract_hit_lines(d["raw"], d["relPath"], query_terms, literal_phrase, max_hits=5)
        if not hits:
            hits = [{"line": 0, "text": f"[match] {d['title']}"}]
        matches.append(
            {
                "relPath": d["relPath"],
                "type": d["type"],
                "project": d["project"],
                "title": d["title"],
                "summary": d["summary"],
                "domain": d["domain"],
                "status": d["status"],
                "kind": d["kind"],
                "tags": d["tags"],
                "updated": d["updated"],
                "score": item["score"],
                "matchedTerms": item["matchedTerms"],
                "hits": hits,
            }
        )

    return {
        "wikiDir": str(wiki_dir),
        "query": query,
        "queryTerms": query_terms,
        "count": len(matches),
        "matches": matches,
    }


def _truncate_summary(text: str, max_len: int = 160) -> str:
    cleaned = " ".join((text or "").split())
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 1].rstrip() + "…"


def _format_note_pointer(note: dict[str, Any], extra_tag: str = "") -> str:
    rel = note["relPath"]
    meta_parts = [p for p in (note.get("type"), note.get("domain") or note.get("project"), note.get("kind"), extra_tag) if p]
    meta = f" [{', '.join(meta_parts)}]" if meta_parts else ""
    summary = _truncate_summary(str(note.get("summary", "")))
    return f"- `{rel}`{meta} — {summary}" if summary else f"- `{rel}`{meta}"


def _join_with_budget(header: str, body_lines: list[str], footer: str, max_chars: int) -> str:
    lines = [header]
    used = len(header) + len(footer) + 2
    for line in body_lines:
        if used + len(line) + 1 > max_chars:
            break
        lines.append(line)
        used += len(line) + 1
    if footer:
        lines.append(footer)
    return "\n".join(lines)


def surface_context(
    query: str = "",
    *,
    cwd: str | None = None,
    vault_dir: str | None = None,
    project_override: str | None = None,
    scope: str = "wiki",
    limit: int = 6,
    hops: int = 1,
    min_score: float = 0.0,
    exclude: set[str] | list[str] | None = None,
    prompt_mode: bool = False,
    max_chars: int = 2000,
    _precomputed_ctx: dict[str, Any] | None = None,
) -> dict[str, Any]:
    eff = resolve_effective_config(explicit_vault=vault_dir, cwd=cwd)
    wiki_dir = eff["wikiDir"]
    exclude_set = set(exclude or ())

    if not wiki_dir.is_dir():
        return {
            "wikiDir": str(wiki_dir),
            "wikiDirSource": eff["wikiDirSource"],
            "isOverridden": eff["isOverridden"],
            "vaultExists": False,
            "mode": "query" if query.strip() else "session",
            "query": query,
            "matches": [],
            "neighbors": [],
            "surfacedPaths": [],
            "markdown": "",
        }

    # Mode 1: Session/repo startup surfacing (no query)
    if not query.strip():
        ctx = (
            _precomputed_ctx
            if _precomputed_ctx is not None
            else get_context(cwd=cwd, vault_dir=str(wiki_dir), project_override=project_override)
        )
        project_slug = ctx["projectSlug"] if ctx["projectHubExists"] else ""
        hub_rel = ctx["projectHubRelPath"] if ctx["projectHubExists"] else ""
        body_lines: list[str] = []
        surfaced: list[str] = []
        pointers: list[dict[str, Any]] = []

        if ctx["projectHubExists"]:
            summary = _truncate_summary(ctx.get("projectSummary", ""))
            header = f"[Wiki Context] Vault: `{wiki_dir}` | Project: `{project_slug}` (`{hub_rel}`)"
            if summary:
                header += f" — {summary}"
            if hub_rel not in exclude_set:
                surfaced.append(hub_rel)

            branch_items = [*ctx["branchWork"], *ctx["branchChildWork"]]
            branch_paths = {w["relPath"] for w in branch_items}
            other_active = [w for w in ctx["activeWork"] if w["relPath"] not in branch_paths]

            if branch_items:
                body_lines.append(f"Branch work (`{ctx['branch']}`):")
                for w in branch_items[:limit]:
                    if w["relPath"] in exclude_set:
                        continue
                    body_lines.append(_format_note_pointer(w, extra_tag=w.get("status", "")))
                    surfaced.append(w["relPath"])
                    pointers.append(w)

            if other_active:
                body_lines.append("Active work:")
                for w in other_active[: max(2, limit // 2)]:
                    if w["relPath"] in exclude_set:
                        continue
                    body_lines.append(_format_note_pointer(w, extra_tag=w.get("status", "")))
                    surfaced.append(w["relPath"])
                    pointers.append(w)

            if ctx["uncompactedSessions"]:
                n_uncomp = ctx["uncompactedCount"]
                label = f"Uncompacted sessions ({n_uncomp})"
                if ctx["compactionRecommended"]:
                    label += f" — {ctx['compactionMessage']}"
                body_lines.append(label + ":")
                for s in ctx["uncompactedSessions"][-3:]:
                    if s["relPath"] in exclude_set:
                        continue
                    body_lines.append(_format_note_pointer(s))
                    surfaced.append(s["relPath"])
                    pointers.append(s)

            if ctx["acceptedDecisions"]:
                body_lines.append("Accepted decisions:")
                for d in ctx["acceptedDecisions"][:3]:
                    if d["relPath"] in exclude_set:
                        continue
                    body_lines.append(_format_note_pointer(d))
                    surfaced.append(d["relPath"])
                    pointers.append(d)

            related_all = [*ctx["relatedTopics"], *ctx["relatedSyntheses"]]
            if related_all:
                body_lines.append("Related topics & syntheses:")
                for r in related_all[:limit]:
                    if r["relPath"] in exclude_set:
                        continue
                    note_copy = dict(r)
                    note_copy.setdefault("type", "synthesis" if r["relPath"].startswith("syntheses/") else "topic")
                    body_lines.append(_format_note_pointer(note_copy, extra_tag=f"via {r['via']}"))
                    surfaced.append(r["relPath"])
                    pointers.append(note_copy)

            footer = "Pointers only — read full notes on demand or run `wiki-recall` / `wiki-query`."
            markdown = _join_with_budget(header, body_lines, footer, max_chars)
        else:
            avail_projects = ctx.get("availableProjects") or []
            avail_domains = ctx.get("availableDomains") or {}
            if not avail_projects and not avail_domains:
                markdown = ""
            else:
                header = f"[Wiki Context] Vault: `{wiki_dir}` (no tracked project hub for `{ctx['cwd']}`)."
                if avail_projects:
                    slugs = ", ".join(f"`{p['slug']}`" for p in avail_projects[:10])
                    body_lines.append(f"- Projects: {slugs}")
                if avail_domains:
                    doms = ", ".join(f"`{k}` ({v})" for k, v in list(avail_domains.items())[:10])
                    body_lines.append(f"- Topic domains: {doms}")
                footer = "Read `index.md` or run `wiki-recall` / `wiki-query` for details."
                markdown = _join_with_budget(header, body_lines, footer, max_chars)

        return {
            "wikiDir": str(wiki_dir),
            "wikiDirSource": eff["wikiDirSource"],
            "isOverridden": eff["isOverridden"],
            "vaultExists": True,
            "mode": "session",
            "query": "",
            "projectSlug": project_slug,
            "projectHubExists": ctx["projectHubExists"],
            "matches": pointers,
            "neighbors": [],
            "surfacedPaths": list(dict.fromkeys(surfaced)),
            "markdown": markdown,
        }

    # Mode 2: Query / prompt-conditioned surfacing (single vault pass + 1-hop graph expansion)
    if prompt_mode and not extract_query_terms(query, prompt_mode=True):
        return {
            "wikiDir": str(wiki_dir),
            "wikiDirSource": eff["wikiDirSource"],
            "isOverridden": eff["isOverridden"],
            "vaultExists": True,
            "mode": "query",
            "query": query,
            "queryTerms": [],
            "projectSlug": "",
            "projectHubExists": False,
            "matches": [],
            "neighbors": [],
            "surfacedPaths": [],
            "markdown": "",
        }

    project_slug = ""
    hub_rel = ""
    hub_exists = False
    if _precomputed_ctx is not None:
        hub_exists = bool(_precomputed_ctx.get("projectHubExists"))
        project_slug = str(_precomputed_ctx.get("projectSlug", "")) if hub_exists else ""
        hub_rel = str(_precomputed_ctx.get("projectHubRelPath", "")) if hub_exists else ""
    else:
        if project_override:
            cand_slug = slugify(project_override)
            cand_rel = f"projects/{cand_slug}/{cand_slug}.md"
            if (wiki_dir / cand_rel).is_file():
                project_slug, hub_rel, hub_exists = cand_slug, cand_rel, True
        else:
            target_cwd = expand_path(cwd) if cwd else Path.cwd().resolve()
            _, is_git_repo, worktree_root, canonical_root = get_canonical_repo_root(target_cwd)
            if is_git_repo:
                rem = run_git(["remote", "get-url", "origin"], worktree_root)
                remote = rem["stdout"] if rem["ok"] else ""
                cand_slug = resolve_project_slug(wiki_dir, canonical_root, remote)
                cand_rel = f"projects/{cand_slug}/{cand_slug}.md"
                if (wiki_dir / cand_rel).is_file():
                    project_slug, hub_rel, hub_exists = cand_slug, cand_rel, True

    docs, nodes, outbound, inbound = _load_searchable_docs(
        wiki_dir, scope=scope, build_graph=(hops >= 1 or hub_exists)
    )

    boost_paths: set[str] = set()
    if hub_exists:
        boost_paths.add(hub_rel)
        boost_paths.update(outbound.get(hub_rel, ()))
        boost_paths.update(inbound.get(hub_rel, ()))

    effective_min = min_score if min_score > 0 else (DEFAULT_HOOK_CONFIG["minScore"] if prompt_mode else 0.0)
    query_terms, scored = _score_documents(
        docs,
        query,
        include_compacted=not prompt_mode,
        exclude=exclude_set,
        boost_project=project_slug or None,
        boost_paths=boost_paths,
        prompt_mode=prompt_mode,
        min_score=effective_min,
    )

    direct_matches: list[dict[str, Any]] = []
    for item in scored[:limit]:
        d = item["doc"]
        direct_matches.append(
            {
                "relPath": d["relPath"],
                "type": d["type"],
                "project": d["project"],
                "title": d["title"],
                "summary": d["summary"],
                "domain": d["domain"],
                "status": d["status"],
                "kind": d["kind"],
                "tags": d["tags"],
                "updated": d["updated"],
                "score": item["score"],
                "matchedTerms": item["matchedTerms"],
            }
        )

    neighbors: list[dict[str, Any]] = []
    if hops >= 1 and direct_matches:
        direct_paths = {m["relPath"] for m in direct_matches}
        neighbor_scores: dict[str, tuple[float, str]] = {}

        for seed in direct_matches[:3]:
            seed_rel = seed["relPath"]
            seed_score = float(seed["score"])
            for target_rel in outbound.get(seed_rel, ()):
                if target_rel in direct_paths or target_rel in exclude_set:
                    continue
                node = nodes.get(target_rel)
                if not node or node["type"] not in {"topic", "synthesis", "decision", "work", "project"}:
                    continue
                if node["type"] == "work" and node["status"] in {"done", "archived"}:
                    continue
                if node["type"] == "decision" and node["status"] == "superseded":
                    continue
                cand_score = round(seed_score * 0.45 * _type_weight(node), 3)
                prev = neighbor_scores.get(target_rel)
                if prev is None:
                    neighbor_scores[target_rel] = (cand_score, f"linked from {seed_rel}")
                else:
                    neighbor_scores[target_rel] = (round(prev[0] + cand_score * 0.5, 3), prev[1])

            for src_rel in inbound.get(seed_rel, ()):
                if src_rel in direct_paths or src_rel in exclude_set:
                    continue
                node = nodes.get(src_rel)
                if not node or node["type"] not in {"topic", "synthesis", "decision", "work"}:
                    continue
                if node["type"] == "work" and node["status"] in {"done", "archived"}:
                    continue
                if node["type"] == "decision" and node["status"] == "superseded":
                    continue
                cand_score = round(seed_score * 0.35 * _type_weight(node), 3)
                prev = neighbor_scores.get(src_rel)
                if prev is None:
                    neighbor_scores[src_rel] = (cand_score, f"links to {seed_rel}")
                else:
                    neighbor_scores[src_rel] = (round(prev[0] + cand_score * 0.5, 3), prev[1])

        ranked_neighbors = sorted(neighbor_scores.items(), key=lambda kv: (-kv[1][0], kv[0]))
        max_neighbors = min(2 if prompt_mode else 4, max(1, limit // 2))
        for rel, (n_score, via) in ranked_neighbors[:max_neighbors]:
            node = nodes[rel]
            neighbors.append(
                {
                    "relPath": rel,
                    "type": node["type"],
                    "project": node["project"],
                    "title": node["title"],
                    "summary": node["summary"],
                    "domain": node["domain"],
                    "status": node["status"],
                    "kind": node["kind"],
                    "tags": node["tags"],
                    "updated": node["updated"],
                    "score": n_score,
                    "via": via,
                }
            )

    surfaced = [m["relPath"] for m in direct_matches] + [n["relPath"] for n in neighbors]
    markdown = ""
    if direct_matches:
        header = f"[Wiki Context] Vault: `{wiki_dir}` | Relevant notes:"
        body_lines = [_format_note_pointer(m) for m in direct_matches]
        if neighbors:
            body_lines.append("Connected via wikilinks:")
            for n in neighbors:
                body_lines.append(_format_note_pointer(n, extra_tag=n["via"]))
        footer = "Pointers only — read full notes on demand if relevant."
        markdown = _join_with_budget(header, body_lines, footer, max_chars)

    return {
        "wikiDir": str(wiki_dir),
        "wikiDirSource": eff["wikiDirSource"],
        "isOverridden": eff["isOverridden"],
        "vaultExists": True,
        "mode": "query",
        "query": query,
        "queryTerms": query_terms,
        "projectSlug": project_slug,
        "projectHubExists": hub_exists,
        "matches": direct_matches,
        "neighbors": neighbors,
        "surfacedPaths": list(dict.fromkeys(surfaced)),
        "markdown": markdown,
    }


def find_backlinks(target: str, vault_dir: str | None = None, cwd: str | None = None) -> dict[str, Any]:
    wiki_dir = resolve_wiki_dir(vault_dir, cwd=cwd)
    v_idx = VaultIndex(wiki_dir)
    resolved_targets = v_idx.resolve(target)
    canonical = {
        re.sub(r"\.md$", "", t.lower())
        for t in (resolved_targets if resolved_targets else [to_posix(target)])
    }
    target_stem = os.path.basename(re.sub(r"\.md$", "", to_posix(target).lower()))

    backlinks: list[dict[str, Any]] = []
    for full, rel in v_idx.all_files:
        if not rel.endswith(".md") or rel.startswith("_templates/"):
            continue
        content = full.read_text(encoding="utf-8", errors="replace")
        matched: list[str] = []
        for link in extract_wikilinks(content):
            res = [re.sub(r"\.md$", "", r.lower()) for r in v_idx.resolve(link)]
            clean = re.sub(r"\.md$", "", to_posix(link).lower())
            if any(r in canonical for r in res) or clean in canonical or ("/" not in clean and clean == target_stem):
                if link not in matched:
                    matched.append(link)
        if matched:
            backlinks.append({"source": rel, "links": matched})

    return {
        "wikiDir": str(wiki_dir),
        "target": target,
        "resolvedTargets": resolved_targets,
        "count": len(backlinks),
        "backlinks": backlinks,
    }


def _branch_exists_in_repo(repo_dir: Path, branch: str) -> bool | None:
    local = run_git(["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"], repo_dir)
    if not local["available"]:
        return None
    if local["ok"]:
        return True
    remote = run_git(["show-ref", "--verify", "--quiet", f"refs/remotes/origin/{branch}"], repo_dir)
    return remote["ok"]


def validate_base_view_text(text: str, rel_path: str) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    lines = text.replace("\r\n", "\n").splitlines()
    for idx, line in enumerate(lines):
        if line.strip() != "filters:":
            continue
        base_indent = len(line) - len(line.lstrip(" "))
        child_keys: list[str] = []
        child_indent: int | None = None
        has_bare_list = False
        for sub in lines[idx + 1 :]:
            if not sub.strip() or sub.strip().startswith("#"):
                continue
            indent = len(sub) - len(sub.lstrip(" "))
            if indent <= base_indent:
                break
            if child_indent is None:
                child_indent = indent
            if indent == child_indent:
                sub_stripped = sub.strip()
                if sub_stripped.startswith("- "):
                    has_bare_list = True
                    break
                child_keys.append(sub_stripped.split(":", 1)[0].strip())
        if has_bare_list:
            issues.append(
                {
                    "file": rel_path,
                    "line": idx + 1,
                    "reason": "filters block must not be a bare YAML list; wrap in and:/or:/not: or use a single string",
                }
            )
        elif len(child_keys) != 1 or child_keys[0] not in {"and", "or", "not"}:
            issues.append(
                {
                    "file": rel_path,
                    "line": idx + 1,
                    "reason": f"filters block must have exactly one of and/or/not (got {child_keys})",
                }
            )
    return issues


def lint_vault(
    vault_dir: str | None = None,
    compact_threshold: int | None = None,
    cwd: str | None = None,
) -> dict[str, Any]:
    eff = resolve_effective_config(explicit_vault=vault_dir, cwd=cwd)
    wiki_dir = eff["wikiDir"]
    threshold = max(1, int(compact_threshold)) if compact_threshold is not None else int(eff["compactThreshold"])
    v_idx = VaultIndex(wiki_dir)

    broken_links: list[dict[str, str]] = []
    missing_frontmatter: list[dict[str, Any]] = []
    invalid_base_views: list[dict[str, Any]] = []
    stale_projects: list[dict[str, str]] = []
    stale_work_branches: list[dict[str, str]] = []
    inbound_content: dict[str, int] = {rel: 0 for _, rel in v_idx.all_files}
    uncompacted_by_project: dict[str, int] = {}
    project_repos: dict[str, Path] = {}
    active_work_with_branch: list[tuple[str, str, str]] = []
    all_wiki_texts: list[str] = []

    line_counts_by_type: dict[str, list[int]] = {}
    note_sizes: list[dict[str, Any]] = []

    for full, rel in v_idx.all_files:
        if rel.startswith("views/") and rel.endswith(".base"):
            base_text = full.read_text(encoding="utf-8", errors="replace")
            invalid_base_views.extend(validate_base_view_text(base_text, rel))
            continue
        if not rel.endswith(".md") or rel.startswith("_templates/") or rel.startswith("raw/"):
            continue
        raw = full.read_text(encoding="utf-8", errors="replace")
        all_wiki_texts.append(raw)
        has_fm, data, _ = parse_frontmatter(raw)
        note_type = str(data.get("type", ""))
        line_count = len(raw.replace("\r\n", "\n").splitlines())

        is_meta_file = rel in {"AGENTS.md", "index.md", "Home.md"}
        if not is_meta_file:
            stat_type = note_type or "untyped"
            line_counts_by_type.setdefault(stat_type, []).append(line_count)
            note_sizes.append({"file": rel, "type": stat_type, "lines": line_count})

            if not has_fm or not note_type:
                missing_frontmatter.append({"file": rel, "missing": ["frontmatter" if not has_fm else "type"]})
            elif note_type in REQUIRED_FIELDS:
                missing = []
                for req in REQUIRED_FIELDS[note_type]:
                    val = data.get(req)
                    if req in BOOL_KEYS:
                        if not isinstance(val, bool):
                            missing.append(f"{req}(bool)")
                    elif val is None or val == "":
                        missing.append(req)
                if missing:
                    missing_frontmatter.append({"file": rel, "type": note_type, "missing": missing})

        if note_type == "project":
            proj_slug = str(data.get("slug") or full.stem)
            repo_val = str(data.get("repo", ""))
            if repo_val:
                repo_path = expand_path(repo_val)
                if not repo_path.exists():
                    stale_projects.append({"file": rel, "repo": repo_val, "reason": "repo path not found on disk"})
                else:
                    project_repos[proj_slug] = repo_path
        elif note_type == "session":
            proj_slug = str(data.get("project", ""))
            if data.get("compacted") is False and proj_slug:
                uncompacted_by_project[proj_slug] = uncompacted_by_project.get(proj_slug, 0) + 1
        elif note_type == "work":
            if data.get("status") == "active" and data.get("branch"):
                active_work_with_branch.append((rel, str(data.get("project", "")), str(data.get("branch", ""))))

        for link in extract_wikilinks(raw):
            resolved = v_idx.resolve(link)
            if not resolved:
                broken_links.append({"source": rel, "target": link})
            else:
                if rel not in {"index.md", "Home.md"}:
                    for target_rel in resolved:
                        if target_rel != rel:
                            inbound_content[target_rel] = inbound_content.get(target_rel, 0) + 1

    for rel, proj_slug, branch in active_work_with_branch:
        repo_path = project_repos.get(proj_slug)
        if repo_path and repo_path.is_dir():
            exists = _branch_exists_in_repo(repo_path, branch)
            if exists is False:
                stale_work_branches.append(
                    {"file": rel, "project": proj_slug, "branch": branch, "reason": "branch not found in local repo"}
                )

    orphans: list[str] = []
    for _, rel in v_idx.all_files:
        if not rel.endswith(".md") or rel.startswith("_templates/") or rel.startswith("raw/"):
            continue
        if rel in {"AGENTS.md", "index.md", "Home.md"}:
            continue
        # Project hubs and session logs are top-level or chronological entries; focus orphan check on
        # topics, syntheses, decisions, and work items with zero inbound references from other notes.
        is_project_hub = bool(re.match(r"^projects/([^/]+)/\1\.md$", rel))
        is_session = "/sessions/" in rel
        if is_project_hub or is_session:
            continue
        if inbound_content.get(rel, 0) == 0:
            orphans.append(rel)

    corpus_lower = "\n".join(all_wiki_texts).lower()
    uningested_raw = [
        rel
        for _, rel in v_idx.all_files
        if rel.startswith("raw/sources/")
        and rel.lower() not in corpus_lower
        and os.path.basename(rel).lower() not in corpus_lower
    ]

    uncompacted_warnings = [
        {"project": proj, "uncompactedCount": count, "threshold": threshold}
        for proj, count in sorted(uncompacted_by_project.items())
        if count >= threshold
    ]

    # Informational size metrics only (never counted as lint issues in v1).
    by_type_stats: dict[str, dict[str, Any]] = {}
    for t, counts in sorted(line_counts_by_type.items()):
        by_type_stats[t] = {
            "count": len(counts),
            "minLines": min(counts),
            "medianLines": statistics.median(counts),
            "maxLines": max(counts),
        }
    largest_notes = sorted(note_sizes, key=lambda n: n["lines"], reverse=True)[:10]

    total_issues = (
        len(broken_links)
        + len(orphans)
        + len(missing_frontmatter)
        + len(invalid_base_views)
        + len(stale_projects)
        + len(stale_work_branches)
        + len(uningested_raw)
        + len(uncompacted_warnings)
    )

    return {
        "wikiDir": str(wiki_dir),
        "totalNotes": len(note_sizes),
        "totalIssues": total_issues,
        "brokenLinks": broken_links,
        "orphans": orphans,
        "missingFrontmatter": missing_frontmatter,
        "invalidBaseViews": invalid_base_views,
        "uncompactedBuildup": uncompacted_warnings,
        "staleProjects": stale_projects,
        "staleWorkBranches": stale_work_branches,
        "uningestedRaw": uningested_raw,
        "sizeStats": {
            "note": "Informational only (no line-count thresholds enforced in v1).",
            "byType": by_type_stats,
            "largestNotes": largest_notes,
        },
    }


def commit_files(
    files: list[str],
    message: str,
    vault_dir: str | None = None,
    force: bool = False,
    cwd: str | None = None,
) -> dict[str, Any]:
    eff = resolve_effective_config(explicit_vault=vault_dir, cwd=cwd)
    wiki_dir = eff["wikiDir"]
    if not force and not eff["autoCommit"]:
        return {"wikiDir": str(wiki_dir), "committed": False, "reason": "auto-commit-disabled"}
    if not (wiki_dir / ".git").exists():
        return {"wikiDir": str(wiki_dir), "committed": False, "reason": "not-a-git-repo"}
    if not files:
        raise ValueError("--files requires at least one file path")

    rel_paths: list[str] = []
    for f in files:
        p = Path(f)
        full = p.resolve() if p.is_absolute() else (wiki_dir / f).resolve()
        try:
            rel = to_posix(full.relative_to(wiki_dir))
        except ValueError as exc:
            raise ValueError(f"Path is outside vault {wiki_dir}: {f}") from exc
        rel_paths.append(rel)

    with vault_lock(wiki_dir):
        _ensure_git_identity(wiki_dir)
        add_res = run_git(["add", "--", *rel_paths], wiki_dir)
        if not add_res["available"]:
            return {"wikiDir": str(wiki_dir), "committed": False, "reason": "git-unavailable"}
        if not add_res["ok"]:
            return {"wikiDir": str(wiki_dir), "committed": False, "reason": f"git-add-failed: {add_res['stderr']}"}

        diff_res = run_git(["diff", "--cached", "--name-only", "--", *rel_paths], wiki_dir)
        if not diff_res["stdout"]:
            return {"wikiDir": str(wiki_dir), "committed": False, "reason": "nothing-to-commit", "files": rel_paths}

        commit_res = run_git(["commit", "-m", message, "--", *rel_paths], wiki_dir)
        return {
            "wikiDir": str(wiki_dir),
            "committed": commit_res["ok"],
            "files": rel_paths,
            "message": message,
            "details": commit_res["stdout"] if commit_res["ok"] else commit_res["stderr"],
        }


def _link_or_copy_dir(src: Path, dest: Path, mode: str, dry_run: bool) -> str:
    if dry_run:
        return f"{mode}:{dest}"
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() or dest.is_symlink():
        if dest.is_symlink() or dest.is_file():
            dest.unlink()
        else:
            shutil.rmtree(dest)
    if mode == "link":
        try:
            os.symlink(src, dest, target_is_directory=True)
            return f"linked:{dest}"
        except OSError:
            pass
    shutil.copytree(src, dest)
    return f"copied:{dest}"


def install_harness(target: str = "all", mode: str = "link", dry_run: bool = False) -> dict[str, Any]:
    home = Path.home()
    targets = ["agy", "codex", "claude", "pi"] if target == "all" else [target]
    skills_dir = PLUGIN_ROOT / "skills"
    skill_names = sorted(d.name for d in skills_dir.iterdir() if d.is_dir()) if skills_dir.is_dir() else []
    actions: list[str] = []

    for t in targets:
        if t == "agy":
            plugins_dir = home / ".gemini" / "config" / "plugins"
            outcome = _link_or_copy_dir(PLUGIN_ROOT, plugins_dir / PLUGIN_ROOT.name, mode, dry_run)
            actions.append(f"agy:{outcome}")
            continue

        harness_dirs = {
            "codex": home / ".codex" / "skills",
            "claude": home / ".claude" / "skills",
            "pi": home / ".pi" / "agent" / "skills",
        }
        dest_root = harness_dirs.get(t)
        if not dest_root:
            continue
        for skill in skill_names:
            outcome = _link_or_copy_dir(skills_dir / skill, dest_root / skill, mode, dry_run)
            actions.append(f"{t}:{outcome}")

    return {"pluginRoot": str(PLUGIN_ROOT), "target": target, "mode": mode, "dryRun": dry_run, "actions": actions}


# ---------------------------------------------------------------------------
# CLI Argument Parsing
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wiki.py",
        description="Portable Obsidian LLM Wiki CLI (Python 3 stdlib only).",
    )
    parser.add_argument("--vault", dest="vault", default=None, help="Vault directory (overrides WIKI_DIR / overrides / config)")
    parser.add_argument("--cwd", default=None, help="Target working directory for project override & repo resolution (default: cwd)")
    parser.add_argument("--json", action="store_true", help="Output JSON (default is JSON)")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--vault", dest="vault", default=argparse.SUPPRESS, help="Vault directory (overrides WIKI_DIR / overrides / config)")
        p.add_argument("--cwd", default=argparse.SUPPRESS, help="Target working directory for project override & repo resolution (default: cwd)")
        p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output JSON (default is JSON)")

    p_init = sub.add_parser("init", help="Initialize an Obsidian-ready wiki vault")
    add_common(p_init)
    p_init.add_argument("--git", action="store_true", help="Initialize a git repository inside the vault")

    p_info = sub.add_parser("info", aliases=["status"], help="Show resolved vault path, config, and note counts")
    add_common(p_info)

    p_sync = sub.add_parser(
        "sync-assets",
        help="Refresh vault views/*.base and _templates/*.md from plugin assets (preserves Home.md and user notes)",
    )
    add_common(p_sync)
    p_sync.add_argument("--scope", choices=["all", "views", "templates"], default="all")
    p_sync.add_argument("--dry-run", action="store_true")

    p_ctx = sub.add_parser("context", help="Gather git/worktree + project recall context")
    add_common(p_ctx)
    p_ctx.add_argument("--project", default=None, help="Explicit project slug override")
    p_ctx.add_argument("--compact-threshold", type=int, default=None, help="Uncompacted session nudge threshold")
    p_ctx.add_argument("--query", default="", help="Optional task/question to surface relevant notes alongside project context")

    p_new = sub.add_parser("new", help="Scaffold a new note with canonical frontmatter")
    add_common(p_new)
    p_new.add_argument("note_type", choices=["project", "work", "decision", "session", "topic", "synthesis"])
    p_new.add_argument("--title", default="")
    p_new.add_argument("--slug", default="")
    p_new.add_argument("--project", default="")
    p_new.add_argument("--summary", default="")
    p_new.add_argument("--kind", default="stream", choices=sorted(VALID_WORK_KINDS))
    p_new.add_argument("--status", default="")
    p_new.add_argument("--branch", default="")
    p_new.add_argument("--parent", default="")
    p_new.add_argument("--supersedes", default="")
    p_new.add_argument("--work", default="")
    p_new.add_argument("--harness", default="")
    p_new.add_argument("--domain", default="")
    p_new.add_argument("--question", default="")
    p_new.add_argument("--repo", default="")
    p_new.add_argument("--remote", default="")
    p_new.add_argument("--primary-branch", default="main")
    p_new.add_argument("--source", action="append", default=[], help="Source reference (repeatable)")
    p_new.add_argument(
        "--tag",
        "--tags",
        dest="tags",
        action="append",
        default=[],
        help="Tag(s) to add to frontmatter (repeatable or comma-separated)",
    )
    p_new.add_argument("--overwrite", action="store_true")

    p_list = sub.add_parser("list", help="Query wiki notes by frontmatter properties")
    add_common(p_list)
    p_list.add_argument("--type", dest="note_type", default=None)
    p_list.add_argument("--project", default=None)
    p_list.add_argument("--status", default=None)
    p_list.add_argument("--kind", default=None)
    p_list.add_argument("--branch", default=None)
    p_list.add_argument("--compacted", choices=["true", "false"], default=None)
    p_list.add_argument("--tag", default=None)
    p_list.add_argument("--domain", default=None)
    p_list.add_argument("--sort", choices=["updated", "name", "mtime"], default="updated")
    p_list.add_argument("--limit", type=int, default=None)

    p_search = sub.add_parser("search", help="Ranked multi-term search across wiki and/or raw notes")
    add_common(p_search)
    p_search.add_argument("query", nargs="+")
    p_search.add_argument("--scope", choices=["all", "wiki", "raw"], default="all")
    p_search.add_argument("--type", dest="note_type", default=None)
    p_search.add_argument("--project", default=None)
    p_search.add_argument("--domain", default=None)
    p_search.add_argument("--tag", default=None)
    p_search.add_argument("--exclude-compacted", action="store_true", help="Exclude compacted session logs")
    p_search.add_argument("--limit", type=int, default=30)

    p_surf = sub.add_parser(
        "surface",
        aliases=["relevant"],
        help="Build a ranked, graph-aware pointer pack for a repo/session or query",
    )
    add_common(p_surf)
    p_surf.add_argument("query", nargs="*", help="Optional task or question; omit for session/repo startup pointers")
    p_surf.add_argument("--project", default=None, help="Explicit project slug override")
    p_surf.add_argument("--scope", choices=["wiki", "all", "raw"], default="wiki")
    p_surf.add_argument("--limit", type=int, default=6)
    p_surf.add_argument("--hops", type=int, default=1, help="Wikilink graph expansion depth (0 or 1)")
    p_surf.add_argument("--min-score", type=float, default=0.0)
    p_surf.add_argument("--exclude", action="append", default=[], help="Vault-relative path to omit (repeatable)")
    p_surf.add_argument("--prompt-mode", action="store_true", help="Apply high-precision gating for free-form prompts")
    p_surf.add_argument("--max-chars", type=int, default=2000, help="Character budget for markdown output")
    p_surf.add_argument("--format", dest="out_format", choices=["json", "markdown"], default="json")

    p_back = sub.add_parser("backlinks", help="Find incoming wikilinks to a target note")
    add_common(p_back)
    p_back.add_argument("target")

    p_idx = sub.add_parser("index", help="Deterministically rebuild index.md under lock")
    add_common(p_idx)

    p_set = sub.add_parser("set-field", help="Update frontmatter field(s) in one or more notes")
    add_common(p_set)
    p_set.add_argument("files", nargs="+")
    p_set.add_argument("--set", dest="assignments", action="append", required=True, help="key=value or key+=value")
    p_set.add_argument("--no-touch", action="store_true", help="Do not update the 'updated' date field")

    p_lint = sub.add_parser("lint", help="Run vault health checks and informational size metrics")
    add_common(p_lint)
    p_lint.add_argument("--strict", action="store_true", help="Exit non-zero if any lint issues are found")
    p_lint.add_argument("--compact-threshold", type=int, default=None)

    p_commit = sub.add_parser("commit", help="Opt-in, lock-safe, file-scoped git commit inside vault")
    add_common(p_commit)
    p_commit.add_argument("--files", nargs="+", required=True)
    p_commit.add_argument("-m", "--message", required=True)
    p_commit.add_argument("--force", action="store_true", help="Commit even if autoCommit is disabled in config")

    p_inst = sub.add_parser("install", help="Install/symlink skills across agent harnesses")
    p_inst.add_argument("--target", choices=["all", "agy", "codex", "claude", "pi"], default="all")
    p_inst.add_argument("--mode", choices=["link", "copy"], default="link")
    p_inst.add_argument("--dry-run", action="store_true")
    p_inst.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "init":
            result = init_vault(vault_dir=args.vault, init_git=args.git, cwd=args.cwd)
        elif args.command in {"info", "status"}:
            result = get_vault_info(vault_dir=args.vault, cwd=args.cwd)
        elif args.command == "sync-assets":
            result = sync_assets(vault_dir=args.vault, scope=args.scope, dry_run=args.dry_run, cwd=args.cwd)
        elif args.command == "context":
            result = get_context(
                cwd=args.cwd,
                vault_dir=args.vault,
                project_override=args.project,
                compact_threshold=args.compact_threshold,
                query=args.query,
            )
        elif args.command == "new":
            result = create_note(
                args.note_type,
                vault_dir=args.vault,
                title=args.title,
                slug=args.slug,
                project=args.project,
                summary=args.summary,
                kind=args.kind,
                status=args.status,
                branch=args.branch,
                parent=args.parent,
                supersedes=args.supersedes,
                work=args.work,
                harness=args.harness,
                domain=args.domain,
                question=args.question,
                repo=args.repo,
                remote=args.remote,
                primary_branch=args.primary_branch,
                sources=args.source,
                tags=args.tags,
                overwrite=args.overwrite,
                cwd=args.cwd,
            )
        elif args.command == "list":
            result = list_notes(
                vault_dir=args.vault,
                note_type=args.note_type,
                project=args.project,
                status=args.status,
                kind=args.kind,
                branch=args.branch,
                compacted=args.compacted,
                tag=args.tag,
                domain=args.domain,
                sort_by=args.sort,
                limit=args.limit,
                cwd=args.cwd,
            )
        elif args.command == "search":
            result = search_wiki(
                " ".join(args.query),
                vault_dir=args.vault,
                scope=args.scope,
                note_type=args.note_type,
                project=args.project,
                domain=args.domain,
                tag=args.tag,
                include_compacted=not args.exclude_compacted,
                limit=args.limit,
                cwd=args.cwd,
            )
        elif args.command in {"surface", "relevant"}:
            result = surface_context(
                " ".join(args.query),
                cwd=args.cwd,
                vault_dir=args.vault,
                project_override=args.project,
                scope=args.scope,
                limit=args.limit,
                hops=args.hops,
                min_score=args.min_score,
                exclude=args.exclude,
                prompt_mode=args.prompt_mode,
                max_chars=args.max_chars,
            )
            if args.out_format == "markdown":
                if result["markdown"]:
                    print(result["markdown"])
                return 0
        elif args.command == "backlinks":
            result = find_backlinks(args.target, vault_dir=args.vault, cwd=args.cwd)
        elif args.command == "index":
            result = rebuild_index(vault_dir=args.vault, cwd=args.cwd)
        elif args.command == "set-field":
            result = set_fields(
                args.files,
                args.assignments,
                vault_dir=args.vault,
                touch_updated=not args.no_touch,
                cwd=args.cwd,
            )
        elif args.command == "lint":
            result = lint_vault(vault_dir=args.vault, compact_threshold=args.compact_threshold, cwd=args.cwd)
            print(json.dumps(result, indent=2))
            return 1 if args.strict and result["totalIssues"] > 0 else 0
        elif args.command == "commit":
            result = commit_files(args.files, args.message, vault_dir=args.vault, force=args.force, cwd=args.cwd)
        elif args.command == "install":
            result = install_harness(target=args.target, mode=args.mode, dry_run=args.dry_run)
        else:
            parser.error(f"Unknown command: {args.command}")
            return 2
    except Exception as exc:
        print(json.dumps({"error": str(exc)}, indent=2), file=sys.stderr)
        return 1

    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
