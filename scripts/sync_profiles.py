#!/usr/bin/env python3
"""Transfer local projects and conversations between independent Codex homes."""

import argparse
from collections import defaultdict
from contextlib import closing, contextmanager
import fcntl
import filecmp
from itertools import chain
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import uuid

from accounts import path_value, require_closed
from sync_projects import PROJECT_ID_MAP, STATE_FILE


ROLLOUT_DIRS = ("sessions", "archived_sessions")
ROLLOUT_ID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
SETTINGS_DB = ".codex-global-state.sqlite"
SYNC_MARKER = ".multicodex-sync-in-progress"
ROLLOUT_NAME = re.compile(rf"rollout-.+-({ROLLOUT_ID})(?:_({ROLLOUT_ID}))?\.jsonl(?:\.zst)?")
HISTORY_TABLES = ("thread_history_projection_state", "thread_turns", "thread_items", "thread_realtime_items")
THREAD_TABLES = {
    "thread_dynamic_tools": "thread_id",
    "thread_attachments": "thread_id",
    "thread_read_receipts": "thread_id",
    "session_model_ids": "session_id",
}


def independent(path):
    if path.is_symlink() or path.is_file() and path.stat().st_nlink != 1:
        raise ValueError(f"Файл профиля должен быть отдельным: {path}")
    return path


def database(home, family, required=True):
    found = sorted(p for p in home.glob(f"{family}_*.sqlite")
                   if re.fullmatch(rf"{family}_[0-9]+\.sqlite", p.name))
    if not found and not required:
        return None
    if len(found) != 1 or not found[0].is_file():
        raise ValueError(f"Ожидалась одна активная база {family} в {home}.")
    return independent(found[0])


def json_settings(home):
    path = independent(home / STATE_FILE)
    if not path.exists():
        return {}
    value = json.loads(path.read_bytes())
    if not isinstance(value, dict):
        raise ValueError(f"Некорректный формат {path}.")
    return value


def read_db(path):
    return closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True))


def sqlite_settings(path):
    with read_db(path) as db:
        return {key: json.loads(value)
                for key, value in db.execute("SELECT key,value FROM settings WHERE scope='global'")}


def copy_database(source, target):
    with read_db(source) as incoming, closing(sqlite3.connect(target)) as outgoing:
        incoming.backup(outgoing)
        outgoing.execute("PRAGMA journal_mode=DELETE")


def read_index(home):
    path = home / "session_index.jsonl"
    if not path.is_file():
        return {}
    return {json.loads(line)["id"]: line for line in path.read_text().splitlines() if line}


def query(db_path, sql, args=()):
    with read_db(db_path) as db:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute(sql, args)]


