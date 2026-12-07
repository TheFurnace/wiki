---
name: wiki-compact
description: "Run explicit single-writer compaction for a project: distills uncompacted session checkpoints into the curated Project Hub, reconciles parallel work updates, archives finished work, promotes missed insights to topics, and marks processed sessions compacted."
---

# Wiki Compact

Periodically distill accumulated checkpoints into a clean, current Project Hub so documents stay sharp instead of ballooning.

> **CLI path:** Invoke `python3 <plugin-root>/scripts/wiki.py`, where `<plugin-root>` is `../..` relative to this `SKILL.md` file's resolved directory (`../../scripts/wiki.py`).

## Rules

- **Single-writer discipline:** Run `wiki-compact` explicitly when requested (typically after `wiki-recall` suggests it). Do not run two compactions for the same project in parallel.
- **Rewrite, don't append:** The Project Hub (`projects/<slug>/<slug>.md`) should reflect *current* architectural reality and direction—prune superseded facts rather than stacking bullets.
- **Preserve Obsidian Base embeds:** Keep the `## Live Views` section (`![[views/project-*.base#...]]`) intact inside the Project Hub.
- **Never delete session history:** Mark processed sessions `compacted: true` so they remain available for archaeology while leaving the active recall window.

## Procedure

1. **Inspect current project state and uncompacted sessions:**
   ```bash
   python3 <plugin-root>/scripts/wiki.py context
   python3 <plugin-root>/scripts/wiki.py list --type session --project <projectSlug> --compacted false --sort name
   ```
   (Pass `--cwd <project-dir>` if compacting an overridden project from outside its repo, or `--project <slug>` for a project in the default vault.)

2. **Read the full compaction set:**
   - Read the Project Hub (`projects/<slug>/<slug>.md`).
   - Read all uncompacted session files chronologically.
   - Read active `projects/<slug>/work/*.md` notes referenced by those sessions (or whose status may have changed).

3. **Reconcile `work/` items:**
   - Fold any parallel-agent session updates into the appropriate `work/` note cleanly (replacing outdated status rather than appending logs).
   - Flip completed or abandoned work items to `status: done` or `status: archived` via `wiki.py set-field <path> --set status=done`.
   - If a work item has accumulated bulky plans, research, or test results, split those into sibling `work/` notes (`kind: plan|research|verification`, `parent: "[[<work-slug>]]"`) and offload raw logs to `raw/captures/`.

4. **Promote missed insights and decisions:**
   - Check each session's `Discoveries & Decisions` section.
   - Promote any reusable cross-project insight not yet captured into `topics/`.
   - Extract any durable architectural decision not yet recorded into `projects/<slug>/decisions/`.

5. **Rewrite the Project Hub (`projects/<slug>/<slug>.md`):**
   - Update `## Overview & Architecture`, `## Current Direction`, and `## Related Topics` to match verified current reality.
   - Remove stale status notes, resolved blockers, and chronological noise.
   - Update frontmatter `updated` (and `summary` / `status` if changed).
   - Keep `## Live Views` embeds untouched.

6. **Mark processed sessions as compacted:**
   Preserve each session's original `updated` date with `--no-touch` so recent-activity views aren't flooded:
   ```bash
   python3 <plugin-root>/scripts/wiki.py set-field <session-relpaths...> --set compacted=true --no-touch
   ```

7. **Rebuild `index.md`, verify with `lint`, and optionally commit:**
   ```bash
   python3 <plugin-root>/scripts/wiki.py index
   python3 <plugin-root>/scripts/wiki.py lint
   ```
   If vault git commits are enabled:
   ```bash
   python3 <plugin-root>/scripts/wiki.py commit \
     --files <all-modified-files...> index.md \
     -m "chore(wiki): compact <projectSlug> (<N> sessions)"
   ```

8. **Summarize compaction concisely:**
   Report how many sessions were compacted, what changed in the Project Hub / `work/` / `topics/`, and any remaining `lint` findings.
