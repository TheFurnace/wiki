# wiki — Portable Obsidian LLM Wiki & Project Memory Plugin

A clean-slate, harness-agnostic plugin implementing a **Karpathy-style Obsidian LLM Wiki** built for both humans (vanilla Obsidian Markdown + native Obsidian Bases) and coding agents (portable `SKILL.md` skills + a zero-dependency Python 3 CLI).

## Why This Architecture?

Naive agent wikis frequently fail in two ways:
1. **Document ballooning:** Every checkpoint appends bullets to a monolithic project note until it becomes noisy and contradictory.
2. **Parallel-agent conflicts:** Concurrent agents race on shared files (`projects/<slug>.md`, `index.md`, `log.md`, and git staging).

This plugin eliminates both by separating **high-churn writes** from **curated views**:
* **Append-only checkpoints:** `wiki-checkpoint` always creates a unique immutable session file (`YYYY-MM-DDTHHMMSSZ-<rand4>--<topic>.md`, `compacted: false`) and **never** edits the Project Hub.
* **Dual frontmatter views:** Native Obsidian Bases (`views/*.base`) render live dashboards for humans with zero Markdown churn, while `scripts/wiki.py` queries the exact same frontmatter for agents and deterministically rebuilds `index.md` under a lockfile.
* **LSM-style recall (`Hub + Delta`) & graph-aware surfacing:** `wiki-recall` loads the curated Project Hub, branch/child `work/` items, uncompacted sessions, and 1-hop graph-connected `topics/` & `syntheses/`—suggesting `wiki-compact` once uncompacted sessions hit the threshold (default: `5`). `wiki.py search` and `wiki.py surface` provide zero-dependency multi-term BM25F ranking + 1-hop wikilink expansion.
* **Proactive Antigravity hooks (`hooks.json`):** Automatically injects compact, pointer-only `[Wiki Context]` manifests at `SessionStart` (repo hub, active/branch work, related topics, or vault overview outside git repos) and on `PreInvocation` when a new user prompt strongly matches unseen notes—deduplicated per conversation with zero repeat spam.
* **Flexible `work/` items:** `projects/<slug>/work/` handles active branches (`stream`), `bug` reports, feature `proposal`s, `plan`s, `research`, and `verification` summaries, linked via optional `parent: "[[...]]"` frontmatter.
* **Worktree-aware identity & opt-in git safety:** Parallel `git worktree`s automatically resolve to the same project slug via `git rev-parse --git-common-dir`. Vault git commits are opt-in and file-scoped (`git add/commit -- <only-touched-files>`) behind `.wiki.lock`.

## Vault Structure

```text
~/wiki/
├── AGENTS.md                        # Vault-local contract
├── Home.md                          # Obsidian dashboard embedding top-level .base views
├── index.md                         # Deterministically generated catalog (for agents)
├── views/                           # Native Obsidian .base files
│   ├── projects.base
│   ├── all-work.base
│   ├── topics.base
│   ├── recent-activity.base
│   ├── project-work.base            # Contextual (`this.slug`) embed for project hubs
│   ├── project-decisions.base
│   └── project-sessions.base
├── raw/                             # Immutable ground truth (sources/, captures/, assets/)
├── topics/                          # Cross-project evergreen knowledge
├── syntheses/                       # Compiled multi-source answers from wiki-query
├── _templates/                      # Canonical note templates
└── projects/
    └── <slug>/
        ├── <slug>.md                # Curated Project Hub (rewritten only by wiki-compact)
        ├── work/                    # Flexible work items (streams, bugs, proposals, plans, research, verification)
        ├── decisions/               # Immutable lightweight ADRs
        └── sessions/                # Append-only checkpoints (compacted: false|true)
```

## Skills Included

| Skill | Role |
| :--- | :--- |
| `wiki-recall` | Start/resume a session: load Project Hub + relevant `work/` + uncompacted `sessions/`, report live git drift, suggest `wiki-compact` when buildup reaches threshold. |
| `wiki-checkpoint` | Fast, parallel-safe handoff: write an immutable session note, update branch-scoped `work/` or file bugs/proposals, record ADRs, and update/create `topics/`. |
| `wiki-note` | Mid-session topic creation/correction (so insights aren't forgotten) and raw source ingestion into `raw/sources/` + `topics/`. |
| `wiki-compact` | Explicit single-writer distillation: rewrite Project Hub cleanly, reconcile parallel sessions into `work/`, archive finished work, promote insights to `topics/`, mark sessions `compacted: true`. |
| `wiki-query` | Search and traverse the wiki graph (`index.md`, frontmatter, backlinks) and optionally file durable cross-cutting answers in `syntheses/`. |
| `wiki-lint` | Deterministic hygiene checks (broken wikilinks, orphans, frontmatter, stale branches/repos, uncompacted buildup, uningested `raw/sources/`) plus informational size stats. |

## Quick Start

### 1. Initialize a Vault
```bash
python3 scripts/wiki.py init
# Or with a custom directory and git tracking:
python3 scripts/wiki.py init --vault ~/my-wiki --git
# Inspect resolved vault path, config, and note counts:
python3 scripts/wiki.py info
# Surface a compact, ranked, 1-hop graph-aware pointer pack (session startup or query):
python3 scripts/wiki.py surface --format markdown
python3 scripts/wiki.py surface "obsidian base filter" --format markdown
# Refresh vault views/*.base and _templates/*.md after plugin upgrades (never touches Home.md or user notes):
python3 scripts/wiki.py sync-assets --dry-run
python3 scripts/wiki.py sync-assets
```
Open `~/wiki` as a vault in **Obsidian** (with the core **Bases** plugin enabled) and open `Home.md`.

### 2. Install Across Agent Harnesses
Each skill references `../../scripts/wiki.py` relative to its own resolved path, so symlinking skills preserves CLI discovery across harnesses:

```bash
python3 scripts/wiki.py install --target all --mode link
# Or target one harness: agy | claude | codex | pi
```

### 3. Optional Configuration
Create `~/.config/wiki/config.json` (or `%APPDATA%\wiki\config.json` on Windows):

```json
{
  "vaultDir": "~/wiki",
  "compactThreshold": 5,
  "autoCommit": false,
  "hooks": {
    "enabled": true,
    "sessionStart": true,
    "preInvocation": true,
    "maxItems": 4,
    "minScore": 4.5,
    "maxChars": 1600
  }
}
```
(`hooks` is optional and applies to Antigravity's plugin `hooks.json` lifecycle hooks; set `"enabled": false` or toggle `sessionStart` / `preInvocation` individually.)

## Running Tests

```bash
python3 -m unittest discover -s scripts -v
```
