#!/usr/bin/env python3
"""Stdlib unittest suite for scripts/wiki.py."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hook  # noqa: E402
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

    def test_ranked_multi_term_search_and_filters(self) -> None:
        wiki.init_vault(vault_dir=str(self.vault))
        wiki.create_note(
            "project",
            vault_dir=str(self.vault),
            slug="alpha",
            title="Alpha",
            summary="Alpha service.",
        )
        # Topic with strong title/summary match for multi-word non-contiguous query
        t1 = wiki.create_note(
            "topic",
            vault_dir=str(self.vault),
            title="Obsidian Bases Contextual Embeds",
            domain="obsidian",
            summary="Use this.slug filters inside embedded .base views.",
        )
        # Topic with alias for acronym/synonym recall
        t2 = wiki.create_note(
            "topic",
            vault_dir=str(self.vault),
            title="Offline Bubblewrap Sandbox",
            domain="ai-agents",
            summary="Isolate local agents without network access.",
        )
        wiki.set_fields([t2["relPath"]], ["aliases+=bwrap", "tags+=security"], vault_dir=str(self.vault))

        # Compacted session mentioning the same terms in body only
        s1 = wiki.create_note(
            "session",
            vault_dir=str(self.vault),
            project="alpha",
            title="old-notes",
            summary="Unrelated maintenance work.",
        )
        Path(s1["path"]).write_text(
            Path(s1["path"]).read_text(encoding="utf-8") + "\nMentioned obsidian bases filter briefly.\n",
            encoding="utf-8",
        )
        wiki.set_fields([s1["relPath"]], ["compacted=true"], vault_dir=str(self.vault), touch_updated=False)

        # Multi-term non-contiguous query ranks the topic above the compacted session
        res = wiki.search_wiki("obsidian bases filter", vault_dir=str(self.vault), scope="wiki")
        self.assertGreaterEqual(res["count"], 2)
        self.assertEqual(res["matches"][0]["relPath"], t1["relPath"])
        self.assertGreater(res["matches"][0]["score"], res["matches"][1]["score"])
        self.assertIn("base", res["queryTerms"])

        # Exclude compacted sessions
        res_no_comp = wiki.search_wiki(
            "obsidian bases filter",
            vault_dir=str(self.vault),
            scope="wiki",
            include_compacted=False,
        )
        no_comp_paths = [m["relPath"] for m in res_no_comp["matches"]]
        self.assertEqual(no_comp_paths[0], t1["relPath"])
        self.assertNotIn(s1["relPath"], no_comp_paths)

        # Alias + tag + domain filtering
        res_alias = wiki.search_wiki("bwrap", vault_dir=str(self.vault), scope="wiki", domain="ai-agents", tag="security")
        self.assertEqual(res_alias["count"], 1)
        self.assertEqual(res_alias["matches"][0]["relPath"], t2["relPath"])

    def test_richer_context_recall_graph_children_and_non_git_fallback(self) -> None:
        git_check = wiki.run_git(["--version"], self.root)
        if not git_check["available"]:
            self.skipTest("git not available in test environment")

        repo = self.root / "svc"
        repo.mkdir()
        run_git_ok(["init", "-b", "feat/auth"], repo)
        run_git_ok(["config", "user.name", "Test"], repo)
        run_git_ok(["config", "user.email", "test@local"], repo)
        (repo / "README.md").write_text("svc\n", encoding="utf-8")
        run_git_ok(["add", "README.md"], repo)
        run_git_ok(["commit", "-m", "init"], repo)

        wiki.init_vault(vault_dir=str(self.vault))
        hub = wiki.create_note(
            "project",
            vault_dir=str(self.vault),
            slug="svc",
            title="Svc",
            repo=str(repo),
            summary="Service hub summary.",
        )
        t_out = wiki.create_note(
            "topic",
            vault_dir=str(self.vault),
            title="OAuth PKCE Flow",
            domain="auth",
            summary="PKCE verifier and challenge handling.",
        )
        t_back = wiki.create_note(
            "topic",
            vault_dir=str(self.vault),
            title="Backlinked Auth Pattern",
            domain="auth",
            summary="Cross-project pattern linking back to svc.",
        )
        syn = wiki.create_note(
            "synthesis",
            vault_dir=str(self.vault),
            title="Auth Tradeoffs Synthesis",
            question="Which auth flow?",
            summary="Compare PKCE and client credentials.",
        )

        # Link outbound topic + synthesis from hub; link backlink topic -> hub
        Path(hub["path"]).write_text(
            Path(hub["path"]).read_text(encoding="utf-8")
            + f"\n- [[{t_out['relPath'][:-3]}]]\n- [[{syn['relPath'][:-3]}]]\n",
            encoding="utf-8",
        )
        Path(t_back["path"]).write_text(
            Path(t_back["path"]).read_text(encoding="utf-8") + "\n- [[projects/svc/svc]]\n",
            encoding="utf-8",
        )

        # Branch work + child plan linked via parent
        wiki.create_note(
            "work",
            vault_dir=str(self.vault),
            project="svc",
            title="Auth Stream",
            kind="stream",
            branch="feat/auth",
            summary="Implement auth flow.",
        )
        child = wiki.create_note(
            "work",
            vault_dir=str(self.vault),
            project="svc",
            title="Auth Plan",
            kind="plan",
            parent="[[auth-stream]]",
            summary="Step-by-step auth rollout.",
        )

        ctx = wiki.get_context(cwd=str(repo), vault_dir=str(self.vault), query="PKCE verifier")
        self.assertEqual(ctx["projectSummary"], "Service hub summary.")
        self.assertEqual([w["relPath"] for w in ctx["branchChildWork"]], [child["relPath"]])
        related_topic_map = {t["relPath"]: t["via"] for t in ctx["relatedTopics"]}
        self.assertEqual(related_topic_map.get(t_out["relPath"]), "project-hub")
        self.assertEqual(related_topic_map.get(t_back["relPath"]), "backlink")
        self.assertEqual([s["relPath"] for s in ctx["relatedSyntheses"]], [syn["relPath"]])
        self.assertEqual(ctx["queryMatches"][0]["relPath"], t_out["relPath"])

        # Non-git fallback lists availableProjects and availableDomains
        non_git = self.root / "plain-dir"
        non_git.mkdir()
        ctx_non_git = wiki.get_context(cwd=str(non_git), vault_dir=str(self.vault))
        self.assertFalse(ctx_non_git["isGitRepo"])
        self.assertEqual([p["slug"] for p in ctx_non_git["availableProjects"]], ["svc"])
        self.assertEqual(ctx_non_git["availableDomains"].get("auth"), 2)

    def test_surface_context_graph_expansion_and_budget(self) -> None:
        wiki.init_vault(vault_dir=str(self.vault))
        t_seed = wiki.create_note(
            "topic",
            vault_dir=str(self.vault),
            title="Systemd User Timers in WSL",
            domain="wsl",
            summary="Run persistent user timers with explicit PATH injection.",
        )
        t_neighbor = wiki.create_note(
            "topic",
            vault_dir=str(self.vault),
            title="Headless Cron Flock Serialization",
            domain="linux",
            summary="Prevent overlapping runs using flock locks.",
        )
        Path(t_seed["path"]).write_text(
            Path(t_seed["path"]).read_text(encoding="utf-8") + f"\nSee [[{t_neighbor['relPath'][:-3]}]].\n",
            encoding="utf-8",
        )

        non_git = self.root / "work-dir"
        non_git.mkdir()
        surf = wiki.surface_context(
            query="systemd timer wsl",
            cwd=str(non_git),
            vault_dir=str(self.vault),
            hops=1,
            max_chars=900,
        )
        self.assertEqual(surf["matches"][0]["relPath"], t_seed["relPath"])
        self.assertEqual([n["relPath"] for n in surf["neighbors"]], [t_neighbor["relPath"]])
        self.assertIn(t_seed["relPath"], surf["markdown"])
        self.assertIn(t_neighbor["relPath"], surf["markdown"])
        self.assertLessEqual(len(surf["markdown"]), 900)

        # Prompt-mode gating suppresses generic prompts
        generic = wiki.surface_context(
            query="fix the failing unit test",
            cwd=str(non_git),
            vault_dir=str(self.vault),
            prompt_mode=True,
        )
        self.assertEqual(generic["matches"], [])
        self.assertEqual(generic["markdown"], "")

    def test_antigravity_hooks_json_and_lifecycle_deduplication(self) -> None:
        # Validate plugin root hooks.json contract
        hooks_path = wiki.PLUGIN_ROOT / "hooks.json"
        self.assertTrue(hooks_path.is_file())
        hooks_cfg = json.loads(hooks_path.read_text(encoding="utf-8"))
        self.assertIn("wiki-context", hooks_cfg)
        self.assertIsInstance(hooks_cfg["wiki-context"]["SessionStart"], list)
        self.assertIsInstance(hooks_cfg["wiki-context"]["PreInvocation"], list)
        self.assertIn("scripts/hook.py", hooks_cfg["wiki-context"]["SessionStart"][0]["command"])

        # Build test vault with a project + hub-linked topic + separate unlinked topic
        git_check = wiki.run_git(["--version"], self.root)
        if not git_check["available"]:
            self.skipTest("git not available in test environment")

        repo = self.root / "demo-repo"
        repo.mkdir()
        run_git_ok(["init", "-b", "main"], repo)
        run_git_ok(["config", "user.name", "Test"], repo)
        run_git_ok(["config", "user.email", "test@local"], repo)
        (repo / "README.md").write_text("demo\n", encoding="utf-8")
        run_git_ok(["add", "README.md"], repo)
        run_git_ok(["commit", "-m", "init"], repo)

        wiki.init_vault(vault_dir=str(self.vault))
        hub = wiki.create_note(
            "project",
            vault_dir=str(self.vault),
            slug="demo-repo",
            title="Demo Repo",
            repo=str(repo),
            summary="Demo project hub.",
        )
        t_hub = wiki.create_note(
            "topic",
            vault_dir=str(self.vault),
            title="Git Worktree Canonical Identity",
            domain="git",
            summary="Use git-common-dir for worktrees.",
        )
        t_other = wiki.create_note(
            "topic",
            vault_dir=str(self.vault),
            title="Bubblewrap Offline Sandbox",
            domain="ai-agents",
            summary="Isolate local agents with bwrap unshare-all.",
        )
        # Add extra unrelated topics so IDF is realistic
        for i in range(4):
            wiki.create_note(
                "topic",
                vault_dir=str(self.vault),
                title=f"Filler Topic {i}",
                domain="misc",
                summary=f"Unrelated filler note number {i}.",
            )
        Path(hub["path"]).write_text(
            Path(hub["path"]).read_text(encoding="utf-8") + f"\n- [[{t_hub['relPath'][:-3]}]]\n",
            encoding="utf-8",
        )

        state_dir = self.root / "hook-state"
        conv_id = "conv-test-001"

        # 1. SessionStart injects hub + hub-linked topic once
        r1 = hook.handle_hook_event(
            {"hookEventName": "SessionStart", "conversationId": conv_id, "cwd": str(repo)},
            state_dir=state_dir,
            vault_dir=str(self.vault),
        )
        self.assertIn("injectSteps", r1)
        msg1 = r1["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn(hub["relPath"], msg1)
        self.assertIn(t_hub["relPath"], msg1)

        # Repeated SessionStart for same conversation is a no-op
        r1_dup = hook.handle_hook_event(
            {"hookEventName": "SessionStart", "conversationId": conv_id, "cwd": str(repo)},
            state_dir=state_dir,
            vault_dir=str(self.vault),
        )
        self.assertEqual(r1_dup, {})

        # 2. PreInvocation matching already-seen topic is deduplicated
        r2 = hook.handle_hook_event(
            {
                "hookEventName": "PreInvocation",
                "conversationId": conv_id,
                "cwd": str(repo),
                "lastUserInput": "how does git worktree canonical identity work?",
            },
            state_dir=state_dir,
            vault_dir=str(self.vault),
        )
        self.assertEqual(r2, {})

        # 3. PreInvocation matching unseen topic surfaces it once
        r3 = hook.handle_hook_event(
            {
                "hookEventName": "PreInvocation",
                "conversationId": conv_id,
                "cwd": str(repo),
                "lastUserInput": "help me configure bubblewrap offline sandbox",
            },
            state_dir=state_dir,
            vault_dir=str(self.vault),
        )
        self.assertIn("injectSteps", r3)
        self.assertIn(t_other["relPath"], r3["injectSteps"][0]["systemMessage"]["systemMessage"])

        # Same prompt again (e.g. tool follow-up invocation) returns {}
        r3_same = hook.handle_hook_event(
            {
                "hookEventName": "PreInvocation",
                "conversationId": conv_id,
                "cwd": str(repo),
                "lastUserInput": "help me configure bubblewrap offline sandbox",
            },
            state_dir=state_dir,
            vault_dir=str(self.vault),
        )
        self.assertEqual(r3_same, {})

        # Rephrased prompt for the same already-seen topic also returns {}
        r3_rephrased = hook.handle_hook_event(
            {
                "hookEventName": "PreInvocation",
                "conversationId": conv_id,
                "cwd": str(repo),
                "lastUserInput": "bubblewrap bwrap unshare-all sandbox details",
            },
            state_dir=state_dir,
            vault_dir=str(self.vault),
        )
        self.assertEqual(r3_rephrased, {})

        # Explicit /wiki slash command and generic prompts return {}
        r_slash = hook.handle_hook_event(
            {
                "hookEventName": "PreInvocation",
                "conversationId": "conv-test-002",
                "cwd": str(repo),
                "lastUserInput": "/wiki:wiki-query bubblewrap sandbox",
            },
            state_dir=state_dir,
            vault_dir=str(self.vault),
        )
        self.assertEqual(r_slash, {})

        # Disabling hooks via config suppresses injection
        self.cfg_path.write_text(json.dumps({"vaultDir": str(self.vault), "hooks": {"enabled": False}}), encoding="utf-8")
        r_off = hook.handle_hook_event(
            {"hookEventName": "SessionStart", "conversationId": "conv-test-003", "cwd": str(repo)},
            state_dir=state_dir,
            vault_dir=str(self.vault),
        )
        self.assertEqual(r_off, {})

        # Subprocess safety: malformed stdin exits 0 with {}
        proc = subprocess.run(
            [sys.executable, str(wiki.PLUGIN_ROOT / "scripts" / "hook.py")],
            input="not valid json",
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(json.loads(proc.stdout), {})

    def test_global_config_path_primary_and_legacy_fallback(self) -> None:
        fake_home = self.root / "fake-home"
        fake_home.mkdir()
        proj_dir = fake_home / "dev" / "sample-proj"
        proj_dir.mkdir(parents=True)

        old_home = os.environ.get("HOME")
        old_xdg = os.environ.get("XDG_CONFIG_HOME")
        old_wcfg = os.environ.get("WIKI_CONFIG")
        try:
            os.environ["HOME"] = str(fake_home)
            os.environ.pop("XDG_CONFIG_HOME", None)
            os.environ.pop("WIKI_CONFIG", None)

            primary = fake_home / ".agents" / "wiki.json"
            legacy = fake_home / ".config" / "wiki" / "config.json"

            # Neither exists: defaults to ~/.agents/wiki.json
            self.assertEqual(wiki.get_config_path(), primary)

            # Legacy only: falls back to ~/.config/wiki/config.json
            legacy_vault = self.root / "legacy-vault"
            legacy.parent.mkdir(parents=True, exist_ok=True)
            legacy.write_text(json.dumps({"vaultDir": str(legacy_vault)}), encoding="utf-8")
            self.assertEqual(wiki.get_config_path(), legacy)
            eff_legacy = wiki.resolve_effective_config(cwd=proj_dir)
            self.assertEqual(eff_legacy["wikiDir"], legacy_vault.resolve())
            self.assertEqual(eff_legacy["wikiDirSource"], "global-config")
            self.assertFalse(eff_legacy["isOverridden"])

            # Primary exists: ~/.agents/wiki.json wins AND is never mistaken for a project-local config
            primary_vault = self.root / "primary-vault"
            primary.parent.mkdir(parents=True, exist_ok=True)
            primary.write_text(json.dumps({"vaultDir": str(primary_vault), "autoCommit": True}), encoding="utf-8")
            self.assertEqual(wiki.get_config_path(), primary)
            eff_primary = wiki.resolve_effective_config(cwd=proj_dir)
            self.assertEqual(eff_primary["wikiDir"], primary_vault.resolve())
            self.assertEqual(eff_primary["wikiDirSource"], "global-config")
            self.assertFalse(eff_primary["isOverridden"])
            self.assertIsNone(eff_primary["projectConfigPath"])
            self.assertTrue(eff_primary["autoCommit"])
        finally:
            if old_home is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = old_home
            if old_xdg is None:
                os.environ.pop("XDG_CONFIG_HOME", None)
            else:
                os.environ["XDG_CONFIG_HOME"] = old_xdg
            if old_wcfg is None:
                os.environ.pop("WIKI_CONFIG", None)
            else:
                os.environ["WIKI_CONFIG"] = old_wcfg

    def test_project_wiki_root_overrides_precedence_and_worktrees(self) -> None:
        git_check = wiki.run_git(["--version"], self.root)
        if not git_check["available"]:
            self.skipTest("git not available in test environment")

        global_vault = self.root / "global-vault"
        work_vault = self.root / "work-vault"
        client_vault = self.root / "client-vault"

        work_root = self.root / "work"
        client_repo = work_root / "client-a"
        client_sub = client_repo / "services" / "api"
        client_sub.mkdir(parents=True)
        other_work = work_root / "client-b"
        other_work.mkdir(parents=True)
        sibling_non_match = self.root / "work-other"
        sibling_non_match.mkdir(parents=True)

        # Initialize client-a as a git repo + linked worktree outside work_root
        run_git_ok(["init", "-b", "main"], client_repo)
        run_git_ok(["config", "user.name", "Test"], client_repo)
        run_git_ok(["config", "user.email", "test@local"], client_repo)
        (client_repo / "README.md").write_text("client-a\n", encoding="utf-8")
        run_git_ok(["add", "README.md"], client_repo)
        run_git_ok(["commit", "-m", "init"], client_repo)
        client_wt = self.root / "wt-client-a"
        run_git_ok(["worktree", "add", "-b", "feat/override", str(client_wt)], client_repo)

        self.cfg_path.write_text(
            json.dumps(
                {
                    "vaultDir": str(global_vault),
                    "compactThreshold": 5,
                    "autoCommit": True,
                    "hooks": {"enabled": True, "maxItems": 4, "minScore": 4.5},
                    "overrides": {
                        str(work_root): str(work_vault),
                        str(client_repo): {
                            "vaultDir": str(client_vault),
                            "autoCommit": False,
                            "compactThreshold": 2,
                            "hooks": {"maxItems": 7},
                        },
                    },
                }
            ),
            encoding="utf-8",
        )

        # 1. Sibling dir with similar string prefix must NOT match work_root
        eff_sib = wiki.resolve_effective_config(cwd=sibling_non_match)
        self.assertEqual(eff_sib["wikiDir"], global_vault.resolve())
        self.assertEqual(eff_sib["wikiDirSource"], "global-config")
        self.assertFalse(eff_sib["isOverridden"])

        # 2. String shorthand override matches other_work
        eff_other = wiki.resolve_effective_config(cwd=other_work)
        self.assertEqual(eff_other["wikiDir"], work_vault.resolve())
        self.assertEqual(eff_other["wikiDirSource"], "global-override")
        self.assertTrue(eff_other["isOverridden"])
        self.assertTrue(eff_other["autoCommit"])  # inherited from global

        # 3. More specific override wins for client_sub, inheriting omitted hook fields
        eff_client = wiki.resolve_effective_config(cwd=client_sub)
        self.assertEqual(eff_client["wikiDir"], client_vault.resolve())
        self.assertEqual(eff_client["wikiDirSource"], "global-override")
        self.assertFalse(eff_client["autoCommit"])
        self.assertEqual(eff_client["compactThreshold"], 2)
        self.assertEqual(eff_client["hooks"]["maxItems"], 7)
        self.assertEqual(eff_client["hooks"]["minScore"], 4.5)

        # 4. Linked worktree outside work_root inherits canonical repo's global override
        eff_wt = wiki.resolve_effective_config(cwd=client_wt)
        self.assertEqual(eff_wt["wikiDir"], client_vault.resolve())
        self.assertEqual(eff_wt["wikiDirSource"], "global-override")
        self.assertFalse(eff_wt["autoCommit"])
        self.assertEqual(eff_wt["compactThreshold"], 2)

        # 5. Repo-local .agents/wiki.json overrides global overrides with relative vaultDir
        local_cfg = client_repo / ".agents" / "wiki.json"
        local_cfg.parent.mkdir(parents=True, exist_ok=True)
        local_cfg.write_text(
            json.dumps(
                {
                    "vaultDir": "./docs/wiki",
                    "compactThreshold": 3,
                    "hooks": {"preInvocation": False},
                }
            ),
            encoding="utf-8",
        )
        expected_local_vault = (client_repo / "docs" / "wiki").resolve()
        eff_local = wiki.resolve_effective_config(cwd=client_sub)
        self.assertEqual(eff_local["wikiDir"], expected_local_vault)
        self.assertEqual(eff_local["wikiDirSource"], "project-config")
        self.assertTrue(eff_local["isOverridden"])
        self.assertEqual(eff_local["projectConfigPath"], local_cfg.resolve())
        self.assertEqual(eff_local["compactThreshold"], 3)
        self.assertFalse(eff_local["autoCommit"])  # inherited from global override layer
        self.assertEqual(eff_local["hooks"]["maxItems"], 7)  # inherited from global override layer
        self.assertFalse(eff_local["hooks"]["preInvocation"])

        # Linked worktree also inherits untracked .agents/wiki.json from canonical repo root
        eff_wt_local = wiki.resolve_effective_config(cwd=client_wt)
        self.assertEqual(eff_wt_local["wikiDir"], expected_local_vault)
        self.assertEqual(eff_wt_local["wikiDirSource"], "project-config")
        self.assertEqual(eff_wt_local["projectConfigPath"], local_cfg.resolve())

        # 6. WIKI_DIR env var and explicit --vault outrank project config
        os.environ["WIKI_DIR"] = str(self.root / "env-vault")
        try:
            eff_env = wiki.resolve_effective_config(cwd=client_sub)
            self.assertEqual(eff_env["wikiDir"], (self.root / "env-vault").resolve())
            self.assertEqual(eff_env["wikiDirSource"], "env")
            self.assertFalse(eff_env["isOverridden"])

            eff_cli = wiki.resolve_effective_config(explicit_vault=str(self.root / "cli-vault"), cwd=client_sub)
            self.assertEqual(eff_cli["wikiDir"], (self.root / "cli-vault").resolve())
            self.assertEqual(eff_cli["wikiDirSource"], "cli")
        finally:
            os.environ.pop("WIKI_DIR", None)

    def test_independent_project_wiki_cli_isolation_and_hooks(self) -> None:
        git_check = wiki.run_git(["--version"], self.root)
        if not git_check["available"]:
            self.skipTest("git not available in test environment")

        script = str(Path(__file__).resolve().parent / "wiki.py")
        main_vault = self.root / "main-vault"
        indep_vault = self.root / "indep-vault"

        repo_main = self.root / "repo-main"
        repo_indep = self.root / "repo-indep"
        for r in (repo_main, repo_indep):
            r.mkdir()
            run_git_ok(["init", "-b", "main"], r)
            run_git_ok(["config", "user.name", "Test"], r)
            run_git_ok(["config", "user.email", "test@local"], r)
            (r / "README.md").write_text(f"{r.name}\n", encoding="utf-8")
            run_git_ok(["add", "README.md"], r)
            run_git_ok(["commit", "-m", "init"], r)

        # Global config points to main_vault with autoCommit: true
        self.cfg_path.write_text(
            json.dumps({"vaultDir": str(main_vault), "autoCommit": True, "compactThreshold": 5}),
            encoding="utf-8",
        )
        # repo_indep has its own independent wiki with autoCommit: false and compactThreshold: 2
        indep_cfg = repo_indep / ".agents" / "wiki.json"
        indep_cfg.parent.mkdir(parents=True, exist_ok=True)
        indep_cfg.write_text(
            json.dumps(
                {
                    "vaultDir": str(indep_vault),
                    "autoCommit": False,
                    "compactThreshold": 2,
                }
            ),
            encoding="utf-8",
        )

        def run_cli(*args: str, cwd: Path | None = None) -> dict:
            proc = subprocess.run(
                [sys.executable, script, *args],
                cwd=str(cwd or self.root),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=f"CLI failed ({args}): {proc.stderr}")
            return json.loads(proc.stdout)

        # Initialize both vaults independently via --cwd
        run_cli("init", "--git", "--cwd", str(repo_main))
        run_cli("init", "--git", "--cwd", str(repo_indep))

        # Info reflects overridden vault and settings
        info_indep = run_cli("info", "--cwd", str(repo_indep))
        self.assertEqual(Path(info_indep["wikiDir"]), indep_vault.resolve())
        self.assertEqual(info_indep["wikiDirSource"], "project-config")
        self.assertTrue(info_indep["isOverridden"])
        self.assertFalse(info_indep["autoCommit"])
        self.assertEqual(info_indep["compactThreshold"], 2)

        # Create notes in each project via --cwd; vaults stay completely isolated
        run_cli("new", "project", "--slug", "repo-main", "--title", "Repo Main", "--repo", str(repo_main), "--cwd", str(repo_main))
        run_cli("new", "topic", "--title", "Global Shared Topic", "--summary", "Only in main vault.", "--cwd", str(repo_main))

        run_cli("new", "project", "--slug", "repo-indep", "--title", "Repo Indep", "--repo", str(repo_indep), "--cwd", str(repo_indep))
        s1 = run_cli("new", "session", "--project", "repo-indep", "--title", "s1", "--cwd", str(repo_indep))
        run_cli("new", "session", "--project", "repo-indep", "--title", "s2", "--cwd", str(repo_indep))
        run_cli("new", "topic", "--title", "Quantum Flux Capacitor", "--summary", "Exclusive to independent wiki.", "--cwd", str(repo_indep))
        run_cli("index", "--cwd", str(repo_indep))

        # Main vault has zero knowledge of repo-indep; indep vault has zero knowledge of repo-main
        self.assertEqual(run_cli("search", "Quantum Flux", "--cwd", str(repo_main))["count"], 0)
        self.assertEqual(run_cli("search", "Quantum Flux", "--cwd", str(repo_indep))["count"], 1)
        self.assertEqual(run_cli("search", "Global Shared", "--cwd", str(repo_indep))["count"], 0)

        # Context honors compactThreshold=2 from override
        ctx_indep = run_cli("context", "--cwd", str(repo_indep))
        self.assertEqual(Path(ctx_indep["wikiDir"]), indep_vault.resolve())
        self.assertTrue(ctx_indep["isOverridden"])
        self.assertEqual(ctx_indep["compactThreshold"], 2)
        self.assertTrue(ctx_indep["compactionRecommended"])

        # Commit honors per-override autoCommit=false even though global autoCommit=true
        commit_res = run_cli("commit", "--files", s1["relPath"], "-m", "chore: test", "--cwd", str(repo_indep))
        self.assertFalse(commit_res["committed"])
        self.assertEqual(commit_res["reason"], "auto-commit-disabled")

        # Hooks resolve overridden vault from payload["cwd"] (no explicit vault_dir passed!)
        state_dir = self.root / "hook-override-state"
        r_main = hook.handle_hook_event(
            {"hookEventName": "SessionStart", "conversationId": "conv-shared", "cwd": str(repo_main)},
            state_dir=state_dir,
        )
        r_indep = hook.handle_hook_event(
            {"hookEventName": "SessionStart", "conversationId": "conv-shared", "cwd": str(repo_indep)},
            state_dir=state_dir,
        )
        self.assertIn(str(main_vault.resolve()), r_main["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertIn("repo-main", r_main["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertIn(str(indep_vault.resolve()), r_indep["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertIn("repo-indep", r_indep["injectSteps"][0]["systemMessage"]["systemMessage"])

        # Per-override hooks.enabled=false disables hooks ONLY for repo_indep
        indep_cfg.write_text(
            json.dumps({"vaultDir": str(indep_vault), "hooks": {"enabled": False}}),
            encoding="utf-8",
        )
        r_indep_off = hook.handle_hook_event(
            {"hookEventName": "SessionStart", "conversationId": "conv-off-check", "cwd": str(repo_indep)},
            state_dir=state_dir,
        )
        r_main_on = hook.handle_hook_event(
            {"hookEventName": "SessionStart", "conversationId": "conv-off-check", "cwd": str(repo_main)},
            state_dir=state_dir,
        )
        self.assertEqual(r_indep_off, {})
        self.assertIn("injectSteps", r_main_on)

    def test_global_flags_accepted_before_and_after_subcommand(self) -> None:
        parser = wiki.build_parser()

        # Pre-subcommand flags (e.g., wiki.py --cwd /x info, wiki.py --vault /v context)
        a_pre_cwd = parser.parse_args(["--cwd", "/tmp/proj", "context", "--query", "foo"])
        self.assertEqual(a_pre_cwd.command, "context")
        self.assertEqual(a_pre_cwd.cwd, "/tmp/proj")
        self.assertIsNone(a_pre_cwd.vault)
        self.assertEqual(a_pre_cwd.query, "foo")

        a_pre_vault = parser.parse_args(["--vault", "/tmp/my-vault", "--json", "info"])
        self.assertEqual(a_pre_vault.command, "info")
        self.assertEqual(a_pre_vault.vault, "/tmp/my-vault")
        self.assertTrue(a_pre_vault.json)

        # Post-subcommand flags still work identically
        a_post = parser.parse_args(["info", "--cwd", "/tmp/proj", "--vault", "/tmp/v", "--json"])
        self.assertEqual(a_post.cwd, "/tmp/proj")
        self.assertEqual(a_post.vault, "/tmp/v")
        self.assertTrue(a_post.json)

        # Post-subcommand overrides pre-subcommand if both are supplied
        a_both = parser.parse_args(["--cwd", "/tmp/first", "info", "--cwd", "/tmp/second"])
        self.assertEqual(a_both.cwd, "/tmp/second")

        # Defaults preserved when omitted
        a_none = parser.parse_args(["info"])
        self.assertIsNone(a_none.cwd)
        self.assertIsNone(a_none.vault)
        self.assertFalse(a_none.json)

    def test_new_note_accepts_tags_comma_and_repeatable(self) -> None:
        vault = self.root / "vault-tags"
        wiki.init_vault(vault_dir=str(vault))

        # Comma-separated --tags via CLI main() (preserving canonical 'topic' tag & deduplicating)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = wiki.main(
                [
                    "new",
                    "topic",
                    "--vault",
                    str(vault),
                    "--title",
                    "Headless Godot Capture",
                    "--domain",
                    "game-dev",
                    "--summary",
                    "Xvfb capture recipe.",
                    "--tags",
                    "topic, godot, xvfb, capture, GODOT",
                ]
            )
        self.assertEqual(rc, 0)
        created = json.loads(buf.getvalue())
        raw = Path(created["path"]).read_text(encoding="utf-8")
        has_fm, data, _ = wiki.parse_frontmatter(raw)
        self.assertTrue(has_fm)
        self.assertEqual(data["tags"], ["topic", "godot", "xvfb", "capture"])

        # Repeatable --tag + mixed --tags on another note type (work)
        wiki.create_note("project", vault_dir=str(vault), slug="demo", title="Demo")
        buf2 = io.StringIO()
        with contextlib.redirect_stdout(buf2):
            rc2 = wiki.main(
                [
                    "new",
                    "work",
                    "--vault",
                    str(vault),
                    "--project",
                    "demo",
                    "--title",
                    "Capture Work",
                    "--tag",
                    "capture",
                    "--tags",
                    "unity, 2d-compositing",
                ]
            )
        self.assertEqual(rc2, 0)
        created_work = json.loads(buf2.getvalue())
        _, work_data, _ = wiki.parse_frontmatter(Path(created_work["path"]).read_text(encoding="utf-8"))
        self.assertEqual(work_data["tags"], ["work", "capture", "unity", "2d-compositing"])

        # Omitting --tag/--tags preserves template default unchanged
        plain = wiki.create_note("topic", vault_dir=str(vault), title="Plain Topic")
        _, plain_data, _ = wiki.parse_frontmatter(Path(plain["path"]).read_text(encoding="utf-8"))
        self.assertEqual(plain_data["tags"], ["topic"])


if __name__ == "__main__":
    unittest.main()
