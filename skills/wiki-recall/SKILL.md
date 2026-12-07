---
name: wiki-recall
description: "Recover project context from the Obsidian wiki on a fresh session or when switching repos: loads the curated Project Hub, active/branch-matched work items, and uncompacted session checkpoints, reports live git drift, and suggests wiki-compact when buildup accumulates."
---

# Wiki Recall

Recover durable project context and recent parallel-agent progress with a bounded, read-only pass.

> **CLI path:** Invoke `python3 <plugin-root>/scripts/wiki.py`, where `<plugin-root>` is `../..` relative to this `SKILL.md` file's resolved directory (`../../scripts/wiki.py`).

## Procedure

1. **Gather factual repo & wiki context:**
   ```bash
   python3 <plugin-root>/scripts/wiki.py context
   # Or when recalling for a specific goal/task:
   python3 <plugin-root>/scripts/wiki.py context --query "<short task description>"
   ```
   - `context` resolves parallel `git worktree`s to the same canonical project slug via `git rev-parse --git-common-dir` and automatically applies any project-level wiki root override (`.agents/wiki.json` or `~/.agents/wiki.json` `overrides`). Pass `--cwd <project-dir>` when recalling from outside the target project.
   - If the resolved vault directory does not exist yet, initialize it with `python3 <plugin-root>/scripts/wiki.py init` (passing `--cwd <project-dir>` if outside the repo, or ask the user if they prefer a custom `WIKI_DIR` / override).
   - If not inside a git repo (or no project hub matches), `context` returns `availableProjects` and `availableDomains`—present the options or ask the user which project slug to recall (or run `wiki.py surface "<goal>" --format markdown` to pull cross-project topics) rather than guessing.

2. **Handle an existing Project Hub (`projectHubExists: true`):**
   - Read the Project Hub (`projectHubPath`) in full.
   - Review the frontmatter summaries returned in `branchWork`, `branchChildWork` (child `plan`/`research`/`verification` notes linked via `parent`), `activeWork`, `acceptedDecisions`, `relatedTopics`, `relatedSyntheses`, and (if `--query` was passed) `queryMatches`.
     - Read the full note only for work items matching the current branch (`branchWork` + `branchChildWork`) or notes directly relevant to the user's stated goal—do not open unrelated work items.
   - Read all **uncompacted** sessions listed in `uncompactedSessions` (sorted chronologically) so you see the live delta since the last compaction, including checkpoints from parallel agents.
   - Open `relatedTopics`, `relatedSyntheses`, or `decisions/` selectively on demand (progressive disclosure) when relevant to the current task.
   - **Do not** edit or "freshen" the Project Hub merely because you read it.

3. **Handle a missing Project Hub (`projectHubExists: false`):**
   - Do not invent architecture, goals, or decisions from directory listings.
   - Offer to initialize a neutral hub via:
     ```bash
     python3 <plugin-root>/scripts/wiki.py new project \
       --slug <projectSlug> --title "<Title>" \
       --repo "<repoRoot>" --remote "<remote>" \
       --primary-branch "<branch-or-main>" \
       --summary "Project hub initialized; establish current direction."
     python3 <plugin-root>/scripts/wiki.py index
     ```
   - Ask the user what they want to focus on.

4. **Surface drift & compaction status concisely:**
   Report only actionable recovery context:
   - Current direction & relevant active work (especially for the current branch/worktree).
   - Key recent progress or open risks from uncompacted sessions.
   - Any mismatch between recorded state and live `git status` / `branch` / `recentCommits` (treat a dirty worktree as normal context, not an error).
   - **Compaction nudge:** If `compactionRecommended` is `true`, clearly mention `compactionMessage` and suggest running `wiki-compact` when convenient (do not auto-compact during recall).
