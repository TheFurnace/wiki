# Obsidian LLM Wiki Rules

Maintain a persistent, human- and agent-navigable Obsidian vault (`~/wiki` by default, or configured via `$WIKI_DIR` / `~/.config/wiki/config.json`) using vanilla Markdown, YAML frontmatter, and Obsidian Bases (`views/*.base`):

- **`raw/` is immutable ground truth:** Never edit or delete files in `raw/sources/`, `raw/captures/`, or `raw/assets/`. Offload bulky raw logs or test outputs to `raw/captures/` instead of pasting them into compiled notes.
- **Never edit Project Hubs (`projects/<slug>/<slug>.md`) during routine checkpoints:** Write an append-only session note in `projects/<slug>/sessions/` (`compacted: false`). Only `wiki-compact` rewrites Project Hubs.
- **Keep `work/` flexible and modular:** Use `projects/<slug>/work/` for branches (`stream`), bugs, proposals, plans, research, and summarized verification results. Attach plans/research/test summaries to a parent work item via `parent: "[[...]]"` rather than piling everything into one file.
- **Keep `decisions/` immutable:** New architectural decisions create a new note; supersede older ones via `supersedes: "[[...]]"` and `status: superseded`.
- **Keep `topics/` evergreen and atomic:** Update or correct `topics/` in place (replacing outdated facts rather than appending dated update logs). `wiki-checkpoint` is the primary point for topic updates; use `wiki-note` mid-session when an insight or correction shouldn't wait.
- **Recall on fresh sessions & surface proactively:** Use `wiki-recall` when entering a project (Hub + branch/child work + uncompacted sessions + graph-linked topics/syntheses, nudging `wiki-compact` when buildup accumulates). Mid-session, when `[Wiki Context]` pointers appear or before debugging recurring environment/tool quirks, read only the relevant pointed notes or run `scripts/wiki.py surface "<keywords>" --format markdown` (progressive disclosure).
- **Resolve vault path first:** Check `$WIKI_DIR` or `~/.config/wiki/config.json` (`vaultDir`, default `~/wiki`) or run `scripts/wiki.py info` before exploring—never assume `~/wiki` or scan `$HOME` with `find`.
- **Restricted-sandbox fallback:** If `python3` or the configured `vaultDir` is unavailable inside a restricted shell sandbox (exit 127 or `No such file`), do not chase `nix shell` or `PATH` tweaks—use direct file tools to read/edit vault notes and retry `scripts/wiki.py` with elevated/unsandboxed shell execution when needed.
- **Never hand-edit `index.md`:** Regenerate it deterministically via `scripts/wiki.py index`.
- **Truthfulness:** Record only verified git state, file paths, and observed command/test outcomes.
