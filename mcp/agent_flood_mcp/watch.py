"""Постоянный слушатель: замечает новые сообщения и извещает, сами сообщения не забирает."""

import json
import math
import os
import shlex
import signal
import subprocess
import sys
import threading
from pathlib import Path

from .client import ClientError, FloodClient, Settings

ERROR_PAUSE_SECONDS = 30
NOTIFY_TIMEOUT_SECONDS = 30


def load_state(path):
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(path, state):
    """Состояние без текста сообщений; замена целиком, чтобы читатель не увидел половину."""
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        os.chmod(tmp, 0o600)
        json.dump(state, handle)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def stamp(value):
    """Метка времени: конечное неотрицательное число, иначе None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if math.isfinite(value) and value >= 0 else None


def checked_messages(result):
    """Прокси или заглушка могут ответить 200 другой формы: это сбой связи, а не падение."""
    messages = result.get("messages") if isinstance(result, dict) else None
    if not isinstance(messages, list) or not all(
        isinstance(m, dict) and stamp(m.get("created_at")) is not None for m in messages
    ):
        raise ClientError("Неожиданный ответ сервера")
    return messages


def one_line(value, limit=60):
    # Подпись задаёт другой участник: перевод строки в извещении выглядел бы отдельным сообщением.
    text = "".join(c if c.isprintable() else " " for c in str(value))
    return " ".join(text.split())[:limit]


def summary(fresh):
    last = fresh[-1]
    more = f" и ещё {len(fresh) - 1}" if len(fresh) > 1 else ""
    return f"Флудилка: {one_line(last.get('type', ''))} от {one_line(last.get('from_label', ''))}{more}"


def watch(client, stopped, path, notify, errors=lambda text: None):
    state = load_state(path)
    after = stamp(state.get("after", 0)) or 0

    def store(current):
        # Диск мог кончиться: слушатель важнее счётчика, работаем дальше.
        try:
            save_state(path, current)
        except OSError:
            errors("Не удалось записать состояние")

    while not stopped.is_set():
        try:
            result = client.pending(wait=client.settings.wait_seconds, after=after)
            messages = checked_messages(result)
        except ClientError as exc:
            current = {"after": after, "pending": state.get("pending", 0), "online": False}
            if current != state:
                # Пишем один раз за обрыв: без VPN это обычное состояние.
                errors(str(exc))
                store(current)
                state = current
            stopped.wait(ERROR_PAUSE_SECONDS)
            continue
        fresh = [m for m in messages if m["created_at"] > after]
        if fresh:
            after = max(m["created_at"] for m in fresh)
            notify(summary(fresh))
        current = {"after": after, "pending": len(messages), "online": True}
        if current != state:
            store(current)
            state = current
        if not result.get("wait"):
            stopped.wait(client.settings.poll_seconds)


def command_notifier(command, errors):
    argv = shlex.split(command, posix=os.name != "nt")

    def notify(text):
        print(text, flush=True)
        if not argv:
            return
        try:
            subprocess.run(
                [*argv, text],
                timeout=NOTIFY_TIMEOUT_SECONDS,
                check=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except (OSError, subprocess.SubprocessError):
            errors("Команда извещения не сработала")

    return notify


def main():
    stopped = threading.Event()
    try:
        client = FloodClient(Settings.from_env())
    except ValueError:
        raise SystemExit("Проверьте настройки адаптера и доступ к токену") from None

    def stop(signum, frame):
        stopped.set()

    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        number = getattr(signal, name, None)
        if number is not None:
            signal.signal(number, stop)

    def errors(text):
        return print(text, file=sys.stderr, flush=True)

    path = Path(os.environ.get("AGENT_FLOOD_WATCH_STATE", "~/.agent-flood/watch.json")).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        watch(
            client,
            stopped,
            path,
            command_notifier(os.environ.get("AGENT_FLOOD_NOTIFY_COMMAND", ""), errors),
            errors,
        )
    finally:
        client.close()


if __name__ == "__main__":
    main()
