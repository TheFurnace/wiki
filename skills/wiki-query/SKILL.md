---
name: wiki-query
description: "Search and traverse the Obsidian wiki graph to answer questions across projects, decisions, work items, topics, and raw sources, with the option to file durable cross-cutting answers as syntheses."
---

# Wiki Query

Answer questions using the compiled knowledge graph without scanning the entire vault blindly.

> **CLI path:** Invoke `python3 <plugin-root>/scripts/wiki.py`, where `<plugin-root>` is `../..` relative to this `SKILL.md` file's resolved directory (`../../scripts/wiki.py`).

## Procedure

1. **Locate candidate notes efficiently:**
   - Start with `index.md` for a high-level map of projects, active work, topics, and syntheses.
   - Narrow down using deterministic CLI queries:
     ```bash
     python3 <plugin-root>/scripts/wiki.py search "<query>" --scope wiki
     python3 <plugin-root>/scripts/wiki.py list --type topic --domain "<domain>"
     python3 <plugin-root>/scripts/wiki.py list --type decision --project "<slug>"
     ```
2. **Traverse the graph selectively:**
   - Read the most relevant notes and follow their `[[wikilinks]]`.
   - Use `wiki.py backlinks <target>` to uncover related work items, decisions, or projects referencing a concept.
   - Search `raw/` (`wiki.py search "<query>" --scope raw`) if you need primary source verification or deeper detail.
3. **Synthesize a grounded answer:**
   - Answer clearly and concisely, citing supporting wiki notes via `[[wikilinks]]` (or clickable file paths in chat).
   - State gaps or uncertainty plainly rather than extrapolating beyond what is in the vault.
4. **Offer to file high-value syntheses:**
   - If the answer pulls together insights across multiple projects, decisions, or sources and is likely to be asked again, offer to save it as a synthesis:
     ```bash
     python3 <plugin-root>/scripts/wiki.py new synthesis \
       --title "<Title>" --question "<Question>" \
       --summary "<one-line answer>"
     python3 <plugin-root>/scripts/wiki.py index
     ```
   - Optionally commit scoped files if `autoCommit` is enabled.