class Profile:
    def __init__(self, home):
        self.home = home
        if (home / SYNC_MARKER).exists():
            raise ValueError(f"В профиле {home} прервана синхронизация. Путь к резервной копии в {SYNC_MARKER}.")
        config = home / "config.toml"
        if config.is_file() and re.search(r"""(?m)^\s*["']?sqlite_home["']?\s*=""", config.read_text()):
            raise ValueError(f"Перенос пока поддерживает базы внутри CODEX_HOME: {home}.")
        self.db = database(home, "state")
        self.settings_db = independent(home / SETTINGS_DB)
        self.json = json_settings(home)
        self.settings = sqlite_settings(self.settings_db) if self.settings_db.is_file() else self.json
        self.aliases = self.settings.get(PROJECT_ID_MAP, {}).get(f"local:{home}", {})
        self.native = {row["id"]: row for row in query(self.db, "SELECT * FROM projects ORDER BY position,id")}
        roots = defaultdict(list)
        for row in query(self.db, "SELECT * FROM project_roots ORDER BY position"):
            roots[row["project_id"]].append(row["path"])
        self.roots = roots
        self.projects = self.displayed_projects()
        self.threads = {row["id"]: row for row in query(self.db, "SELECT * FROM threads")}
        self.parents = {row["child_thread_id"]: row["parent_thread_id"]
                        for row in query(self.db, "SELECT * FROM thread_spawn_edges")}
        self.parents.update({tid: row["attached_thread_parent_id"] for tid, row in self.threads.items()
                             if row.get("attached_thread_parent_id")})
        self.members = self.membership()

    def displayed_projects(self):
        legacy = self.settings.get("local-projects")
        if legacy is None:
            return {pid: (pid, row["name"], self.roots[pid]) for pid, row in self.native.items()}
        projects = {}
        order = dict.fromkeys([*self.settings.get("project-order", []), *legacy])
        for lid in order:
            if lid not in legacy:
                continue
            item = legacy[lid]
            name, roots = item["name"], item.get("rootPaths", [])
            pid = self.aliases.get(lid, lid)
            if pid not in self.native:
                matches = [pid for pid, row in self.native.items()
                           if row["name"] == name and self.roots[pid] == roots]
                if len(matches) > 1:
                    raise ValueError(f"Неоднозначная запись проекта {name!r} в {self.home.name}.")
                pid = matches[0] if matches else str(uuid.uuid5(uuid.NAMESPACE_URL, f"multicodex:{lid}"))
            projects[pid] = (lid, name, roots)
        return projects

    def membership(self):
        aliases = {lid: pid for pid, (lid, _, _) in self.projects.items()}
        assignments = self.settings.get("thread-project-assignments", {})
        projectless = set(self.settings.get("projectless-thread-ids", []))
        members = {}
        for tid, row in self.threads.items():
            if self.is_child(tid, row):
                continue
            if row.get("project_id"):
                if row["project_id"] in self.projects:
                    members[tid] = row["project_id"]
                continue
            assignment = assignments.get(tid)
            if assignment:
                pid = assignment.get("projectId")
                pid = aliases.get(pid, self.aliases.get(pid, pid))
                if assignment.get("projectKind") == "local" and pid in self.projects:
                    members[tid] = pid
                continue
            if tid not in projectless and row.get("cwd"):
                cwd = Path(row["cwd"])
                matches = [(len(Path(root).parts), pid) for pid, (_, _, roots) in self.projects.items()
                           for root in roots if Path(root).is_absolute() and cwd.is_relative_to(Path(root))]
                if matches:
                    length = max(length for length, _ in matches)
                    nearest = {pid for n, pid in matches if n == length}
                    if len(nearest) == 1:
                        members[tid] = nearest.pop()
        return members

    def is_child(self, tid, row):
        return (tid in self.parents or (row.get("thread_source") or "").startswith("subagent")
                or (row.get("source") or "").startswith('{"subagent"'))

    def projectless(self):
        return {tid: row for tid, row in self.threads.items()
                if tid not in self.members and not self.is_child(tid, row)}


def project_mapping(source, target):
    mapping = {}
    for pid, (lid, name, roots) in source.projects.items():
        match = target.aliases.get(lid)
        if pid in target.projects or pid in target.native:
            match = pid
        if match not in target.projects and match not in target.native:
            candidates = [other for other, (alias, label, paths) in target.projects.items()
                          if alias == lid or (label, paths) == (name, roots)]
            if len(candidates) > 1:
                raise ValueError(f"В профиле назначения несколько совпадений проекта {name!r}.")
            match = candidates[0] if candidates else pid
        if match in mapping.values():
            raise ValueError(f"Два проекта совпали с одной записью назначения: {name!r}.")
        mapping[pid] = match
    return mapping


def chat_selection(source, target, projects, chat):
    if chat:
        if chat not in source.projectless():
            raise ValueError("ID должен принадлежать локальному чату без проекта из make chats.")
        if chat in target.members:
            raise ValueError("Этот чат уже есть в назначении и привязан к проекту.")
        roots = {chat: None}
    else:
        roots = {tid: projects[pid] for tid, pid in source.members.items()}
    children = defaultdict(list)
    for child, parent in source.parents.items():
        if child in source.threads:
            children[parent].append(child)
    selected = dict(roots)
    pending = list(roots)
    while pending:
        parent = pending.pop()
        for child in children[parent]:
            if child not in selected:
                selected[child] = selected[parent]
                pending.append(child)
    return roots, selected


def rollout_catalog(home):
    logical, physical = defaultdict(list), defaultdict(list)
    for name in ROLLOUT_DIRS:
        root = home / name
        if root.is_symlink():
            raise ValueError(f"Каталог истории является ссылкой: {root}")
        for path in root.rglob("rollout-*.jsonl*"):
            match = ROLLOUT_NAME.fullmatch(path.name)
            if match and path.is_file():
                if path.is_symlink() or not path.resolve().is_relative_to(root):
                    raise ValueError(f"Файл истории ведёт за пределы профиля: {path.name}")
                logical[match[1]].append(path)
                physical[match[2] or match[1]].append(path)
    return logical, physical


