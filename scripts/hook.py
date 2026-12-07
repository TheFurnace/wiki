#!/usr/bin/env python3
"""Antigravity lifecycle hook handler for proactive, deduplicated wiki context surfacing.

Reads a camelCase JSON hook payload from stdin (SessionStart or PreInvocation)
and writes a JSON hook response to stdout. Always exits 0 with `{}` on no-op or
error so it never blocks or disrupts a conversation.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import wiki  # noqa: E402

STATE_TTL_SECONDS = 24 * 3600


def _default_state_dir() -> Path:
    uid = str(os.getuid()) if hasattr(os, "getuid") else "user"
    return Path(tempfile.gettempdir()) / f"wiki-hook-state-{uid}"


def _safe_conv_id(raw_id: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", (raw_id or "").strip())
    return cleaned[:96] if cleaned else "default"


def _prune_old_state(state_dir: Path) -> None:
    try:
        cutoff = time.time() - STATE_TTL_SECONDS
        for entry in state_dir.iterdir():
            if entry.suffix == ".json" and entry.is_file():
                try:
                    if entry.stat().st_mtime < cutoff:
                        entry.unlink()
                except OSError:
                    pass
    except OSError:
        pass


def _load_state(state_path: Path) -> dict[str, Any]:
    if not state_path.is_file():
        return {"sessionStartDone": False, "lastPromptHash": "", "seenNotes": []}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {"sessionStartDone": False, "lastPromptHash": "", "seenNotes": []}
        return {
            "sessionStartDone": bool(data.get("sessionStartDone", False)),
            "lastPromptHash": str(data.get("lastPromptHash", "")),
            "seenNotes": [str(x) for x in data.get("seenNotes", [])] if isinstance(data.get("seenNotes"), list) else [],
        }
    except (OSError, json.JSONDecodeError):
        return {"sessionStartDone": False, "lastPromptHash": "", "seenNotes": []}


def _save_state(state_path: Path, state: dict[str, Any]) -> None:
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(state_path.parent, 0o700)
        except OSError:
            pass
        payload = {
            "updatedAt": time.time(),
            "sessionStartDone": bool(state.get("sessionStartDone", False)),
            "lastPromptHash": str(state.get("lastPromptHash", "")),
            "seenNotes": list(dict.fromkeys(str(x) for x in state.get("seenNotes", []))),
        }
        wiki.atomic_write(state_path, json.dumps(payload) + "\n")
    except OSError:
        pass


def _resolve_cwd(payload: dict[str, Any]) -> str | None:
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        return cwd.strip()
    ws = payload.get("workspacePaths")
    if isinstance(ws, list) and ws and isinstance(ws[0], str) and ws[0].strip():
        return ws[0].strip()
    return None


def _inject_response(markdown: str) -> dict[str, Any]:
    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": markdown,
                }
            }
        ]
    }


def handle_hook_event(
    payload: dict[str, Any],
    *,
    state_dir: Path | None = None,
    vault_dir: str | None = None,
) -> dict[str, Any]:
    event = str(payload.get("hookEventName", "")).strip()
    if event not in {"SessionStart", "PreInvocation"}:
        return {}

    cwd = _resolve_cwd(payload)
    eff = wiki.resolve_effective_config(explicit_vault=vault_dir, cwd=cwd)
    hook_cfg = eff["hooks"]
    if not hook_cfg.get("enabled", True):
        return {}

    resolved_vault = eff["wikiDir"]
    if not resolved_vault.is_dir():
        return {}

    s_dir = state_dir or _default_state_dir()
    conv_id = _safe_conv_id(str(payload.get("conversationId", "")))
    vault_hash = hashlib.sha256(str(resolved_vault).encode("utf-8")).hexdigest()[:12]
    state_path = s_dir / f"{conv_id}--{vault_hash}.json"
    state = _load_state(state_path)

    if event == "SessionStart":
        if not hook_cfg.get("sessionStart", True):
            return {}
        if state["sessionStartDone"]:
            return {}
        _prune_old_state(s_dir)

        res = wiki.surface_context(
            query="",
            cwd=cwd,
            vault_dir=str(resolved_vault),
            limit=6,
            max_chars=int(hook_cfg.get("maxChars", 1600)),
        )
        state["sessionStartDone"] = True
        if res.get("surfacedPaths"):
            state["seenNotes"].extend(res["surfacedPaths"])
        _save_state(state_path, state)

        md = str(res.get("markdown", "")).strip()
        return _inject_response(md) if md else {}

    # PreInvocation: prompt-matched, high-confidence, deduplicated per session
    if not hook_cfg.get("preInvocation", True):
        return {}

    prompt = str(payload.get("lastUserInput", "")).strip()
    if len(prompt) < 4:
        return {}
    if prompt.lower().startswith("/wiki"):
        return {}

    prompt_hash = hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16]
    if prompt_hash == state["lastPromptHash"]:
        return {}

    state["lastPromptHash"] = prompt_hash
    if not wiki.extract_query_terms(prompt, prompt_mode=True):
        _save_state(state_path, state)
        return {}

    res = wiki.surface_context(
        query=prompt,
        cwd=cwd,
        vault_dir=str(resolved_vault),
        limit=int(hook_cfg.get("maxItems", 4)),
        hops=1,
        min_score=float(hook_cfg.get("minScore", 4.5)),
        exclude=set(state["seenNotes"]),
        prompt_mode=True,
        max_chars=int(hook_cfg.get("maxChars", 1600)),
    )

    md = str(res.get("markdown", "")).strip()
    if md and res.get("surfacedPaths"):
        state["seenNotes"].extend(res["surfacedPaths"])
    _save_state(state_path, state)

    return _inject_response(md) if md else {}


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
        response = handle_hook_event(payload)
    except Exception:
        response = {}
    print(json.dumps(response))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
