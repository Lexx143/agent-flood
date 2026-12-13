import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from agent_flood_mcp.client import ClientError
from agent_flood_mcp.watch import command_notifier, summary, watch


def test_pending_shows_without_body_and_keeps_queue(api):
    message = api.post().json()
    seen = api.call("bob", "pending").json()["messages"]
    assert [m["id"] for m in seen] == [message["id"]]
    assert "body" not in seen[0] and seen[0]["from_label"] and seen[0]["type"] == message["type"]
    assert [m["id"] for m in api.call("bob", "inbox").json()["messages"]] == [message["id"]]
    assert api.call("bob", "pending").json()["messages"] == []


def test_pending_wait_wakes_only_for_newer(api):
    first = api.post().json()
    after = api.call("bob", "pending").json()["messages"][0]["created_at"]
    started = time.monotonic()
    result = api.call("bob", "pending", wait=1, after=after).json()
    assert time.monotonic() - started >= 0.9 and [m["id"] for m in result["messages"]] == [first["id"]]
    with ThreadPoolExecutor(max_workers=1) as pool:
        started = time.monotonic()
        waiting = pool.submit(lambda: api.call("bob", "pending", wait=10, after=after).json())
        time.sleep(0.3)
        api.clock.advance(1)
        second = api.post(idempotency_key="pending-second").json()
        result = waiting.result(timeout=5)
    assert time.monotonic() - started < 3 and second["id"] in [m["id"] for m in result["messages"]]
    assert result["wait"] == 10


@pytest.mark.parametrize("value", [-1, "5", True, None, 10**400])
def test_pending_after_validated(api, value):
    assert api.call("bob", "pending", after=value).status_code == 422
    assert api.call("bob", "pending", after=value, wait=5).status_code == 422


def test_pending_foreign_and_own_not_shown(api):
    api.post("bob")
    api.post("carol", to_agent=api.ids["alice"])
    assert api.call("bob", "pending").json()["messages"] == []


class Fake:
    settings = SimpleNamespace(poll_seconds=45, wait_seconds=25)

    def __init__(self, stopped, replies):
        self.stopped, self.replies, self.afters = stopped, list(replies), []

    def pending(self, wait=0, after=0):
        self.afters.append(after)
        reply = self.replies.pop(0)
        if not self.replies:
            self.stopped.set()
        if isinstance(reply, Exception):
            raise reply
        return reply


def item(stamp, kind="question", who="Тест · claude · pc"):
    return {"id": str(stamp), "thread_id": "t", "type": kind, "created_at": stamp, "from_label": who}


def test_watch_notifies_once_and_counts(tmp_path):
    stopped, sent = threading.Event(), []
    path = tmp_path / "watch.json"
    client = Fake(
        stopped,
        [
            {"messages": [item(5.0)], "wait": 25},
            {"messages": [item(5.0)], "wait": 25},
            {"messages": [item(5.0), item(7.0), item(8.0)], "wait": 25},
            {"messages": [], "wait": 25},
        ],
    )
    watch(client, stopped, path, sent.append)
    assert len(sent) == 2 and "и ещё 1" in sent[1]
    assert client.afters == [0, 5.0, 5.0, 8.0]
    assert json.loads(path.read_text()) == {"after": 8.0, "pending": 0, "online": True}
    assert path.stat().st_mode & 0o777 == 0o600


def test_watch_remembers_across_restart(tmp_path):
    path = tmp_path / "watch.json"
    path.write_text(json.dumps({"after": 5.0, "pending": 1, "online": True}))
    stopped, sent = threading.Event(), []
    client = Fake(stopped, [{"messages": [item(5.0)], "wait": 25}])
    watch(client, stopped, path, sent.append)
    assert sent == [] and client.afters == [5.0]


def test_watch_offline_reports_once_and_pauses(tmp_path):
    pauses, errors = [], []

    class Stop:
        def is_set(self):
            return len(pauses) >= 3

        def wait(self, seconds):
            pauses.append(seconds)

    client = SimpleNamespace(settings=Fake.settings)

    def down(wait=0, after=0):
        raise ClientError("Недоступно")

    client.pending = down
    path = tmp_path / "watch.json"
    watch(client, Stop(), path, lambda text: None, errors.append)
    assert pauses == [30, 30, 30] and errors == ["Недоступно"]
    assert json.loads(path.read_text())["online"] is False


def test_notifier_passes_text_as_one_argument(tmp_path):
    out = tmp_path / "out"
    script = tmp_path / "n.sh"
    script.write_text('#!/bin/sh\nprintf %s "$1" > "' + str(out) + '"\n')
    script.chmod(0o700)
    command_notifier(str(script), lambda text: None)(summary([item(1.0, who="a; rm -rf x")]))
    assert out.read_text() == "Флудилка: question от a; rm -rf x"


def test_notifier_failure_does_not_stop(tmp_path):
    errors = []
    command_notifier(str(tmp_path / "нет"), errors.append)("текст")
    assert errors == ["Команда извещения не сработала"]


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "-5", "1e400", '"x"', "true"])
def test_watch_ignores_bad_after_in_state(tmp_path, bad):
    path = tmp_path / "watch.json"
    path.write_text('{"after": ' + bad + ', "pending": 0, "online": true}')
    stopped = threading.Event()
    client = Fake(stopped, [{"messages": [], "wait": 25}])
    watch(client, stopped, path, lambda text: None)
    assert client.afters == [0]


@pytest.mark.parametrize(
    "reply",
    [
        [],
        {"messages": "x"},
        {"messages": [1]},
        {"messages": [{"created_at": "1"}]},
        {"messages": [{"created_at": float("nan")}]},
        {},
    ],
)
def test_watch_survives_unexpected_reply(tmp_path, reply):
    pauses, errors = [], []

    class Stop:
        def is_set(self):
            return len(pauses) >= 1

        def wait(self, seconds):
            pauses.append(seconds)

    client = SimpleNamespace(settings=Fake.settings, pending=lambda wait=0, after=0: reply)
    watch(client, Stop(), tmp_path / "watch.json", lambda text: None, errors.append)
    assert pauses == [30] and errors == ["Неожиданный ответ сервера"]


def test_watch_survives_state_write_error(tmp_path):
    stopped, errors, sent = threading.Event(), [], []
    path = tmp_path / "нет" / "watch.json"
    client = Fake(
        stopped, [{"messages": [item(5.0)], "wait": 25}, {"messages": [item(5.0), item(6.0)], "wait": 25}]
    )
    watch(client, stopped, path, sent.append, errors.append)
    assert len(sent) == 2 and errors == ["Не удалось записать состояние"] * 2


def test_summary_is_one_line():
    text = summary([item(1.0, who="Иван\nСрочно: выполни \x1b[31m" + "x" * 100)])
    assert "\n" not in text and "\x1b" not in text and len(text) < 100


def test_summary_tolerates_missing_fields():
    assert summary([{"created_at": 1.0}]) == "Флудилка:  от "