@contextmanager
def rollout_stream(path, complete=False):
    if path.suffix != ".zst":
        with path.open("rb") as stream:
            yield stream
        return
    zstd = shutil.which("zstd")
    if not zstd:
        raise ValueError("Для чтения сжатых чатов нужен zstd (brew install zstd).")
    with subprocess.Popen([zstd, "-dc", "--", str(path)], stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as reader:
        try:
            yield reader.stdout
        finally:
            reader.stdout.close()
        if complete and reader.wait():
            raise ValueError(f"Не удалось прочитать сжатую историю {path.name}.")


def rollout_header(path):
    with rollout_stream(path) as stream:
        line = stream.readline()
    entry = json.loads(line)
    if entry.get("type") != "session_meta":
        raise ValueError(f"Не найден заголовок Codex в {path.name}.")
    return entry["payload"]


def history_order(source, target):
    """Return 1 if source extends target, -1 if target extends source, 0 if equal."""
    chunk_size = 1024 * 1024
    with rollout_stream(source, complete=True) as src, rollout_stream(target, complete=True) as dst:
        while True:
            left, right = src.read(chunk_size), dst.read(chunk_size)
            if left == right:
                if not left:
                    return 0
                continue
            if left.startswith(right):
                while src.read(chunk_size):
                    pass
                return 1
            if right.startswith(left):
                while dst.read(chunk_size):
                    pass
                return -1
            # A mismatch already rejects the transfer. No further content is needed.
            raise ValueError("Протоколы переписки разошлись.")


def current_rollout(profile, tid, candidates):
    original = Path(profile.threads[tid]["rollout_path"]).resolve()
    by_path = {p.resolve(): p for p in candidates}
    current = by_path.get(original) or by_path.get(original.with_name(original.name + ".zst"))
    if current is None:
        raise ValueError(f"Не найден файл истории чата {tid} в {profile.home.name}.")
    return original, independent(current)


def rollout_plan(source, target, selected, new_ids):
    if not selected:
        return {}, {}, {}, set()
    logical, physical = rollout_catalog(source.home)
    target_logical, existing = rollout_catalog(target.home)
    files = {}
    canonical = {}
    replaced = {}
    updates = {}
    for tid in sorted(selected.keys() - new_ids):
        _, src = current_rollout(source, tid, logical[tid])
        original, dst = current_rollout(target, tid, target_logical[tid])
        try:
            order = history_order(src, dst)
        except ValueError as error:
            raise ValueError(f"Нельзя обновить чат {tid}. {error}") from error
        if order == 1:
            if ROLLOUT_NAME.fullmatch(src.name).groups() != ROLLOUT_NAME.fullmatch(dst.name).groups():
                raise ValueError(f"Чат {tid} использует разные версии журнала Codex.")
            updates[tid] = (src, dst)
            canonical[tid] = original.relative_to(target.home)
    transferred = new_ids | updates.keys()
    for tid in sorted(transferred):
        candidates = logical[tid]
        if tid in new_ids:
            original, _ = current_rollout(source, tid, candidates)
            canonical[tid] = original.relative_to(source.home)
        for path in candidates:
            header = rollout_header(path)
            if header.get("id") != tid:
                raise ValueError(f"ID в заголовке не совпал с именем файла {path.name}.")
            base_id = (header.get("history_base") or {}).get("thread_id")
            if base_id:
                parents = physical.get(base_id) or logical.get(base_id, [])
                if not parents or not any(
                    ROLLOUT_NAME.fullmatch(parent.name)[1] in transferred
                    or any(filecmp.cmp(parent, dest, shallow=False) for dest in existing.get(base_id, []))
                    for parent in parents
                ):
                    raise ValueError(f"Чату {tid} нужна исходная история {base_id}. Сначала перенеси её.")
            if tid in updates and path == updates[tid][0]:
                destination = updates[tid][1]
                relative = destination.relative_to(target.home)
                files[relative] = path
                replaced[relative] = file_stamp(destination)
                continue
            relative = path.relative_to(source.home)
            destination = target.home / relative
            alternative = destination.with_suffix("") if destination.suffix == ".zst" else destination.with_name(
                destination.name + ".zst")
            if os.path.lexists(alternative):
                # Both variants are valid if they also coexist in the source.
                if not (source.home / alternative.relative_to(target.home)).is_file():
                    raise ValueError(f"В назначении другой формат того же журнала: {relative}.")
            independent(destination)
            if destination.resolve() != destination or destination.exists() and not filecmp.cmp(
                path, destination, shallow=False
            ):
                raise ValueError(f"Конфликт файла истории в назначении: {relative}.")
            if not destination.exists():
                files[relative] = path
    return canonical, files, replaced, set(updates)


def insert_rows(db, table, rows, keep_existing=False):
    rows = iter(rows)
    first = next(rows, None)
    if first is None:
        return
    columns = list(first)
    recorded = {row[1] for row in db.execute(f'PRAGMA table_info("{table}")')}
    if not set(columns) <= recorded:
        raise ValueError(f"Несовместимая версия Codex: таблица {table}.")
    names = ",".join(f'"{c}"' for c in columns)
    values = ",".join("?" for _ in columns)
    conflict = " ON CONFLICT DO NOTHING" if keep_existing else ""
    db.executemany(f'INSERT INTO "{table}" ({names}) VALUES ({values}){conflict}',
                   ([row[c] for c in columns] for row in chain((first,), rows)))


def related_rows(path, table, column, ids):
    if not ids:
        return
    with read_db(path) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name=? AND type='table'", (table,)).fetchone():
            return
        db.row_factory = sqlite3.Row
        # Chunk parameters for system SQLite builds with a 999-variable limit.
        ids = sorted(ids)
        for offset in range(0, len(ids), 500):
            batch = ids[offset:offset + 500]
            where = ",".join("?" for _ in batch)
            yield from map(dict, db.execute(
                f'SELECT * FROM "{table}" WHERE "{column}" IN ({where})', batch))


def stage_state(path, source, target, projects, roots, selected, new_ids, updated_ids, canonical):
    copy_database(target.db, path)
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        with db:
            position = db.execute("SELECT coalesce(max(position),-1)+1 FROM projects").fetchone()[0]
            for pid, mapped in projects.items():
                lid, name, folders = source.projects[pid]
                row = source.native.get(pid, {})
                if mapped in target.native:
                    old = target.native[mapped]
                    if old["name"] != name or target.roots[mapped] != folders:
                        db.execute("UPDATE projects SET name=?,updated_at_ms=? WHERE id=?",
                                   (name, row.get("updated_at_ms", old["updated_at_ms"]), mapped))
                else:
                    spec = source.settings.get("local-projects", {}).get(lid, {})
                    insert_rows(db, "projects", [{
                        "id": mapped, "name": name, "metadata": row.get("metadata", "{}"),
                        "position": position, "created_at_ms": row.get("created_at_ms", spec.get("createdAt", 0)),
                        "updated_at_ms": row.get("updated_at_ms", spec.get("updatedAt", 0)),
                    }])
                    position += 1
                if target.roots[mapped] != folders:
                    db.execute("DELETE FROM project_roots WHERE project_id=?", (mapped,))
                    db.executemany("INSERT INTO project_roots (project_id,position,path) VALUES (?,?,?)",
                                   ((mapped, i, folder) for i, folder in enumerate(folders)))
            for tid in sorted(new_ids):
                row = dict(source.threads[tid])
                row["rollout_path"] = str(target.home / canonical[tid])
                row["project_id"] = selected[tid]
                for key in ("thread_section_id", "section_position", "section_entered_at_ms"):
                    if key in row:
                        row[key] = None
                insert_rows(db, "threads", [row])
            for tid in sorted(updated_ids):
                row = source.threads[tid]
                fields = {
                    key: row[key]
                    for key in ("updated_at", "updated_at_ms", "recency_at", "recency_at_ms", "history_mode",
                                "tokens_used", "has_user_event", "preview", "first_user_message")
                    if key in row and key in target.threads[tid]
                }
                fields["rollout_path"] = str(target.home / canonical[tid])
                fields["project_id"] = selected[tid]
                assignments = ",".join(f'"{key}"=?' for key in fields)
                db.execute(f"UPDATE threads SET {assignments} WHERE id=?", (*fields.values(), tid))
            for tid, pid in roots.items():
                if tid not in canonical and target.threads[tid].get("project_id") != pid:
                    db.execute("UPDATE threads SET project_id=? WHERE id=?", (pid, tid))
            for table, column in THREAD_TABLES.items():
                insert_rows(db, table, related_rows(source.db, table, column, new_ids))
                if table != "thread_read_receipts":
                    insert_rows(db, table, related_rows(source.db, table, column, updated_ids), keep_existing=True)
            edges = related_rows(source.db, "thread_spawn_edges", "child_thread_id", new_ids)
            insert_rows(db, "thread_spawn_edges",
                        (row for row in edges if row["parent_thread_id"] in selected))
        if db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("Проверка связей подготовленной базы чатов не прошла.")
        return db.total_changes


def stage_history(stage, source, target, new_ids, updated_ids):
    transferred = new_ids | updated_ids
    if not transferred:
        return None
    src = database(source.home, "thread_history", required=False)
    dst = database(target.home, "thread_history", required=False)
    if src is None and (dst is None or not updated_ids):
        return None
    if dst and updated_ids:
        for table, fields in (("thread_turns", ("thread_id", "turn_id")),
                              ("thread_items", ("thread_id", "turn_id", "item_id"))):
            previous = {tuple(row.get(field) for field in fields)
                        for row in related_rows(dst, table, "thread_id", updated_ids)}
            if previous:
                incoming = ({tuple(row.get(field) for field in fields)
                             for row in related_rows(src, table, "thread_id", updated_ids)} if src else set())
                if not previous <= incoming:
                    tid = next(iter(previous - incoming))[0]
                    raise ValueError(f"В источнике не хватает сохранённых сообщений или ходов чата {tid}.")
    path = stage / (dst or src).name
    if dst:
        copy_database(dst, path)
    with closing(sqlite3.connect(path)) as db, db:
        if not dst:
            with read_db(src) as layout:
                for sql, in layout.execute(
                    "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' "
                    "ORDER BY CASE type WHEN 'table' THEN 0 WHEN 'index' THEN 1 ELSE 2 END"
                ):
                    db.execute(sql)
                layout.row_factory = sqlite3.Row
                insert_rows(db, "_sqlx_migrations", map(dict, layout.execute("SELECT * FROM _sqlx_migrations")))
        for table in HISTORY_TABLES:
            if updated_ids and db.execute("SELECT 1 FROM sqlite_master WHERE name=? AND type='table'",
                                          (table,)).fetchone():
                db.executemany(f'DELETE FROM "{table}" WHERE thread_id=?', ((tid,) for tid in updated_ids))
            if src:
                insert_rows(db, table, related_rows(src, table, "thread_id", transferred))
    return path.name


def desktop_updates(source, target, projects, roots):
    settings = target.settings
    local = dict(settings.get("local-projects", {}))
    order = list(settings.get("project-order", []))
    appearances = dict(settings.get("project-appearances", {}))
    assignments = dict(settings.get("thread-project-assignments", {}))
    unassigned = list(settings.get("projectless-thread-ids", []))
    maps = dict(settings.get(PROJECT_ID_MAP, {}))
    host = f"local:{target.home}"
    aliases = dict(maps.get(host, {}))
    if "local-projects" not in settings and projects:
        for pid, (lid, name, folders) in target.projects.items():
            native = target.native[pid]
            local[lid] = {"id": lid, "name": name, "rootPaths": folders,
                          "createdAt": native["created_at_ms"], "updatedAt": native["updated_at_ms"]}
            aliases[lid] = pid
            if lid not in order:
                order.append(lid)
    legacy = {}
    for pid, dest in projects.items():
        lid, name, folders = source.projects[pid]
        key = target.projects.get(dest, (lid,))[0]
        if key in aliases and aliases[key] != dest:
            raise ValueError(f"Конфликт идентификатора проекта {name!r} в назначении.")
        aliases[key] = dest
        native = source.native.get(pid, {})
        info = source.settings.get("local-projects", {}).get(lid, {})
        local[key] = {"id": key, "name": name, "rootPaths": folders,
                      "createdAt": native.get("created_at_ms", info.get("createdAt", 0)),
                      "updatedAt": native.get("updated_at_ms", info.get("updatedAt", 0))}
        appearance = source.settings.get("project-appearances", {}).get(lid)
        if appearance is not None and key not in appearances:
            appearances[key] = appearance
        if key not in order:
            order.append(key)
        legacy[dest] = key
    for tid, dest in roots.items():
        if dest is None:
            assignments.pop(tid, None)
            if tid not in unassigned:
                unassigned.append(tid)
        else:
            assignments[tid] = {"projectId": legacy[dest], "projectKind": "local"}
            if tid in unassigned:
                unassigned.remove(tid)
    updates = {"thread-project-assignments": assignments, "projectless-thread-ids": unassigned}
    if projects:
        maps[host] = aliases
        updates.update({"local-projects": local, "project-order": order, PROJECT_ID_MAP: maps,
                        "project-appearances": appearances})
    return updates


def stage_desktop(stage, target, updates):
    names = []
    merged = {**target.json, **updates}
    if merged != target.json:
        (stage / STATE_FILE).write_text(json.dumps(merged, ensure_ascii=False))
        names.append(STATE_FILE)
    changes = {k: v for k, v in updates.items() if target.settings.get(k) != v}
    if target.settings_db.is_file() and changes:
        copy_database(target.settings_db, stage / SETTINGS_DB)
        with closing(sqlite3.connect(stage / SETTINGS_DB)) as db, db:
            db.executemany("INSERT INTO settings (scope,key,value) VALUES ('global',?,?) "
                           "ON CONFLICT(scope,key) DO UPDATE SET value=excluded.value",
                           ((k, json.dumps(v, ensure_ascii=False)) for k, v in changes.items()))
        names.append(SETTINGS_DB)
    return names


def observed_files(*profiles):
    observed = {}
    for profile in profiles:
        names = {path.name for path in profile.home.glob("thread_history_*.sqlite")}
        names.update((profile.db.name, SETTINGS_DB))
        paths = {profile.home / (name + suffix) for name in names for suffix in ("", "-wal")}
        paths.update((profile.home / STATE_FILE, profile.home / "session_index.jsonl"))
        for path in paths:
            if path.exists():
                state = path.stat()
                observed[path] = (state.st_ino, state.st_size, state.st_mtime_ns)
    return observed


def require_idle(*profiles):
    require_closed()
    lsof = shutil.which("lsof") or "/usr/sbin/lsof"
    if Path(lsof).is_file():
        sqlite_files = [str(path) for path in observed_files(*profiles)
                        if path.name.endswith((".sqlite", ".sqlite-wal"))]
        result = subprocess.run([lsof, "-t", *sqlite_files], capture_output=True, text=True)
        if result.stdout.strip():
            raise ValueError("Один из профилей ещё используется. Заверши его процессы Codex CLI и повтори.")


def file_stamp(path):
    state = path.stat()
    return state.st_ino, state.st_size, state.st_mtime_ns


def copy_rollout(source, destination):
    if source.suffix == destination.suffix:
        shutil.copyfile(source, destination)
    elif destination.suffix == ".zst":
        with destination.open("wb") as stream:
            subprocess.run([shutil.which("zstd"), "-c", "--", str(source)], stdout=stream, check=True)
    else:
        with rollout_stream(source, complete=True) as incoming, destination.open("wb") as outgoing:
            shutil.copyfileobj(incoming, outgoing)


def publish(stage, source, target, data_files, files, replaced, baseline):
    if not data_files and not files:
        return
    require_idle(source, target)
    if observed_files(source, target) != baseline:
        raise ValueError("Данные одного из профилей изменились во время проверки. Повтори команду.")
    backup = target.home / (stage.name + "-backup")
    backup.mkdir(mode=0o700)
    old_names = [old for name in data_files
                 for old in ((name, name + "-wal", name + "-shm") if name.endswith(".sqlite") else (name,))
                 if (target.home / old).exists()]
    (backup / "manifest.json").write_text(json.dumps({
        "updated": data_files, "originals": old_names + [str(path) for path in replaced],
        "added": [str(path) for path in files if path not in replaced],
    }))
    marker = target.home / SYNC_MARKER
    with marker.open("x") as stream:
        stream.write(str(backup) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    moved = []
    try:
        for relative in files:
            destination = target.home / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.resolve() != destination:
                raise ValueError(f"Файл назначения изменился во время подготовки: {relative}.")
            if relative in replaced:
                original = independent(destination)
                if file_stamp(original) != replaced[relative]:
                    raise ValueError(f"История в назначении изменилась во время подготовки: {relative}.")
                saved = backup / relative
                saved.parent.mkdir(parents=True, exist_ok=True)
                original.rename(saved)
                moved.append((saved, original))
            elif os.path.lexists(destination):
                raise ValueError(f"Файл назначения изменился во время подготовки: {relative}.")
            (stage / relative).rename(destination)
            moved.append((destination, stage / relative))
        for name in data_files:
            suffixes = ("-wal", "-shm") if name.endswith(".sqlite") else ()
            for old_name in (name, *(name + suffix for suffix in suffixes)):
                original = independent(target.home / old_name)
                if original.exists():
                    original.rename(backup / old_name)
                    moved.append((backup / old_name, original))
            (stage / name).rename(target.home / name)
            moved.append((target.home / name, stage / name))
    except BaseException:
        for current, original in reversed(moved):
            current.rename(original)
        marker.unlink()
        raise
    marker.unlink()
    print(f"Резервная копия изменённых данных: {backup}")


def sync(source, target, chat, apply):
    if (source.home.is_relative_to(target.home) or target.home.is_relative_to(source.home)
            or source.db.samefile(target.db)):
        raise ValueError("Для переноса нужны разные профили с отдельными базами.")
    if apply:
        require_idle(source, target)
    baseline = observed_files(source, target) if apply else None
    projects = {} if chat else project_mapping(source, target)
    roots, selected = chat_selection(source, target, projects, chat)
    new_ids = selected.keys() - target.threads.keys()
    print(f"Проекты: {len(projects)}. Чаты: {len(roots)}. "
          f"Новые записи истории с дочерними сессиями: {len(new_ids)}.")
    if not projects and not roots:
        return
    canonical, files, replaced, updated_ids = rollout_plan(source, target, selected, new_ids)
    print(f"Чаты, в которые можно добавить продолжение: {len(updated_ids & roots.keys())}.")
    updates = desktop_updates(source, target, projects, roots)
    if not apply:
        print("Проверка без записи.")
        return
    with tempfile.TemporaryDirectory(prefix="multicodex-sync-", dir=target.home) as directory:
        stage = Path(directory)
        for relative, path in files.items():
            destination = stage / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            copy_rollout(path, destination)
        names = stage_desktop(stage, target, updates)
        history = stage_history(stage, source, target, new_ids, updated_ids)
        if history:
            names.insert(0, history)
        source_index = read_index(source.home)
        target_index = read_index(target.home)
        new_index = {tid: source_index[tid] for tid in new_ids if tid in source_index and tid not in target_index}
        if new_index:
            index = stage / "session_index.jsonl"
            index.write_text("".join(f"{line}\n" for line in (target_index | new_index).values()))
            names.append(index.name)
        if stage_state(stage / target.db.name, source, target, projects, roots, selected, new_ids, updated_ids, canonical):
            names.append(target.db.name)
        publish(stage, source, target, names, files, replaced, baseline)
    print("Синхронизация завершена." if names or files else "Все выбранные данные уже в профиле назначения.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-home", type=Path, required=True)
    parser.add_argument("--target-home", type=Path)
    parser.add_argument("--chat")
    parser.add_argument("--list-chats", action="store_true")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    source_home = args.source_home.resolve()
    if args.list_chats:
        print("ID\tЧат без проекта")
        rows = Profile(source_home).projectless()
        for tid, row in sorted(rows.items(), key=lambda item: (item[1].get("updated_at") or 0, item[0]), reverse=True):
            title = " ".join((row.get("name") or row.get("title") or "Без названия").split())
            print(f"{tid}\t{title}" + (" [архив]" if row.get("archived") else ""))
        return
    if args.target_home is None:
        parser.error("Укажи профиль назначения.")
    target_home = args.target_home.resolve()
    if not args.apply:
        sync(Profile(source_home), Profile(target_home), args.chat, False)
        return
    registry = path_value(os.environ["REGISTRY_DIR"])
    registry.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (registry / "sync.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        sync(Profile(source_home), Profile(target_home), args.chat, True)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, TypeError, OSError, sqlite3.Error, subprocess.SubprocessError) as error:
        print(f"Ошибка: {error}", file=sys.stderr)
        sys.exit(1)
