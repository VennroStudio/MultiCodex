#!/usr/bin/env python3
"""Split the data left by MultiCodex's previous shared-history setup."""

import argparse
from contextlib import closing
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import tempfile

from accounts import load_accounts, path_value, require_closed
from sync_projects import PROJECT_ID_MAP, STATE_FILE


ROLLOUT_DIRS = ("sessions", "archived_sessions")
ROLLOUT_ID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
SETTINGS_DB = ".codex-global-state.sqlite"
COMPRESSED_ROLLOUT = re.compile(rf"rollout-.+-({ROLLOUT_ID})(?:_{ROLLOUT_ID})?\.jsonl\.zst")
PROJECT_SETTINGS = {
    "local-projects", "project-order", "project-appearances", "pinned-project-ids",
}
PROJECT_CACHE = {
    "active-workspace-roots", "electron-saved-workspace-roots", "selected-project",
    "app-server-projects-migration-by-host", "sidebar-project-thread-orders",
}
THREAD_SETTINGS = {
    "thread-project-membership-host-ids", "thread-projectless-output-directories",
    "thread-workspace-root-hints", "thread-writable-roots", "pinned-thread-ids",
    "projectless-thread-ids", "queued-follow-ups",
}
SHARED_PATHS = {
    *ROLLOUT_DIRS, "attachments", "session_index.jsonl", "history.jsonl",
    "shell_snapshots", "generated_images", "worktrees",
}
STATE_THREAD_TABLES = {
    "guardian_review_feedback": "thread_id",
    "session_model_ids": "session_id",
    "thread_attachments": "thread_id",
    "thread_dynamic_tools": "thread_id",
    "thread_read_receipts": "thread_id",
}


def read_db(path):
    return closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True))


def sqlite_settings(path):
    with read_db(path) as db:
        return {key: json.loads(value)
                for key, value in db.execute("SELECT key,value FROM settings WHERE scope='global'")}


def migration_settings(home):
    database = home / SETTINGS_DB
    if database.is_symlink() or database.is_file() and database.stat().st_nlink != 1:
        raise ValueError(f"Файл настроек рабочего стола должен быть отдельным: {database}")
    path = home / STATE_FILE
    legacy = json.loads(path.read_bytes()) if path.is_file() else {}
    return {**legacy, **sqlite_settings(database)} if database.is_file() else legacy


def shared_database(main, personal, family):
    pattern = re.compile(rf"{family}_[0-9]+\.sqlite")
    databases = [sorted(p for p in home.iterdir() if pattern.fullmatch(p.name))
                 for home in (main, personal)]
    if any(len(paths) != 1 for paths in databases):
        raise ValueError(f"Ожидалась одна база {family} в каждом профиле.")
    source, target = (paths[0] for paths in databases)
    if source.is_symlink() or source.name != target.name or not target.is_symlink() or not source.samefile(target):
        raise ValueError(f"Профили не используют ожидаемую общую базу {family}.")
    for suffix in ("-wal", "-shm"):
        sidecar = target.with_name(target.name + suffix)
        if os.path.lexists(sidecar) and (
            not sidecar.is_symlink() or sidecar.resolve() != source.with_name(source.name + suffix)
        ):
            raise ValueError(f"Найден отдельный журнал базы {family}.")
    return source


def account_id(home):
    value = json.loads((home / "auth.json").read_bytes()).get("tokens", {}).get("account_id")
    if not value:
        raise ValueError(f"Не найден ID авторизованного аккаунта в {home}.")
    return value


def rollout_relative(path, homes):
    for home in homes:
        if path.is_relative_to(home):
            relative = path.relative_to(home)
            if len(relative.parts) > 1 and relative.parts[0] in ROLLOUT_DIRS:
                return relative
    raise ValueError("Найден журнал чата вне каталогов сессий обоих профилей.")


