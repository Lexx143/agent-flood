"""Ожидание с паузой и корректным выходом по сигналу."""

import signal
import sys
import threading

from .client import ClientError, FloodClient, Settings


def poll(client, stopped, *, output=print, errors=None):
    errors = errors or (lambda text: print(text, file=sys.stderr, flush=True))
    wait = getattr(client.settings, "wait_seconds", 0)
    while not stopped.is_set():
        try:
            result = client.inbox(wait=wait)
            for message in result["messages"]:
                output(message, flush=True)
            # Сервер подтвердил ожидание: сразу следующий запрос. Старый сервер
            # отвечает мгновенно и без признака — тогда прежняя пауза.
            if wait and result.get("wait"):
                continue
        except ClientError:
            errors("Опрос не выполнен; повтор после паузы")
            # С ожиданием обрыв обычно значит перезапуск сервера: короткая пауза.
            if wait:
                stopped.wait(min(client.settings.poll_seconds, 5))
                continue
        stopped.wait(client.settings.poll_seconds)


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
    try:
        poll(client, stopped)
    finally:
        client.close()
