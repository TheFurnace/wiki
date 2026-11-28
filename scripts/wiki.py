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
import os
import re
import secrets
import shutil
import statistics
import subprocess
import sys
import time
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
LIST_KEYS = {"tags", "sources"}
BOOL_KEYS = {"compacted"}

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


def get_config_path() -> Path:
    if os.environ.get("WIKI_CONFIG"):
        return expand_path(os.environ["WIKI_CONFIG"])
    if os.name == "nt" and os.environ.get("APPDATA"):
        return Path(os.environ["APPDATA"]) / "wiki" / "config.json"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "wiki" / "config.json"


def load_config() -> dict[str, Any]:
    cfg_path = get_config_path()
    if not cfg_path.is_file():
        return {}
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def resolve_wiki_dir(explicit: str | None = None) -> Path:
    if explicit:
        return expand_path(explicit)
    if os.environ.get("WIKI_DIR"):
        return expand_path(os.environ["WIKI_DIR"])
    cfg = load_config()
    if cfg.get("vaultDir"):
        return expand_path(str(cfg["vaultDir"]))
    return (Path.home() / "wiki").resolve()


def resolve_compact_threshold(explicit: int | None = None) -> int:
    if explicit is not None:
        return max(1, int(explicit))
    cfg = load_config()
    if isinstance(cfg.get("compactThreshold"), int) and cfg["compactThreshold"] > 0:
        return int(cfg["compactThreshold"])
    return DEFAULT_COMPACT_THRESHOLD


def resolve_auto_commit() -> bool:
    cfg = load_config()
    return bool(cfg.get("autoCommit", False))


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


def init_vault(vault_dir: str | None = None, init_git: bool = False) -> dict[str, Any]:
    wiki_dir = resolve_wiki_dir(vault_dir)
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


def get_vault_info(vault_dir: str | None = None) -> dict[str, Any]:
    wiki_dir = resolve_wiki_dir(vault_dir)
    cfg_path = get_config_path()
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
        "configPath": str(cfg_path),
        "configExists": cfg_path.is_file(),
        "vaultExists": vault_exists,
        "compactThreshold": resolve_compact_threshold(),
        "autoCommit": resolve_auto_commit(),
        "isGitRepo": (wiki_dir / ".git").exists(),
        "counts": counts,
    }


def sync_assets(
    vault_dir: str | None = None,
    scope: str = "all",
    dry_run: bool = False,
) -> dict[str, Any]:
    if scope not in {"all", "views", "templates"}:
        raise ValueError(f"Invalid --scope '{scope}'. Expected one of: all, views, templates")

    wiki_dir = resolve_wiki_dir(vault_dir)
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
) -> dict[str, Any]:
    wiki_dir = resolve_wiki_dir(vault_dir)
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


def get_context(
    cwd: str | None = None,
    vault_dir: str | None = None,
    project_override: str | None = None,
    compact_threshold: int | None = None,
) -> dict[str, Any]:
    target_cwd = expand_path(cwd) if cwd else Path.cwd().resolve()
    wiki_dir = resolve_wiki_dir(vault_dir)
    threshold = resolve_compact_threshold(compact_threshold)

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
    hub_path = wiki_dir / "projects" / project_slug / f"{project_slug}.md"
    hub_exists = hub_path.is_file()

    work_all = list_notes(vault_dir=str(wiki_dir), note_type="work", project=project_slug)["notes"]
    active_work = [w for w in work_all if w["status"] not in {"done", "archived"}]
    branch_work = [w for w in active_work if branch and w.get("branch") == branch]

    accepted_decisions = list_notes(
        vault_dir=str(wiki_dir), note_type="decision", project=project_slug, status="accepted"
    )["notes"]

    uncompacted_sessions = list_notes(
        vault_dir=str(wiki_dir), note_type="session", project=project_slug, compacted="false", sort_by="name"
    )["notes"]

    uncompacted_count = len(uncompacted_sessions)
    compaction_recommended = uncompacted_count >= threshold

    return {
        "cwd": str(target_cwd),
        "wikiDir": str(wiki_dir),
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
        "projectHubPath": str(hub_path),
        "projectHubRelPath": f"projects/{project_slug}/{project_slug}.md",
        "projectHubExists": hub_exists,
        "branchWork": branch_work,
        "activeWork": active_work,
        "acceptedDecisions": accepted_decisions,
        "uncompactedSessions": uncompacted_sessions,
        "uncompactedCount": uncompacted_count,
        "compactThreshold": threshold,
        "compactionRecommended": compaction_recommended,
        "compactionMessage": (
            f"{uncompacted_count} uncompacted sessions (threshold {threshold}) — consider running wiki-compact."
            if compaction_recommended
            else ""
        ),
    }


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
    overwrite: bool = False,
) -> dict[str, Any]:
    wiki_dir = resolve_wiki_dir(vault_dir)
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
) -> dict[str, Any]:
    wiki_dir = resolve_wiki_dir(vault_dir)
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


