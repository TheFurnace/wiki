#!/usr/bin/env python3
"""Stdlib unittest suite for scripts/wiki.py."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import wiki  # noqa: E402


def run_git_ok(args: list[str], cwd: Path) -> None:
    res = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {res.stderr}")


class WikiUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.vault = self.root / "vault"
        self.cfg_path = self.root / "config.json"
        self._old_cfg = os.environ.get("WIKI_CONFIG")
        self._old_dir = os.environ.get("WIKI_DIR")
        os.environ["WIKI_CONFIG"] = str(self.cfg_path)
        os.environ.pop("WIKI_DIR", None)

    def tearDown(self) -> None:
        if self._old_cfg is None:
            os.environ.pop("WIKI_CONFIG", None)
        else:
            os.environ["WIKI_CONFIG"] = self._old_cfg
        if self._old_dir is None:
            os.environ.pop("WIKI_DIR", None)
        else:
            os.environ["WIKI_DIR"] = self._old_dir
        self.tmp.cleanup()

    def test_frontmatter_roundtrip_types(self) -> None:
        data = {
            "type": "session",
            "title": 'Session: "quoted" & colon: test',
            "compacted": False,
            "tags": ["session", "auth"],
            "sources": [],
            "empty": "",
        }
        dumped = wiki.dump_frontmatter(data) + "\n# Hello\nBody text.\n"
        has_fm, parsed, body = wiki.parse_frontmatter(dumped)
        self.assertTrue(has_fm)
        self.assertIs(parsed["compacted"], False)
        self.assertEqual(parsed["title"], 'Session: "quoted" & colon: test')
        self.assertEqual(parsed["tags"], ["session", "auth"])
        self.assertEqual(parsed["sources"], [])
        self.assertEqual(parsed["empty"], "")
        self.assertIn("# Hello", body)

    def test_extract_wikilinks_ignores_code(self) -> None:
        md = "\n".join(
            [
                "Real [[topics/alpha|Alpha]] and ![[views/project-work.base#Active]].",
                "Inline `[[ignored-inline]]` should not match.",
                "```markdown",
                "[[ignored-fence]]",
                "```",
                "After fence [[projects/demo/demo]].",
            ]
        )
        links = wiki.extract_wikilinks(md)
        self.assertEqual(links, ["topics/alpha", "views/project-work.base", "projects/demo/demo"])

    def test_init_vault_and_idempotency(self) -> None:
        res1 = wiki.init_vault(vault_dir=str(self.vault), init_git=False)
        self.assertEqual(Path(res1["wikiDir"]), self.vault.resolve())
        self.assertTrue((self.vault / "Home.md").is_file())
        self.assertTrue((self.vault / "index.md").is_file())
        self.assertTrue((self.vault / "AGENTS.md").is_file())
        self.assertTrue((self.vault / "views" / "project-work.base").is_file())
        self.assertTrue((self.vault / "views" / "recent-activity.base").is_file())
        self.assertTrue((self.vault / "_templates" / "work.md").is_file())
        self.assertTrue((self.vault / ".obsidian" / "core-plugins.json").is_file())

        # Modify Home.md and ensure re-init is non-destructive
        (self.vault / "Home.md").write_text("custom home\n", encoding="utf-8")
        wiki.init_vault(vault_dir=str(self.vault), init_git=False)
        self.assertEqual((self.vault / "Home.md").read_text(encoding="utf-8"), "custom home\n")

    def test_base_views_filters_use_valid_obsidian_bases_schema(self) -> None:
        base_files = sorted(wiki.VIEWS_DIR.glob("*.base"))
        self.assertGreater(len(base_files), 0)
        for base_path in base_files:
            lines = base_path.read_text(encoding="utf-8").splitlines()
            for idx, line in enumerate(lines):
                stripped = line.strip()
                if stripped == "filters:":
                    base_indent = len(line) - len(line.lstrip(" "))
                    child_keys: list[str] = []
                    child_indent: int | None = None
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
                            self.assertFalse(
                                sub_stripped.startswith("- "),
                                msg=f"{base_path.name}:{idx + 1}: filters block must not be a bare YAML list; wrap in and:/or:/not: or use a single string",
                            )
                            child_keys.append(sub_stripped.rstrip(":"))
                    self.assertEqual(
                        len(child_keys),
                        1,
                        msg=f"{base_path.name}:{idx + 1}: filters block must have exactly one of and/or/not (got {child_keys})",
                    )
                    self.assertIn(
                        child_keys[0],
                        {"and", "or", "not"},
                        msg=f"{base_path.name}:{idx + 1}: invalid filters key {child_keys[0]!r}",
                    )
            if base_path.name.startswith("project-"):
                text = base_path.read_text(encoding="utf-8")
                self.assertIn(
                    'this.file.ext == "base"',
                    text,
                    msg=f"{base_path.name} must fall back to all projects when opened directly as a .base file",
                )
                self.assertIn(
                    "project == this.slug",
                    text,
                    msg=f"{base_path.name} must scope to this.slug when embedded in a project hub",
                )

    def test_notes_workflow_list_search_backlinks_index_and_set_field(self) -> None:
        wiki.init_vault(vault_dir=str(self.vault))

        proj = wiki.create_note(
            "project",
            vault_dir=str(self.vault),
            slug="alpha",
            title="Alpha Service",
            repo=str(self.root),
            summary="Core backend service.",
        )
        self.assertEqual(proj["relPath"], "projects/alpha/alpha.md")

        work = wiki.create_note(
            "work",
            vault_dir=str(self.vault),
            project="alpha",
            title="OAuth Refresh Race",
            kind="bug",
            status="active",
            branch="fix/oauth-race",
            summary="Concurrent token refresh revokes sessions.",
        )
        self.assertEqual(work["relPath"], "projects/alpha/work/oauth-refresh-race.md")

        plan = wiki.create_note(
            "work",
            vault_dir=str(self.vault),
            project="alpha",
            title="OAuth Fix Plan",
            kind="plan",
            parent="[[oauth-refresh-race]]",
            summary="Mutex design and rollout plan.",
        )
        self.assertEqual(plan["relPath"], "projects/alpha/work/oauth-fix-plan.md")

        dec = wiki.create_note(
            "decision",
            vault_dir=str(self.vault),
            project="alpha",
            title="Use Per User Mutex",
            work="[[oauth-refresh-race]]",
            summary="Serialize refresh calls per user.",
        )
        self.assertTrue(dec["relPath"].startswith("projects/alpha/decisions/"))

        topic = wiki.create_note(
            "topic",
            vault_dir=str(self.vault),
            title="SQLite WAL Concurrency",
            domain="databases",
            summary="Use busy_timeout alongside WAL mode.",
        )
        self.assertEqual(topic["relPath"], "topics/sqlite-wal-concurrency.md")

        # Create 5 uncompacted sessions (must produce unique filenames even in same second)
        session_paths: list[str] = []
        for i in range(5):
            sess = wiki.create_note(
                "session",
                vault_dir=str(self.vault),
                project="alpha",
                title=f"step-{i}",
                branch="fix/oauth-race",
                work="[[oauth-refresh-race]]",
                summary=f"Completed step {i}.",
            )
            session_paths.append(sess["relPath"])
        self.assertEqual(len(set(session_paths)), 5)

        # Verify list filters
        uncomp = wiki.list_notes(vault_dir=str(self.vault), note_type="session", project="alpha", compacted="false")
        self.assertEqual(uncomp["count"], 5)
        bugs = wiki.list_notes(vault_dir=str(self.vault), note_type="work", kind="bug")
        self.assertEqual(bugs["count"], 1)

        # Context should recommend compaction at threshold=5
        ctx = wiki.get_context(cwd=str(self.root), vault_dir=str(self.vault), project_override="alpha")
        self.assertTrue(ctx["compactionRecommended"])
        self.assertEqual(ctx["uncompactedCount"], 5)

        # Mark sessions compacted without touching updated
        wiki.set_fields(session_paths, ["compacted=true"], vault_dir=str(self.vault), touch_updated=False)
        uncomp_after = wiki.list_notes(
            vault_dir=str(self.vault), note_type="session", project="alpha", compacted="false"
        )
        self.assertEqual(uncomp_after["count"], 0)

        # Rebuild index & verify contents
        idx_res = wiki.rebuild_index(vault_dir=str(self.vault))
        self.assertEqual(idx_res["counts"]["projects"], 1)
        self.assertEqual(idx_res["counts"]["activeWork"], 2)
        self.assertEqual(idx_res["counts"]["topics"], 1)
        index_text = (self.vault / "index.md").read_text(encoding="utf-8")
        self.assertIn("[[projects/alpha/alpha|Alpha Service]]", index_text)
        self.assertIn("[[topics/sqlite-wal-concurrency|SQLite WAL Concurrency]]", index_text)

        # Backlinks & Search
        bl = wiki.find_backlinks("alpha", vault_dir=str(self.vault))
        self.assertGreaterEqual(bl["count"], 2)
        srch = wiki.search_wiki("busy_timeout", vault_dir=str(self.vault), scope="wiki")
        self.assertEqual(srch["count"], 1)
        self.assertEqual(srch["matches"][0]["relPath"], "topics/sqlite-wal-concurrency.md")

    def test_lint_and_observational_size_stats(self) -> None:
        wiki.init_vault(vault_dir=str(self.vault))
        wiki.create_note(
            "project",
            vault_dir=str(self.vault),
            slug="demo",
            title="Demo",
            repo=str(self.root / "missing-repo"),
            summary="Demo project.",
        )
        # Add a topic with a broken wikilink and a long body (must NOT fail on line count!)
        t = wiki.create_note(
            "topic",
            vault_dir=str(self.vault),
            title="Long Topic",
            summary="Has many lines and one broken link.",
        )
        long_path = Path(t["path"])
        long_path.write_text(
            long_path.read_text(encoding="utf-8") + "\n[[nonexistent-note]]\n" + ("line\n" * 300),
            encoding="utf-8",
        )
        # Add an uningested raw source
        (self.vault / "raw" / "sources" / "paper.md").write_text("Raw content\n", encoding="utf-8")

        report = wiki.lint_vault(vault_dir=str(self.vault))
        self.assertEqual(len(report["brokenLinks"]), 1)
        self.assertEqual(len(report["staleProjects"]), 1)
        self.assertEqual(report["uningestedRaw"], ["raw/sources/paper.md"])
        # Size stats exist and report the long note without creating a budget error
        self.assertIn("topic", report["sizeStats"]["byType"])
        self.assertGreater(report["sizeStats"]["byType"]["topic"]["maxLines"], 300)
        self.assertNotIn("overBudget", report)

    def test_worktree_resolution_and_opt_in_scoped_commit(self) -> None:
        git_check = wiki.run_git(["--version"], self.root)
        if not git_check["available"]:
            self.skipTest("git not available in test environment")

        # Create a repo + a git worktree and verify both map to the same project slug
        main_repo = self.root / "my-service"
        main_repo.mkdir()
        run_git_ok(["init", "-b", "main"], main_repo)
        run_git_ok(["config", "user.name", "Test"], main_repo)
        run_git_ok(["config", "user.email", "test@local"], main_repo)
        (main_repo / "README.md").write_text("hello\n", encoding="utf-8")
        run_git_ok(["add", "README.md"], main_repo)
        run_git_ok(["commit", "-m", "init"], main_repo)

        wt_dir = self.root / "wt-feature-x"
        run_git_ok(["worktree", "add", "-b", "feat/x", str(wt_dir)], main_repo)

        wiki.init_vault(vault_dir=str(self.vault), init_git=True)
        wiki.create_note(
            "project",
            vault_dir=str(self.vault),
            slug="my-service",
            title="My Service",
            repo=str(main_repo),
            summary="Main service repo.",
        )
        wiki.create_note(
            "work",
            vault_dir=str(self.vault),
            project="my-service",
            title="Feature X",
            kind="stream",
            branch="feat/x",
            summary="Active worktree feature.",
        )

        ctx_main = wiki.get_context(cwd=str(main_repo), vault_dir=str(self.vault))
        ctx_wt = wiki.get_context(cwd=str(wt_dir), vault_dir=str(self.vault))
        self.assertEqual(ctx_main["projectSlug"], "my-service")
        self.assertEqual(ctx_wt["projectSlug"], "my-service")
        self.assertTrue(ctx_wt["isWorktree"])
        self.assertEqual(len(ctx_wt["branchWork"]), 1)
        self.assertEqual(ctx_wt["branchWork"][0]["branch"], "feat/x")

        # Opt-in commit: disabled by default
        s1 = wiki.create_note("session", vault_dir=str(self.vault), project="my-service", title="one")
        s2 = wiki.create_note("session", vault_dir=str(self.vault), project="my-service", title="two")
        res_off = wiki.commit_files([s1["relPath"]], "chore: s1", vault_dir=str(self.vault))
        self.assertFalse(res_off["committed"])
        self.assertEqual(res_off["reason"], "auto-commit-disabled")

        # Enable autoCommit and verify ONLY s1 is committed while s2 stays untracked
        self.cfg_path.write_text(json.dumps({"autoCommit": True}), encoding="utf-8")
        res_on = wiki.commit_files([s1["relPath"]], "chore: s1", vault_dir=str(self.vault))
        self.assertTrue(res_on["committed"])
        status = wiki.run_git(["status", "--porcelain"], self.vault)["stdout"]
        self.assertNotIn(Path(s1["relPath"]).name, status)
        self.assertIn(Path(s2["relPath"]).name, status)

        # Stale active work branch check in lint
        wiki.create_note(
            "work",
            vault_dir=str(self.vault),
            project="my-service",
            title="Merged Branch Work",
            kind="stream",
            status="active",
            branch="feat/deleted-branch",
            summary="Should be flagged as stale by lint.",
        )
        lint_rep = wiki.lint_vault(vault_dir=str(self.vault))
        self.assertEqual(len(lint_rep["staleWorkBranches"]), 1)
        self.assertEqual(lint_rep["staleWorkBranches"][0]["branch"], "feat/deleted-branch")

    def test_cli_end_to_end_invocation(self) -> None:
        script = str(Path(__file__).resolve().parent / "wiki.py")
        cli_vault = self.root / "cli-vault"

        def run_cli(*args: str) -> dict:
            proc = subprocess.run(
                [sys.executable, script, *args, "--vault", str(cli_vault)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=f"CLI failed: {proc.stderr}")
            return json.loads(proc.stdout)

        init_out = run_cli("init")
        self.assertEqual(Path(init_out["wikiDir"]), cli_vault.resolve())
        info_out = run_cli("info")
        self.assertTrue(info_out["vaultExists"])
        self.assertEqual(info_out["counts"]["projects"], 0)
        status_out = run_cli("status")
        self.assertEqual(status_out["wikiDir"], info_out["wikiDir"])
        proj_out = run_cli("new", "project", "--slug", "demo", "--title", "Demo", "--summary", "Demo hub")
        self.assertEqual(proj_out["relPath"], "projects/demo/demo.md")
        run_cli("new", "session", "--project", "demo", "--title", "kickoff", "--summary", "Initial checkpoint")
        run_cli("index")
        lint_out = run_cli("lint", "--strict")
        self.assertEqual(lint_out["totalIssues"], 0)
        self.assertEqual(lint_out["invalidBaseViews"], [])
        info_after = run_cli("info")
        self.assertEqual(info_after["counts"]["projects"], 1)
        self.assertEqual(info_after["counts"]["uncompactedSessions"], 1)

    def test_sync_assets_and_lint_invalid_base_views(self) -> None:
        wiki.init_vault(vault_dir=str(self.vault))
        # Customize user-owned Home.md and AGENTS.md; sync-assets must never overwrite them
        (self.vault / "Home.md").write_text("custom home\n", encoding="utf-8")
        (self.vault / "AGENTS.md").write_text("custom agents\n", encoding="utf-8")

        # Introduce drift in a .base view (invalid bare-list filters) and a template
        bad_base = self.vault / "views" / "project-sessions.base"
        bad_base.write_text(
            "views:\n  - type: table\n    name: Broken\n    filters:\n      - 'compacted == false'\n",
            encoding="utf-8",
        )
        # Also add a custom view using a valid single-line string filter (must NOT false-positive)
        (self.vault / "views" / "custom-inline.base").write_text(
            "filters: 'type == \"session\"'\nviews:\n  - type: table\n    name: Inline\n",
            encoding="utf-8",
        )
        drifted_tpl = self.vault / "_templates" / "topic.md"
        drifted_tpl.write_text("# drifted template\n", encoding="utf-8")

        # Lint should catch the invalid bare-list .base file without flagging the valid inline filter
        rep_bad = wiki.lint_vault(vault_dir=str(self.vault))
        self.assertEqual(len(rep_bad["invalidBaseViews"]), 1)
        self.assertEqual(rep_bad["invalidBaseViews"][0]["file"], "views/project-sessions.base")

        # Dry-run sync reports drifted files without modifying disk
        dry = wiki.sync_assets(vault_dir=str(self.vault), scope="all", dry_run=True)
        self.assertTrue(dry["dryRun"])
        self.assertIn("views/project-sessions.base", dry["updated"])
        self.assertIn("_templates/topic.md", dry["updated"])
        self.assertEqual(drifted_tpl.read_text(encoding="utf-8"), "# drifted template\n")

        # Real sync fixes drifted assets while preserving user-owned Home.md and AGENTS.md
        applied = wiki.sync_assets(vault_dir=str(self.vault), scope="all", dry_run=False)
        self.assertFalse(applied["dryRun"])
        self.assertIn("views/project-sessions.base", applied["updated"])
        self.assertIn("_templates/topic.md", applied["updated"])
        self.assertEqual((self.vault / "Home.md").read_text(encoding="utf-8"), "custom home\n")
        self.assertEqual((self.vault / "AGENTS.md").read_text(encoding="utf-8"), "custom agents\n")

        # Second sync is idempotent and lint now reports zero invalidBaseViews
        again = wiki.sync_assets(vault_dir=str(self.vault), scope="all", dry_run=False)
        self.assertEqual(again["updated"], [])
        rep_ok = wiki.lint_vault(vault_dir=str(self.vault))
        self.assertEqual(rep_ok["invalidBaseViews"], [])


if __name__ == "__main__":
    unittest.main()
