#!/usr/bin/env python3
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile


PROJECT_DIR = Path(__file__).resolve().parent.parent
HELP = """MultiCodex

  make launch ACCOUNT=name          Открыть аккаунт
  make setup ACCOUNT=name           Первый запуск с отдельными данными
  make setup-shared ACCOUNT=name    Подключить общие инструкции и скиллы без запуска
  make migrate-preview ACCOUNT=name DETACH_ROOT=path  Проверить разделение старых профилей
  make migrate ACCOUNT=name DETACH_ROOT=path          Разделить старые профили
  make sync FROM=name TO=other       Скопировать все проекты и обновить их чаты
  make preview FROM=name TO=other    Предварительная проверка переноса
  make chats ACCOUNT=name            Показать чаты без проекта и их ID
  make sync-chat FROM=name TO=other CHAT=id  Скопировать или обновить чат без проекта
  make status                       Показать настроенные аккаунты

Аккаунты задаются в accounts.json, общие пути в .env.
Перед setup, sync, sync-chat и migrate полностью выйди из ChatGPT через ⌘Q.
"""


def path_value(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Ожидался непустой путь.")
    path = Path(os.path.expandvars(os.path.expanduser(value)))
    if not path.is_absolute():
        raise ValueError(f"Нужен абсолютный путь: {value}")
    return path.resolve()


def load_accounts():
    config_path = path_value(os.environ["ACCOUNTS_FILE"])
    config = json.loads(config_path.read_text())
    if not isinstance(config, dict):
        raise ValueError("accounts.json должен содержать объект.")
    primary = config.get("primary")
    definitions = config.get("accounts")
    if not isinstance(primary, str) or not isinstance(definitions, dict) or primary not in definitions:
        raise ValueError("В accounts.json нужны accounts и primary с именем основного аккаунта.")
    accounts = {}
    homes = set()
    ui_dirs = set()
    for name, definition in definitions.items():
        if not re.fullmatch(r"[A-Za-z0-9._-]+", name) or ".." in name:
            raise ValueError(f"Недопустимое имя аккаунта: {name}")
        if not isinstance(definition, dict):
            raise ValueError(f"Настройки аккаунта {name} должны быть объектом.")
        codex_home = path_value(definition.get(
            "codex_home", str(path_value(os.environ["CODEX_PROFILES_DIR"]) / f".codex-{name}")
        ))
        ui_dir = path_value(definition.get(
            "ui_dir", str(path_value(os.environ["ELECTRON_PROFILES_DIR"]) / f"Codex-{name}")
        ))
        if codex_home in homes or ui_dir in ui_dirs:
            raise ValueError(f"У аккаунта {name} совпадает каталог с другим аккаунтом.")
        homes.add(codex_home)
        ui_dirs.add(ui_dir)
        accounts[name] = {"codex_home": codex_home, "ui_dir": ui_dir}
    return primary, accounts


def require_closed():
    commands = subprocess.check_output(["/bin/ps", "-axo", "comm="], text=True).splitlines()
    if any(command.strip().endswith(("/Contents/MacOS/ChatGPT", "/Contents/MacOS/Codex")) for command in commands):
        raise ValueError("Полностью закрой все окна ChatGPT/Codex через ⌘Q и повтори команду.")


def prepare_project_state(codex_home):
    path = codex_home / ".codex-global-state.json"
    if path.is_symlink():
        raise ValueError(f"Файл настроек проекта является ссылкой: {path}")
    if path.is_file():
        return
    if path.exists() and not path.is_file():
        raise ValueError(f"Ожидался файл настроек проектов: {path}")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=codex_home, delete=False) as output:
            temporary = Path(output.name)
            output.write(b"{}\n")
            output.flush()
            os.fsync(output.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def prepare_shared_profiles(primary, profile):
    shared = Path.home() / ".agents"
    guidance = shared / "AGENTS.md"
    skills = shared / "skills"
    profiles = list(dict.fromkeys((primary, profile)))
    instructions = [home / "AGENTS.md" for home in profiles]
    existing = [path for path in [guidance, *instructions] if path.is_file()]
    content = existing[0].read_bytes() if existing else None
    for path in [guidance, *instructions]:
        if os.path.lexists(path) and not path.is_file():
            raise ValueError(f"Ожидался файл инструкций: {path}")
        if path.is_file() and path.read_bytes() != content:
            raise ValueError(f"Инструкции {path} отличаются от общих. Объедини содержимое перед подключением.")
    if guidance.is_symlink() and any(guidance.resolve() == path for path in instructions):
        raise ValueError(f"Общий файл инструкций должен храниться отдельно: {guidance}")

    sources = {}
    for home in profiles:
        for manifest in sorted((home / "skills").glob("*/SKILL.md")):
            folder = manifest.parent
            if folder.name.startswith(".") or not manifest.is_file():
                continue
            name, source = folder.name, folder.resolve()
            local = skills / name
            current = local.resolve() if os.path.lexists(local) else sources.get(name, source)
            if current != source:
                raise ValueError(f"Скилл {name} уже существует в другом каталоге: {current}")
            if local != source:
                sources[name] = source

    skills.mkdir(parents=True, exist_ok=True)
    if content is not None:
        if not guidance.exists():
            with guidance.open("xb") as file:
                file.write(content)
        for path in instructions:
            if path.resolve() == guidance.resolve():
                continue
            with tempfile.TemporaryDirectory(prefix=".multicodex-link-", dir=path.parent) as temp:
                link = Path(temp) / path.name
                link.symlink_to(guidance)
                link.replace(path)

    for name, source in sources.items():
        target = skills / name
        if not os.path.lexists(target):
            target.symlink_to(source, target_is_directory=True)


def main():
    parser = argparse.ArgumentParser(description="MultiCodex account launcher")
    parser.add_argument("action", choices=("help", "status", "launch", "setup", "setup-shared", "sync", "preview",
                                           "chats", "sync-chat", "migrate", "migrate-preview"),
                        nargs="?", default="help")
    parser.add_argument("--account")
    parser.add_argument("--from-account")
    parser.add_argument("--to-account")
    parser.add_argument("--detach-root")
    parser.add_argument("--chat")
    args = parser.parse_args()
    if args.action == "help":
        print(HELP)
        return 0
    primary, accounts = load_accounts()
    selected = [args.account] if args.action in ("launch", "setup", "setup-shared", "chats", "migrate",
                                                "migrate-preview") else []
    if args.action in ("sync", "preview", "sync-chat"):
        selected = [args.from_account, args.to_account]
    for name in selected:
        if not name or name not in accounts:
            parser.error(f"Укажи имя из accounts.json. Доступны: {', '.join(accounts)}")

    if args.action == "status":
        for name, account in accounts.items():
            state = "настроен" if (account["codex_home"] / ".codex-global-state.json").is_file() else "первый запуск не выполнен"
            label = " (основной)" if name == primary else ""
            print(f"{name}{label}: {account['codex_home']} — {state}")
        return 0

    if args.action in ("sync", "preview", "chats", "sync-chat"):
        source = args.account if args.action == "chats" else args.from_account
        command = [
            sys.executable, str(PROJECT_DIR / "scripts/sync_profiles.py"),
            "--source-home", str(accounts[source]["codex_home"]),
        ]
        if args.action == "chats":
            return subprocess.call(command + ["--list-chats"])
        command.extend(["--target-home", str(accounts[args.to_account]["codex_home"])])
        if args.action == "sync-chat":
            if not args.chat:
                parser.error("Укажи CHAT с ID из make chats.")
            command.extend(["--chat", args.chat])
        if args.action in ("sync", "sync-chat"):
            command.append("--apply")
        return subprocess.call(command)

    if args.action in ("migrate", "migrate-preview"):
        if not args.detach_root:
            parser.error("Укажи DETACH_ROOT с путём отвязываемой папки.")
        command = [
            sys.executable, str(PROJECT_DIR / "scripts/migrate_local_projects.py"),
            "--account", args.account, "--detach-root", args.detach_root,
        ]
        if args.action == "migrate":
            command.append("--apply")
        return subprocess.call(command)

    app = path_value(os.environ["CHATGPT_APP"])
    account = accounts[args.account]
    home = account["codex_home"]
    if (home / ".multicodex-sync-in-progress").exists():
        raise ValueError(f"Синхронизация этого профиля была прервана. Проверь {home / '.multicodex-sync-in-progress'}.")
    primary_home = accounts[primary]["codex_home"]
    if args.action == "setup-shared":
        if not home.is_dir() or not primary_home.is_dir():
            raise ValueError("Сначала выполни make setup для профиля.")
        prepare_shared_profiles(primary_home, home)
        return 0
    if args.account == primary:
        if args.action == "setup":
            require_closed()
            home.mkdir(parents=True, exist_ok=True)
            prepare_shared_profiles(primary_home, home)
        return subprocess.call(["/usr/bin/open", "-a", str(app)])

    if any(path.is_symlink() for path in [
        home / ".codex-global-state.json", home / "sessions", home / "archived_sessions",
        *home.glob("state_*.sqlite"), *home.glob("thread_history_*.sqlite"),
    ]):
        raise ValueError(f"У {args.account} подключены общие данные. Сначала раздели профили.")
    if args.action == "setup":
        require_closed()
    elif not account["codex_home"].is_dir() or not account["ui_dir"].is_dir():
        raise ValueError(f"Сначала выполни make setup ACCOUNT={args.account}.")
    command = [
        "/bin/bash", str(PROJECT_DIR / "vendor/codex-multi-account.sh"),
        "--app", str(app), "--account", args.account,
        "--primary-home", str(primary_home),
        "--secondary-home", str(account["codex_home"]),
        "--profile-dir", str(account["ui_dir"]),
    ]
    env = dict(os.environ)
    env["CODEX_ELECTRON_USER_DATA_PATH"] = str(account["ui_dir"])
    env["CODEX_SQLITE_HOME"] = str(home)
    env["CODEX_MULTI_REGISTRY_DIR"] = str(path_value(os.environ["REGISTRY_DIR"]))
    if args.action == "setup":
        result = subprocess.call(command + ["--no-launch"], env=env)
        if result:
            return result
        prepare_shared_profiles(primary_home, home)
        prepare_project_state(account["codex_home"])
    return subprocess.call(command, env=env)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError, KeyError) as error:
        print(f"Ошибка: {error}", file=sys.stderr)
        sys.exit(1)