def build_plan(main, personal, database, states, detach_root):
    main_id, personal_id = (account_id(home) for home in (main, personal))
    if main_id == personal_id:
        raise ValueError("В двух профилях указан один ID аккаунта.")
    with read_db(database) as db:
        projects = dict(db.execute("SELECT id, name FROM projects"))
        roots = list(db.execute("SELECT project_id, path FROM project_roots ORDER BY project_id, position"))
        threads = {row[0]: row[1:] for row in db.execute(
            "SELECT id, creator_account_id, project_id, rollout_path FROM threads"
        )}
    if not any(path == detach_root for _, path in roots):
        raise ValueError("Указанная папка отсутствует среди привязок проектов.")
    legacy_map = {}
    assignments = {}
    for home, state in zip((main, personal), states):
        for key, value in state.get(PROJECT_ID_MAP, {}).get(f"local:{home}", {}).items():
            if value not in projects:
                continue
            if key in legacy_map and legacy_map[key] != value:
                raise ValueError("Профили содержат разные соответствия одного проекта.")
            legacy_map[key] = value
        for tid, assignment in state.get("thread-project-assignments", {}).items():
            if tid in assignments and assignments[tid] != assignment:
                raise ValueError("Профили содержат разные привязки одного чата.")
            assignments[tid] = assignment

    personal_threads = {}
    main_threads = set()
    missing_rows = unrecognized_projects = archived_only = 0
    for tid, assignment in assignments.items():
        if assignment.get("projectKind") != "local":
            continue
        if tid not in threads:
            missing_rows += 1
        elif not (threads[tid][1] in projects or assignment.get("projectId") in legacy_map
                  or assignment.get("projectId") in projects):
            unrecognized_projects += 1
    for tid, (creator, project, _) in threads.items():
        assignment = assignments.get(tid, {})
        if not project and assignment.get("projectKind") == "local":
            old_id = assignment.get("projectId")
            project = legacy_map.get(old_id, old_id)
        if project in projects:
            personal_threads[tid] = project
        elif creator in (main_id, None, ""):
            main_threads.add(tid)
        else:
            archived_only += 1
    retained = main_threads | personal_threads.keys()
    relative_paths = {
        tid: rollout_relative(Path(threads[tid][2]), (main, personal))
        for tid in retained
    }
    print(f"Проекты для personal: {len(projects)}. Чаты с привязкой к ним: {len(personal_threads)}.")
    print(f"Чаты для main: {len(main_threads)}. Остальные записи только в резервной копии: {archived_only}.")
    print(f"Привязки, для которых отсутствует чат: {missing_rows}. "
          f"Привязки к проекту вне списка переноса: {unrecognized_projects}.")
    return main_threads, personal_threads, relative_paths, legacy_map


def copy_database(source, target):
    with read_db(source) as incoming, closing(sqlite3.connect(target)) as outgoing:
        incoming.backup(outgoing)
        outgoing.execute("PRAGMA journal_mode=DELETE")


