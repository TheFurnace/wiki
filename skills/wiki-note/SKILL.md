---
name: wiki-note
description: "Perform lightweight mid-session updates or corrections to evergreen topics (without a full project checkpoint) OR ingest raw sources/captures into raw/ and compile interlinked wiki topics."
---

# Wiki Note (Mid-Session Topic Updates & Raw Ingest)

Capture reusable knowledge immediately while context is fresh, correct inaccurate topic notes in place, or compile external source material into the wiki graph.

> **CLI path:** Invoke `python3 <plugin-root>/scripts/wiki.py`, where `<plugin-root>` is `../..` relative to this `SKILL.md` file's resolved directory (`../../scripts/wiki.py`).

## Mode A: Mid-Session Topic Update or Correction

Use this mid-session whenever you discover a reusable insight, tool gotcha, or pattern—or notice an existing `topics/` note contains stale or incorrect information—so it is preserved immediately instead of risking loss before `wiki-checkpoint`.

1. **Check for an existing topic first:**
   ```bash
   python3 <plugin-root>/scripts/wiki.py search "<keywords>" --type topic
   ```
2. **Create or surgically edit in place:**
   - **New concept:** Scaffold with:
     ```bash
     python3 <plugin-root>/scripts/wiki.py new topic \
       --title "<Concept Title>" --domain "<optional-domain>" \
       --summary "<one-line takeaway>"
     ```
   - **Existing topic:** Edit the note **in place** to correct facts, refine commands, or clarify invariants. Replace outdated statements rather than appending dated `"Update:"` logs. If a topic has grown to cover distinct sub-concepts, split out a linked sibling topic rather than piling everything into one file.
   - Update `updated` (and `summary` if the core takeaway shifted).
3. **Cross-link cleanly:** Link related `[[topics/...]]` or relevant `[[projects/<slug>/<slug>|<Project>]]` where helpful.
4. **Refresh index & optional scoped commit:**
   ```bash
   python3 <plugin-root>/scripts/wiki.py index
   python3 <plugin-root>/scripts/wiki.py commit \
     --files <touched-topic-paths...> index.md \
     -m "docs(wiki): update topic <slug>"
   ```

## Mode B: Ingest Raw Source Material

Use this when adding articles, specs, docs, transcripts, or reference captures to the vault.

1. **Resolve the vault path & preserve ground truth in `raw/`:**
   - First resolve `<vaultDir>` via `python3 <plugin-root>/scripts/wiki.py info` (from the project directory or with `--cwd <project-dir>`) rather than assuming `~/wiki`; this honors `$WIKI_DIR`, project-local `.agents/wiki.json`, and `~/.agents/wiki.json` (including `overrides`, with legacy `~/.config/wiki/config.json` fallback).
   - Place external references, specs, or articles in `<vaultDir>/raw/sources/<kebab-case-name>.<ext>`.
   - Place bulky terminal dumps, traces, or test outputs in `<vaultDir>/raw/captures/<YYYY-MM-DD>-<name>.<ext>`.
   - Place images or attachments in `<vaultDir>/raw/assets/`.
   - Write each raw file **once** directly (avoid copying with shell commands and then writing the same path again). **Never edit or rewrite files in `raw/` once stored.**
2. **Compile into atomic wiki notes:**
   - Extract the durable concepts into one or more `topics/<slug>.md` notes (or a project `work/` note with `kind: research` or `verification` if project-specific).
   - Reference the raw source in frontmatter (`sources: ["raw/sources/..."]`) and in the body where appropriate.
   - Link related projects and topics using `[[wikilinks]]`.
3. **Refresh index, verify with `lint`, & optional scoped commit:**
   ```bash
   python3 <plugin-root>/scripts/wiki.py index
   python3 <plugin-root>/scripts/wiki.py lint
   python3 <plugin-root>/scripts/wiki.py commit \
     --files <raw-and-topic-paths...> index.md \
     -m "docs(wiki): ingest <source-name>"
   ```
