---
name: wiki-lint
description: "Audit Obsidian wiki health: checks broken wikilinks, orphan notes, frontmatter schema issues, uncompacted session buildup, stale repo paths or active work branches, uningested raw sources, and informational note size metrics."
---

# Wiki Lint

Keep the wiki graph healthy and surface buildup early without enforcing arbitrary v1 line-count limits.

> **CLI path:** Invoke `python3 <plugin-root>/scripts/wiki.py`, where `<plugin-root>` is `../..` relative to this `SKILL.md` file's resolved directory (`../../scripts/wiki.py`). Pass `--cwd <project-dir>` (or `--vault <dir>`) when auditing an independent project-overridden wiki from outside its directory.

## Procedure

1. **Run deterministic health checks:**
   ```bash
   python3 <plugin-root>/scripts/wiki.py lint
   ```
2. **Present actionable findings grouped by category:**
   - **`brokenLinks`:** Wikilinks pointing to missing targets.
   - **`missingFrontmatter`:** Notes missing required YAML properties for their `type` (or non-boolean `compacted`).
   - **`invalidBaseViews`:** Vault `views/*.base` files with malformed block-level `filters:` syntax (fix in place or refresh plugin views via `wiki.py sync-assets --scope views`).
   - **`uncompactedBuildup`:** Projects at or above the compaction threshold (suggest running `wiki-compact`).
   - **`staleWorkBranches` & `staleProjects`:** Active `work/` notes whose local git branch was merged/deleted, or project hubs pointing to missing local paths.
   - **`orphans`:** `work/`, `decisions/`, `topics/`, or `syntheses/` notes with zero inbound links from other content notes.
   - **`uningestedRaw`:** Files in `raw/sources/` not referenced anywhere in the compiled wiki.
3. **Report observational size metrics (informational only):**
   - Summarize `sizeStats` (`byType` min/median/max lines and `largestNotes`) purely as evidence to spot naturally growing notes—never treat note length as an automatic failure in v1.
4. **Optional semantic review (when requested):**
   - Inspect flagged or high-churn notes for duplicate topics, contradictory claims, or work notes ready to split (`parent`) or archive (`status: done`/`archived`).
5. **Confirm before applying fixes:**
   - Propose concrete repairs before modifying notes. After applying approved fixes, run `wiki.py index` and re-run `wiki.py lint` to confirm zero remaining issues.