def rebuild_index(vault_dir: str | None = None) -> dict[str, Any]:
    wiki_dir = resolve_wiki_dir(vault_dir)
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


def search_wiki(
    query: str,
    vault_dir: str | None = None,
    scope: str = "all",
    note_type: str | None = None,
    project: str | None = None,
    limit: int = 30,
) -> dict[str, Any]:
    wiki_dir = resolve_wiki_dir(vault_dir)
    pattern = re.compile(re.escape(query), re.IGNORECASE)
    matches: list[dict[str, Any]] = []

    for full, rel in walk_files(wiki_dir, extensions=(".md", ".txt")):
        if rel.startswith("_templates/"):
            continue
        if rel in {"index.md", "Home.md", "AGENTS.md"} and note_type is None:
            continue
        if scope == "wiki" and rel.startswith("raw/"):
            continue
        if scope == "raw" and not rel.startswith("raw/"):
            continue

        raw = full.read_text(encoding="utf-8", errors="replace")
        _, data, _ = parse_frontmatter(raw)
        t = str(data.get("type") or ("raw" if rel.startswith("raw/") else "note"))
        if note_type and t != note_type:
            continue
        if project and str(data.get("project") or data.get("slug") or "") != project:
            continue

        hits: list[dict[str, Any]] = []
        if pattern.search(rel):
            hits.append({"line": 0, "text": f"[filename] {rel}"})
        for idx, line in enumerate(raw.replace("\r\n", "\n").split("\n"), start=1):
            if pattern.search(line):
                hits.append({"line": idx, "text": line.strip()[:180]})
                if len(hits) >= 5:
                    break

        if hits:
            matches.append(
                {
                    "relPath": rel,
                    "type": t,
                    "title": data.get("title") or full.stem,
                    "summary": data.get("summary", ""),
                    "hits": hits,
                }
            )
            if len(matches) >= limit:
                break

    return {"wikiDir": str(wiki_dir), "query": query, "count": len(matches), "matches": matches}


def find_backlinks(target: str, vault_dir: str | None = None) -> dict[str, Any]:
    wiki_dir = resolve_wiki_dir(vault_dir)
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


def lint_vault(vault_dir: str | None = None, compact_threshold: int | None = None) -> dict[str, Any]:
    wiki_dir = resolve_wiki_dir(vault_dir)
    threshold = resolve_compact_threshold(compact_threshold)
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
) -> dict[str, Any]:
    wiki_dir = resolve_wiki_dir(vault_dir)
    if not force and not resolve_auto_commit():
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
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--vault", dest="vault", default=None, help="Vault directory (overrides WIKI_DIR / config)")
        p.add_argument("--json", action="store_true", help="Output JSON (default is JSON)")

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
    p_ctx.add_argument("--cwd", default=None, help="Target working directory (default: cwd)")
    p_ctx.add_argument("--project", default=None, help="Explicit project slug override")
    p_ctx.add_argument("--compact-threshold", type=int, default=None, help="Uncompacted session nudge threshold")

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

    p_search = sub.add_parser("search", help="Search wiki and/or raw notes")
    add_common(p_search)
    p_search.add_argument("query", nargs="+")
    p_search.add_argument("--scope", choices=["all", "wiki", "raw"], default="all")
    p_search.add_argument("--type", dest="note_type", default=None)
    p_search.add_argument("--project", default=None)
    p_search.add_argument("--limit", type=int, default=30)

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
    p_inst.add_argument("--json", action="store_true")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "init":
            result = init_vault(vault_dir=args.vault, init_git=args.git)
        elif args.command in {"info", "status"}:
            result = get_vault_info(vault_dir=args.vault)
        elif args.command == "sync-assets":
            result = sync_assets(vault_dir=args.vault, scope=args.scope, dry_run=args.dry_run)
        elif args.command == "context":
            result = get_context(
                cwd=args.cwd,
                vault_dir=args.vault,
                project_override=args.project,
                compact_threshold=args.compact_threshold,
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
                overwrite=args.overwrite,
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
            )
        elif args.command == "search":
            result = search_wiki(
                " ".join(args.query),
                vault_dir=args.vault,
                scope=args.scope,
                note_type=args.note_type,
                project=args.project,
                limit=args.limit,
            )
        elif args.command == "backlinks":
            result = find_backlinks(args.target, vault_dir=args.vault)
        elif args.command == "index":
            result = rebuild_index(vault_dir=args.vault)
        elif args.command == "set-field":
            result = set_fields(
                args.files,
                args.assignments,
                vault_dir=args.vault,
                touch_updated=not args.no_touch,
            )
        elif args.command == "lint":
            result = lint_vault(vault_dir=args.vault, compact_threshold=args.compact_threshold)
            print(json.dumps(result, indent=2))
            return 1 if args.strict and result["totalIssues"] > 0 else 0
        elif args.command == "commit":
            result = commit_files(args.files, args.message, vault_dir=args.vault, force=args.force)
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