def create_database(source, target, kept, database_type, home, paths,
                    personal_projects, detach_root):
    copy_database(source, target)
    with closing(sqlite3.connect(target)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("CREATE TEMP TABLE kept (id TEXT PRIMARY KEY)")
        db.executemany("INSERT INTO kept VALUES (?)", ((tid,) for tid in kept))
        db.commit()
        with db:
            if database_type == "history":
                tables = {"thread_turns", "thread_items", "thread_history_projection_state",
                          "thread_realtime_items"}
                for table in sorted(tables):
                    db.execute(f"DELETE FROM {table} WHERE thread_id NOT IN (SELECT id FROM kept)")
            else:
                db.execute("DELETE FROM threads WHERE id NOT IN (SELECT id FROM kept)")
                for table, column in STATE_THREAD_TABLES.items():
                    db.execute(f"DELETE FROM {table} WHERE {column} NOT IN (SELECT id FROM kept)")
                db.execute("DELETE FROM thread_spawn_edges WHERE "
                           "parent_thread_id NOT IN (SELECT id FROM kept) OR "
                           "child_thread_id NOT IN (SELECT id FROM kept)")
                db.execute("UPDATE threads SET attached_thread_parent_id=NULL WHERE "
                           "attached_thread_parent_id NOT IN (SELECT id FROM kept)")
                db.execute("DELETE FROM thread_sections WHERE id NOT IN "
                           "(SELECT thread_section_id FROM threads WHERE thread_section_id IS NOT NULL)")
                db.executemany("UPDATE threads SET rollout_path=? WHERE id=?",
                               ((str(home / paths[tid]), tid) for tid in kept))
                if personal_projects is None:
                    db.execute("DELETE FROM project_idempotency_keys")
                    db.execute("DELETE FROM projects")
                else:
                    db.execute("DELETE FROM project_roots WHERE path=?", (detach_root,))
                    db.execute("DELETE FROM project_idempotency_keys")
                    db.executemany("UPDATE threads SET project_id=? WHERE id=?",
                                   ((pid, tid) for tid, pid in personal_projects.items()))
                    for table in ("remote_control_enrollments", "external_agent_config_imports",
                                  "rollout_migration_skipped_rollouts", "rollout_migration_state"):
                        db.execute(f"DELETE FROM {table}")
        db.execute("VACUUM")
        if db.execute("PRAGMA quick_check").fetchall() != [("ok",)] or db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError(f"Проверка подготовленной базы {database_type} не прошла.")
        if database_type == "state" and {row[0] for row in db.execute("SELECT id FROM threads")} != set(kept):
            raise ValueError("Состав чатов в подготовленной базе отличается от плана.")


def project_state(state, home, kept, project_links, legacy_map, detach_root):
    result = {}
    for key, value in state.items():
        kind = key.split(":")[1] if key.startswith("electron-owner-value:") else key
        if kind in PROJECT_CACHE or kind in (PROJECT_ID_MAP, "thread-project-assignments",
                                             "electron-thread-read-state-v1"):
            continue
        if kind in PROJECT_SETTINGS:
            if project_links is not None:
                result[key] = value
        elif kind in THREAD_SETTINGS and isinstance(value, dict):
            result[key] = {tid: item for tid, item in value.items() if tid in kept}
        elif kind in THREAD_SETTINGS and isinstance(value, list):
            result[key] = [tid for tid in value if tid in kept]
        elif key == "electron-persisted-atom-state" or key.startswith("electron-owner-atoms:"):
            result[key] = {k: v for k, v in value.items() if not any(
                marker in k for marker in ("sidebar-project", "sidebar-pinned", "thread-tab",
                                           "thread-client", "thread-browser", "prompt-drafts",
                                           "draft-thread", "client-thread-bindings")
            )}
        else:
            result[key] = value
    if project_links is not None:
        result["local-projects"] = {
            pid: {**project, "rootPaths": [path for path in project["rootPaths"] if path != detach_root]}
            for pid, project in result.get("local-projects", {}).items() if pid in legacy_map
        }
        result[PROJECT_ID_MAP] = {f"local:{home}": legacy_map}
        result["thread-project-assignments"] = {
            tid: {"projectId": pid, "projectKind": "local"} for tid, pid in project_links.items()
        }
        result["projectless-thread-ids"] = []
    return result


def stage_desktop_state(home, stage, updated):
    (stage / STATE_FILE).write_text(json.dumps(updated, ensure_ascii=False))
    database = home / SETTINGS_DB
    if database.is_file():
        original = sqlite_settings(database)
        target = stage / SETTINGS_DB
        copy_database(database, target)
        with closing(sqlite3.connect(target)) as db, db:
            db.executemany("DELETE FROM settings WHERE scope='global' AND key=?",
                           ((key,) for key in original.keys() - updated.keys()))
            db.executemany("INSERT INTO settings (scope,key,value) VALUES ('global',?,?) "
                           "ON CONFLICT(scope,key) DO UPDATE SET value=excluded.value",
                           ((key, json.dumps(value, ensure_ascii=False))
                            for key, value in updated.items() if key not in original or original[key] != value))


def rollout_files(root):
    for path in root.rglob("*.jsonl*"):
        if path.is_symlink() or not path.is_file():
            continue
        if path.name.endswith(".jsonl.zst"):
            match = COMPRESSED_ROLLOUT.fullmatch(path.name)
            if match:
                yield path, match[1]
        elif path.suffix == ".jsonl":
            with path.open("rb") as stream:
                first_line = stream.readline()
            if first_line:
                yield path, json.loads(first_line).get("payload", {}).get("id")


def has_rollout(path):
    plain_path = path.with_suffix("") if path.suffix == ".zst" else path
    return plain_path.is_file() or plain_path.with_name(plain_path.name + ".zst").is_file()


def stage_files(main, stage, kept, indices):
    for name in ROLLOUT_DIRS:
        (stage / name).mkdir()
        for path, tid in rollout_files(main / name):
            if tid in kept:
                target = stage / path.relative_to(main)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, target)
    index = {tid: line for entries in indices for tid, line in entries.items() if tid in kept}
    (stage / "session_index.jsonl").write_text("".join(f"{line}\n" for line in index.values()))


def read_index(home):
    path = home / "session_index.jsonl"
    if not path.is_file():
        return {}
    return {json.loads(line)["id"]: line for line in path.read_text().splitlines() if line}


