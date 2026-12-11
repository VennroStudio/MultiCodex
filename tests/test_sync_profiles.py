import contextlib
import io
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import migrate_local_projects as migration
import sync_profiles as transfer


STATE_SCHEMA = """
CREATE TABLE projects(
    id TEXT PRIMARY KEY, name TEXT, metadata TEXT, position INTEGER,
    created_at_ms INTEGER, updated_at_ms INTEGER
);
CREATE TABLE project_roots(
    project_id TEXT REFERENCES projects(id) ON DELETE CASCADE, position INTEGER, path TEXT,
    PRIMARY KEY(project_id, position)
);
CREATE TABLE threads(
    id TEXT PRIMARY KEY, name TEXT, title TEXT, cwd TEXT, source TEXT,
    thread_source TEXT, project_id TEXT REFERENCES projects(id),
    attached_thread_parent_id TEXT, archived INTEGER, rollout_path TEXT,
    updated_at INTEGER
);
CREATE TABLE thread_spawn_edges(parent_thread_id TEXT, child_thread_id TEXT PRIMARY KEY, status TEXT);
"""

HISTORY_SCHEMA = """
CREATE TABLE _sqlx_migrations(version INTEGER PRIMARY KEY);
CREATE TABLE thread_items(thread_id TEXT, item_id TEXT, item_json TEXT, PRIMARY KEY(thread_id, item_id));
"""


class TransferTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.source = self.fixture(root / "source")
        self.target = self.fixture(root / "target")

    @staticmethod
    def fixture(home):
        home.mkdir()
        (home / "sessions").mkdir()
        (home / "auth.json").write_text(home.name)
        (home / transfer.STATE_FILE).write_text("{}")
        with sqlite3.connect(home / "state_5.sqlite") as db:
            db.executescript(STATE_SCHEMA)
        with sqlite3.connect(home / "thread_history_1.sqlite") as db:
            db.executescript(HISTORY_SCHEMA)
        with sqlite3.connect(home / transfer.SETTINGS_DB) as db:
            db.execute("CREATE TABLE settings(scope TEXT,key TEXT,value TEXT,PRIMARY KEY(scope,key))")
        return home

    @staticmethod
    def project(home, name, pid=None):
        pid = pid or str(uuid.uuid4())
        with sqlite3.connect(home / "state_5.sqlite") as db:
            db.execute("INSERT INTO projects VALUES (?,?,'{}',0,1,1)", (pid, name))
            db.execute("INSERT INTO project_roots VALUES (?,0,?)", (pid, f"/workspace/{name}"))
        return pid

    @staticmethod
    def settings(home, **values):
        with sqlite3.connect(home / transfer.SETTINGS_DB) as db:
            db.executemany("INSERT INTO settings VALUES ('global',?,?)",
                           ((key, json.dumps(value)) for key, value in values.items()))

    @staticmethod
    def chat(home, title, *, tid=None, project=None, parent=None, base=None, compressed=False):
        tid = tid or str(uuid.uuid4())
        path = home / "sessions" / f"rollout-2026-12-11T00-00-00-{tid}.jsonl"
        header = {"type": "session_meta", "payload": {"id": tid, "history_base": {"thread_id": base} if base else None}}
        data = (json.dumps(header) + "\n" + json.dumps({"type": "fixture", "title": title}) + "\n").encode()
        if compressed:
            with path.with_suffix(".jsonl.zst").open("wb") as stream:
                subprocess.run(["zstd", "-c"], input=data, stdout=stream, check=True)
        else:
            path.write_bytes(data)
        with sqlite3.connect(home / "state_5.sqlite") as db:
            db.execute("INSERT INTO threads VALUES (?,?,?,?,?,?,?,?,?,?,1)", (
                tid, title, title, "/workspace/" + title, '{"subagent":"test"}' if parent else "vscode",
                "subagent" if parent else "user", project, None, 0, str(path),
            ))
            if parent:
                db.execute("INSERT INTO thread_spawn_edges VALUES (?,?,'active')", (parent, tid))
        with sqlite3.connect(home / "thread_history_1.sqlite") as db:
            db.execute("INSERT INTO thread_items VALUES (?,1,?)", (tid, title))
        index = home / "session_index.jsonl"
        with index.open("a") as stream:
            stream.write(json.dumps({"id": tid, "thread_name": title}) + "\n")
        return tid, path

    @staticmethod
    def continue_chat(home, tid, path, message, item_id=2):
        with path.open("ab") as stream:
            stream.write((json.dumps({"type": "fixture", "title": message}) + "\n").encode())
        with sqlite3.connect(home / "thread_history_1.sqlite") as db:
            db.execute("INSERT INTO thread_items VALUES (?,?,?)", (tid, item_id, message))
        with sqlite3.connect(home / "state_5.sqlite") as db:
            db.execute("UPDATE threads SET updated_at=? WHERE id=?", (item_id, tid))

    def sync(self, chat=None, apply=True, reverse=False):
        source, target = (self.target, self.source) if reverse else (self.source, self.target)
        with patch.object(transfer, "require_closed"), contextlib.redirect_stdout(io.StringIO()):
            transfer.sync(transfer.Profile(source), transfer.Profile(target), chat, apply)

    def test_legacy_migration_uses_sqlite_desktop_settings(self):
        project = self.project(self.source, "Current")
        linked, _ = self.chat(self.source, "Linked")
        retained, _ = self.chat(self.source, "Unassigned")
        alias = "legacy-current"
        self.settings(self.source, **{
            "local-projects": {alias: {"id": alias, "name": "Current", "rootPaths": ["/workspace/Current"]}},
            transfer.PROJECT_ID_MAP: {f"local:{self.source}": {alias: project}},
            "thread-project-assignments": {linked: {"projectId": alias, "projectKind": "local"}},
        })
        self.settings(self.target, **{"local-projects": {}, "desktop-preference": "keep"})
        for home in (self.source, self.target):
            (home / "auth.json").write_text(json.dumps({"tokens": {"account_id": home.name}}))
        (self.source / "archived_sessions").mkdir()
        (self.target / "sessions").rmdir()
        for name in ("sessions", "archived_sessions", "state_5.sqlite", "thread_history_1.sqlite"):
            path = self.target / name
            path.unlink(missing_ok=True)
            path.symlink_to(self.source / name)
        with sqlite3.connect(self.source / "state_5.sqlite") as db:
            db.executescript("""
                ALTER TABLE threads ADD COLUMN creator_account_id TEXT;
                ALTER TABLE threads ADD COLUMN thread_section_id TEXT;
                CREATE TABLE thread_sections (id TEXT);
                CREATE TABLE project_idempotency_keys (key TEXT);
                CREATE TABLE remote_control_enrollments (id TEXT);
                CREATE TABLE external_agent_config_imports (id TEXT);
                CREATE TABLE rollout_migration_skipped_rollouts (id TEXT);
                CREATE TABLE rollout_migration_state (id TEXT);
            """)
            for table, column in migration.STATE_THREAD_TABLES.items():
                db.execute(f"CREATE TABLE {table} ({column} TEXT)")
            db.execute("INSERT INTO project_roots VALUES (?,1,'/workspace/Detached')", (project,))
        with sqlite3.connect(self.source / "thread_history_1.sqlite") as db:
            for table in set(transfer.HISTORY_TABLES) - {"thread_items"}:
                db.execute(f"CREATE TABLE {table} (thread_id TEXT)")
        databases = [migration.shared_database(self.source, self.target, family)
                     for family in ("state", "thread_history")]
        states = [migration.migration_settings(home) for home in (self.source, self.target)]
        detach_root = "/workspace/Detached"
        with patch.object(migration, "require_closed"), contextlib.redirect_stdout(io.StringIO()):
            plan = migration.build_plan(self.source, self.target, databases[0], states, detach_root)
            migration.apply_plan(self.source, self.target, states, databases, plan, detach_root)
        source, target = map(transfer.Profile, (self.source, self.target))
        self.assertEqual(set(source.threads), {retained})
        self.assertEqual(source.projects, {})
        self.assertEqual(set(target.threads), {linked})
        self.assertEqual(target.members, {linked: project})
        self.assertEqual(target.projects[project][2], ["/workspace/Current"])
        self.assertEqual(target.settings["desktop-preference"], "keep")
        self.assertEqual(migration.account_id(self.source), "source")
        self.assertEqual(migration.account_id(self.target), "target")

    def test_project_sync_copies_visible_projects_and_excludes_projectless(self):
        project = self.project(self.source, "Current")
        self.project(self.source, "Hidden")
        local_id = "legacy-current"
        self.settings(self.source, **{
            "local-projects": {local_id: {"id": local_id, "name": "Current", "rootPaths": ["/workspace/Current"]}},
            transfer.PROJECT_ID_MAP: {f"local:{self.source}": {local_id: project}},
        })
        existing_project = self.project(self.target, "Keep")
        linked, _ = self.chat(self.source, "Linked", project=project)
        child, _ = self.chat(self.source, "Child", parent=linked)
        continued, _ = self.chat(self.source, "Prior copy", project=project)
        _, target_rollout = self.chat(self.target, "Prior copy", tid=continued)
        self.continue_chat(self.target, continued, target_rollout, "Continued in target")
        excluded, _ = self.chat(self.source, "Unassigned")
        before = target_rollout.read_bytes()

        self.sync(apply=False)
        self.assertNotIn(linked, transfer.Profile(self.target).threads)
        self.sync()
        self.sync()

        target = transfer.Profile(self.target)
        self.assertEqual(set(target.projects), {existing_project, project})
        self.assertEqual(set(target.threads), {linked, child, continued})
        self.assertEqual(target.members, {linked: project, continued: project})
        self.assertEqual(target.parents[child], linked)
        self.assertEqual(target_rollout.read_bytes(), before)
        self.assertEqual((self.target / "auth.json").read_text(), "target")
        self.assertIn(excluded, transfer.Profile(self.source).projectless())
        history = transfer.query(self.target / "thread_history_1.sqlite", "SELECT * FROM thread_items")
        self.assertEqual({row["item_json"] for row in history}, {
            "Linked", "Child", "Prior copy", "Continued in target",
        })

    def test_project_sync_updates_a_chat_and_its_existing_child(self):
        project = self.project(self.source, "Current")
        selected, source_file = self.chat(self.source, "Project chat", project=project)
        child, child_file = self.chat(self.source, "Child", parent=selected)
        self.sync()
        self.continue_chat(self.source, selected, source_file, "Parent continued")
        self.continue_chat(self.source, child, child_file, "Child continued")
        self.sync()

        target = transfer.Profile(self.target)
        self.assertEqual(set(target.threads), {selected, child})
        self.assertEqual(target.members, {selected: project})
        self.assertEqual(target.parents[child], selected)
        for tid, path in ((selected, source_file), (child, child_file)):
            self.assertEqual(Path(target.threads[tid]["rollout_path"]).read_bytes(), path.read_bytes())

    def test_same_chat_can_continue_back_and_forth(self):
        selected, source_file = self.chat(self.source, "Chosen")
        original = source_file.read_bytes()
        self.sync(chat=selected)
        target_file = self.target / "sessions" / source_file.name
        self.continue_chat(self.target, selected, target_file, "Continued in target")
        self.sync(chat=selected, reverse=True)

        self.assertEqual(source_file.read_bytes(), target_file.read_bytes())
        self.assertEqual(len(backups := list(self.source.glob("multicodex-sync-*-backup"))), 1)
        self.assertEqual((backups[0] / "sessions" / source_file.name).read_bytes(), original)
        self.continue_chat(self.source, selected, source_file, "Continued in source", item_id=3)
        self.sync(chat=selected)
        self.assertEqual(source_file.read_bytes(), target_file.read_bytes())

        for home in (self.source, self.target):
            profile = transfer.Profile(home)
            self.assertEqual(set(profile.threads), {selected})
            self.assertEqual(profile.threads[selected]["updated_at"], 3)
            self.assertEqual((home / "auth.json").read_text(), home.name)
            history = transfer.query(home / "thread_history_1.sqlite", "SELECT item_json FROM thread_items ORDER BY item_id")
            self.assertEqual([row["item_json"] for row in history], [
                "Chosen", "Continued in target", "Continued in source",
            ])

    def test_different_continuations_keep_both_histories(self):
        selected, source_file = self.chat(self.source, "Chosen")
        self.sync(chat=selected)
        target_file = self.target / "sessions" / source_file.name
        self.continue_chat(self.source, selected, source_file, "Only in source")
        self.continue_chat(self.target, selected, target_file, "Only in target")
        original = source_file.read_bytes(), target_file.read_bytes()
        with self.assertRaisesRegex(ValueError, "разошлись"):
            self.sync(chat=selected)
        self.assertEqual((source_file.read_bytes(), target_file.read_bytes()), original)
        self.assertFalse((self.target / transfer.SYNC_MARKER).exists())

    def test_copy_one_projectless_chat_rebases_files_and_keeps_source(self):
        project = self.project(self.source, "Project")
        selected, source_file = self.chat(self.source, "Chosen")
        self.chat(self.source, "Other")
        linked, _ = self.chat(self.source, "Linked", project=project)

        self.sync(chat=selected)
        self.sync(chat=selected)
        with self.assertRaisesRegex(ValueError, "чат.*без проекта"):
            self.sync(chat=linked)

        target = transfer.Profile(self.target)
        self.assertEqual(set(target.projectless()), {selected})
        self.assertEqual(target.projects, {})
        target_file = Path(target.threads[selected]["rollout_path"])
        self.assertTrue(target_file.is_relative_to(self.target))
        self.assertFalse(target_file.samefile(source_file))
        self.assertEqual(target_file.read_bytes(), source_file.read_bytes())

    def test_failed_install_restores_destination(self):
        selected, source_file = self.chat(self.source, "Chosen")
        previous, target_file = self.chat(self.target, "Keep")
        self.sync(chat=selected)
        continued_file = self.target / "sessions" / source_file.name
        before = continued_file.read_bytes()
        self.continue_chat(self.source, selected, source_file, "New continuation")
        rename = Path.rename

        def fail_on_install(path, destination):
            if destination == self.target / "state_5.sqlite" and path.parent.name.startswith(
                "multicodex-sync-"
            ) and not path.parent.name.endswith("-backup"):
                raise OSError("fixture install failure")
            return rename(path, destination)

        with patch.object(Path, "rename", fail_on_install):
            with self.assertRaisesRegex(OSError, "fixture install failure"):
                self.sync(chat=selected)
        self.assertEqual(set(transfer.Profile(self.target).threads), {previous, selected})
        self.assertTrue(target_file.exists())
        self.assertEqual(continued_file.read_bytes(), before)
        history = transfer.query(self.target / "thread_history_1.sqlite",
                                 "SELECT item_json FROM thread_items WHERE thread_id=?", (selected,))
        self.assertEqual(history, [{"item_json": "Chosen"}])
        self.assertFalse((self.target / transfer.SYNC_MARKER).exists())

    @unittest.skipUnless(shutil.which("zstd"), "requires zstd")
    def test_continuation_can_update_a_compressed_rollout(self):
        selected, source_file = self.chat(self.source, "Chosen")
        self.sync(chat=selected)
        plain = self.target / "sessions" / source_file.name
        compressed = plain.with_suffix(".jsonl.zst")
        with compressed.open("wb") as stream:
            subprocess.run(["zstd", "-c", str(plain)], stdout=stream, check=True)
        plain.unlink()
        self.continue_chat(self.source, selected, source_file, "New continuation")
        self.sync(chat=selected)
        self.assertFalse(plain.exists())
        data = subprocess.check_output(["zstd", "-dc", str(compressed)])
        self.assertEqual(data, source_file.read_bytes())

    @unittest.skipUnless(shutil.which("zstd"), "requires zstd")
    def test_compressed_fork_requires_its_base_and_can_be_copied_afterwards(self):
        parent, _ = self.chat(self.source, "Original", compressed=True)
        branch, _ = self.chat(self.source, "Branch", base=parent, compressed=True)
        with self.assertRaisesRegex(ValueError, parent):
            self.sync(chat=branch)
        self.assertFalse(transfer.Profile(self.target).threads)
        self.sync(chat=parent)
        self.sync(chat=branch)
        target = transfer.Profile(self.target)
        self.assertEqual(set(target.projectless()), {parent, branch})
        p = Path(target.threads[branch]["rollout_path"])
        self.assertTrue(p.with_suffix(".jsonl.zst").is_file())


if __name__ == "__main__":
    unittest.main()
