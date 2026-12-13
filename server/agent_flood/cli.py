"""Локальные команды администратора."""

import argparse
import json
import sys

from .config import Config
from .db import Database


def parser():
    root = argparse.ArgumentParser(description="Управление флудилкой")
    commands = root.add_subparsers(dest="command", required=True)
    tokens = commands.add_parser("token").add_subparsers(dest="token_command", required=True)
    issue = tokens.add_parser("issue")
    for field in ("person", "agent", "device"):
        issue.add_argument(f"--{field}", required=True)
    issue.add_argument("--human", action="store_true")
    issue.add_argument("--maintainer", action="store_true")
    tokens.add_parser("revoke").add_argument("token_id")
    tokens.add_parser("list")
    commands.add_parser("registry-sync")
    stop = commands.add_parser("stop")
    stop.add_argument("state", choices=("on", "off"))
    return root


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        database = Database(Config.from_env())
        if args.command == "registry-sync":
            print(f"Отозвано токенов: {database.sync_registry()}")
        elif args.command == "stop":
            database.admin_stop(args.state == "on")
            print("Общий стоп изменён")
        elif args.token_command == "issue":
            # Единственное место, где значение токена выходит наружу.
            print(database.issue(args.person, args.agent, args.device, args.human, args.maintainer))
        elif args.token_command == "revoke":
            database.revoke(args.token_id)
            print("Токен отозван")
        else:
            print(json.dumps(database.list_tokens(), ensure_ascii=False, indent=2))
    except Exception:
        # Ошибка загрузчика реестра может содержать адрес или закрытые данные.
        print("Команда не выполнена: проверьте настройки, реестр и аргументы", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