def apply_plan(main, personal, states, databases, plan, detach_root):
    if main.stat().st_dev != personal.stat().st_dev or main.stat().st_dev != main.parent.stat().st_dev:
        raise ValueError("Профили и место резервной копии должны быть на одном томе.")
    for name in ROLLOUT_DIRS:
        primary_dir, secondary_dir = main / name, personal / name
        if primary_dir.is_symlink() or not primary_dir.is_dir() or not secondary_dir.is_symlink() or not primary_dir.samefile(secondary_dir):
            raise ValueError(f"Ожидался общий каталог {name}.")
    main_threads, personal_threads, paths, legacy_map = plan
    with read_db(databases[0]) as db:
        expected_projects = set(db.execute("SELECT id, name FROM projects"))
        expected_roots = set(db.execute(
            "SELECT project_id, position, path FROM project_roots WHERE path != ?", (detach_root,)
        ))
    archive = Path(tempfile.mkdtemp(prefix=".multicodex-backup-", dir=main.parent))
    print(f"Резервная копия исходных файлов: {archive}", flush=True)
    backups = [archive / role for role in ("main", "personal")]
    indices = [read_index(home) for home in (main, personal)]
    with tempfile.TemporaryDirectory(prefix="stage-", dir=archive) as staging:
        stages = [Path(staging) / role for role in ("main", "personal")]
        for i, (home, stage, backup) in enumerate(zip((main, personal), stages, backups)):
            stage.mkdir(mode=0o700)
            backup.mkdir(mode=0o700)
            links = personal_threads if i else None
            kept = set(links) if links is not None else main_threads
            for db_type, database in zip(("state", "history"), databases):
                create_database(database, stage / database.name, kept, db_type, home, paths, links, detach_root)
            new_state = project_state(states[i], home, kept, links, legacy_map, detach_root)
            if links is not None:
                local = new_state["local-projects"]
                mapped = new_state[PROJECT_ID_MAP][f"local:{home}"] = dict(legacy_map)
                visible = {mapped[lid] for lid in local}
                for project_id, name in sorted(expected_projects):
                    if project_id in visible:
                        continue
                    folders = [path for pid, _, path in sorted(expected_roots) if pid == project_id]
                    local[project_id] = {"id": project_id, "name": name, "rootPaths": folders}
                    mapped[project_id] = project_id
            stage_desktop_state(home, stage, new_state)
            stage_files(main, stage, kept, (indices[1-i], indices[i]))
        require_closed()
        moved = []
        try:
            for home, stage, backup in zip((main, personal), stages, backups):
                names = {path.name for path in stage.iterdir()}
                names.add(STATE_FILE + ".bak")
                db_names = [database.name for database in databases]
                if (stage / SETTINGS_DB).is_file():
                    db_names.append(SETTINGS_DB)
                names.update(name + suffix for name in db_names for suffix in ("-wal", "-shm"))
                if home == personal:
                    names.update(path.name for path in home.iterdir()
                                 if path.name in SHARED_PATHS and path.is_symlink()
                                 and path.resolve().is_relative_to(main))
                for name in sorted(names):
                    original = home / name
                    if os.path.lexists(original):
                        original.rename(backup / name)
                        moved.append((backup / name, original))
                    if (stage / name).exists():
                        (stage / name).rename(original)
                        moved.append((original, stage / name))
            for database in databases:
                target = personal / database.name
                if target.is_symlink() or target.samefile(database):
                    raise ValueError(f"База {database.name} осталась общей.")
            with read_db(databases[0]) as source, read_db(personal / databases[0].name) as target:
                if (source.execute("SELECT 1 FROM projects LIMIT 1").fetchone()
                        or set(target.execute("SELECT id, name FROM projects")) != expected_projects
                        or set(target.execute("SELECT project_id, position, path FROM project_roots")) != expected_roots
                        or dict(target.execute("SELECT id, project_id FROM threads")) != personal_threads
                        or {tid for tid, in source.execute("SELECT id FROM threads")} != main_threads):
                    raise ValueError("Проверка проектов и чатов после записи не прошла.")
            with read_db(personal / databases[1].name) as history:
                saved_items = {tid for tid, in history.execute("SELECT DISTINCT thread_id FROM thread_items")}
            metadata_only = sum(tid not in saved_items and not has_rollout(personal / paths[tid])
                                for tid in personal_threads)
        except BaseException:
            for source, target in reversed(moved):
                source.rename(target)
            raise
    print(f"Проверено после записи. personal: {len(expected_projects)} проектов, "
          f"{len(personal_threads)} привязанных чатов. main: {len(main_threads)} чатов.")
    if metadata_only:
        print(f"Проектные чаты, для которых сохранились только метаданные: {metadata_only}.")
    print("Профили разделены. Исходные данные сохранены в резервной копии.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account", required=True, help="Дополнительный профиль для переноса.")
    parser.add_argument("--detach-root", required=True, help="Папка, которую нужно убрать из проектов.")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    primary, accounts = load_accounts()
    if args.account not in accounts or args.account == primary:
        parser.error("Укажи дополнительный профиль из accounts.json.")
    source = accounts[primary]["codex_home"]
    target = accounts[args.account]["codex_home"]
    detach_root = str(path_value(args.detach_root))
    if not args.apply:
        databases = [shared_database(source, target, family) for family in ("state", "thread_history")]
        states = [migration_settings(home) for home in (source, target)]
        build_plan(source, target, databases[0], states, detach_root)
        return
    require_closed()
    os.umask(0o077)
    lock_path = path_value(os.environ["REGISTRY_DIR"])
    lock_path.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (lock_path / "migration.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        databases = [shared_database(source, target, family) for family in ("state", "thread_history")]
        states = [migration_settings(home) for home in (source, target)]
        plan = build_plan(source, target, databases[0], states, detach_root)
        apply_plan(source, target, states, databases, plan, detach_root)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, OSError, sqlite3.Error) as error:
        print(f"Ошибка: {error}", file=sys.stderr)
        sys.exit(1)
