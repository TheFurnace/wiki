---
name: wiki-checkpoint
description: "Record a fast, parallel-safe handoff checkpoint in the Obsidian wiki: writes an immutable session note, updates branch-scoped work items or files discovered bugs/proposals, records architectural decisions, and serves as the primary point for updating evergreen topics."
---

# Wiki Checkpoint

Hand off session progress safely without bloating shared documents or colliding with parallel agents.

> **CLI path:** Invoke `python3 <plugin-root>/scripts/wiki.py`, where `<plugin-root>` is `../..` relative to this `SKILL.md` file's resolved directory (`../../scripts/wiki.py`).

## Golden Rules

- **Never edit the Project Hub (`projects/<slug>/<slug>.md`) during a routine checkpoint.** Only `wiki-compact` rewrites hubs.
- **Always write a new immutable session file** (`compacted: false`). Never append to an existing session note.
- **Be strictly factual:** Record only observed git state, file paths, and command/test outcomes actually executed in this session (`passed`, `failed`, or `not run`). Do not commit, stash, or alter repo branches just to make a checkpoint look clean.
- **Never edit `raw/`:** Save bulky test logs, stack traces, or benchmark outputs into new files under `raw/captures/` and link them.

## Procedure

1. **Capture factual repository and vault context:**
   ```bash
   python3 <plugin-root>/scripts/wiki.py context
   ```
   - If the Project Hub does not exist yet, initialize a neutral hub first with `wiki.py new project ...` so the project folder exists.
   - If running commands from outside the target project directory, pass `--cwd <project-dir>` (or `--vault <wikiDir>`) on each `wiki.py` call so project-level wiki overrides apply consistently.

2. **Write the immutable session checkpoint:**
   ```bash
   python3 <plugin-root>/scripts/wiki.py new session \
     --project <projectSlug> \
     --title "<short-topic>" \
     --branch "<branch>" \
     --work "[[<work-slug-if-applicable>]]" \
     --summary "<one-line concrete outcome>"
   ```
   Open the created file in `projects/<slug>/sessions/` and fill every applicable section accurately (`Intent`, `Accomplished`, `Current State`, `Verification`, `Discoveries & Decisions`, `Remaining / Risks`, `Resume From Here`).

3. **Update or create flexible `work/` items (when appropriate):**
   - If working on a dedicated branch/workstream owned by this session, create or concisely update `projects/<slug>/work/<item-slug>.md` (`kind: stream`).
   - If you discovered a bug, conceived a feature proposal, or produced a reusable plan, research memo, or verification summary, create a focused note via:
     ```bash
     python3 <plugin-root>/scripts/wiki.py new work \
       --project <projectSlug> --title "<Title>" \
       --kind stream|bug|proposal|plan|research|verification \
       --status active|proposed|blocked|parked|done \
       --branch "<optional-branch>" \
       --parent "[[<optional-parent-work-slug>]]" \
       --summary "<one-line summary>"
     ```
   - **Parallel-agent safety:** If multiple agents are contributing concurrently to the *same* `work/` note, do not race on editing it—link `work: "[[<item-slug>]]"` from your session note and let `wiki-compact` reconcile.

4. **Record durable decisions (when made):**
   - For architectural or design trade-offs worth preserving, create an immutable ADR:
     ```bash
     python3 <plugin-root>/scripts/wiki.py new decision \
       --project <projectSlug> --title "<Decision Title>" \
       --work "[[<optional-work-slug>]]" \
       --supersedes "[[<optional-prior-decision>]]" \
       --summary "<one-line decision & reason>"
     ```
   - If superseding an older decision, mark the older one superseded:
     ```bash
     python3 <plugin-root>/scripts/wiki.py set-field <old-decision-path> --set status=superseded
     ```

5. **Update evergreen `topics/` (primary update point):**
   - Review discoveries from this session. Anything generally useful beyond this single session/repo (tool quirks, debugging recipes, patterns, library gotchas) belongs in `topics/`.
   - Search first (`wiki.py search "<term>" --type topic`) to avoid duplicating an existing topic.
   - Create a new atomic topic (`wiki.py new topic ...`) or edit an existing topic **in place** (replacing stale/wrong facts cleanly rather than appending dated changelog entries). Update its `updated` date (e.g., via `wiki.py set-field <path> --set updated=YYYY-MM-DD` or editing frontmatter).

6. **Refresh `index.md` and run optional scoped commit:**
   ```bash
   python3 <plugin-root>/scripts/wiki.py index
   ```
   If vault git commits are enabled (`autoCommit: true` in user config), pass **only** the files you created/modified plus `index.md`:
   ```bash
   python3 <plugin-root>/scripts/wiki.py commit \
     --files <touched-files...> index.md \
     -m "chore(wiki): checkpoint <projectSlug> (<short-topic>)"
   ```
   (`commit` safely no-ops when `autoCommit` is disabled.)

7. **Confirm completion concisely:**
   Report the created/updated vault paths, a 1–2 sentence handoff summary, explicit verification state (`passed` / `failed` / `not run` / `not applicable`), and the clearest next action.
