import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from agent_flood_mcp.client import ClientError
from agent_flood_mcp.poll import poll


def test_wait_returns_on_new_message(api):
    with ThreadPoolExecutor(max_workers=1) as pool:
        started = time.monotonic()
        waiting = pool.submit(lambda: api.call("bob", "inbox", wait=10).json())
        time.sleep(0.3)
        message = api.post().json()
        result = waiting.result(timeout=5)
    assert time.monotonic() - started < 3
    assert [m["id"] for m in result["messages"]] == [message["id"]]
    assert result["wait"] == 10


def test_wait_times_out_empty_and_next_call_delivers(api):
    started = time.monotonic()
    result = api.call("bob", "inbox", wait=1).json()
    assert result["messages"] == [] and 0.9 <= time.monotonic() - started < 3
    message = api.post().json()
    assert [m["id"] for m in api.call("bob", "inbox", wait=1).json()["messages"]] == [message["id"]]


def test_wait_replay_key_answers_at_once(api):
    message = api.post().json()
    api.call("bob", "inbox", delivery_key="batch-one")
    started = time.monotonic()
    replay = api.call("bob", "inbox", delivery_key="batch-one", wait=10).json()
    assert time.monotonic() - started < 2
    assert [m["id"] for m in replay["messages"]] == [message["id"]]


def test_wait_ignores_own_and_foreign_messages(api):
    with ThreadPoolExecutor(max_workers=1) as pool:
        waiting = pool.submit(lambda: api.call("bob", "inbox", wait=1.5).json())
        time.sleep(0.2)
        api.post("bob")
        api.post("carol", to_agent=api.ids["alice"])
        assert waiting.result(timeout=5)["messages"] == []


@pytest.mark.parametrize("value", [-1, 26, "5", True, None])
def test_wait_validated(api, value):
    assert api.call("bob", "inbox", wait=value).status_code == 422


def test_wait_bad_token_refused(api):
    response = api.client.post(
        "/api/inbox", json={"wait": 5}, headers={"Authorization": "Bearer flood_wrong"}
    )
    assert response.status_code == 401


def test_waiters_per_token_limited(api):
    with ThreadPoolExecutor(max_workers=5) as pool:
        codes = list(pool.map(lambda _: api.call("bob", "inbox", wait=2).status_code, range(5)))
    assert sorted(codes) == [200, 200, 200, 200, 429]


def test_poll_without_pause_when_server_waits():
    stopped = threading.Event()
    calls = []

    class Client:
        settings = SimpleNamespace(poll_seconds=60, wait_seconds=25)

        def inbox(self, wait=0):
            calls.append(wait)
            if len(calls) == 3:
                stopped.set()
            return {"messages": [], "wait": wait}

    started = time.monotonic()
    poll(Client(), stopped, output=lambda *a, **k: None, errors=lambda text: None)
    assert calls == [25, 25, 25] and time.monotonic() - started < 2


def test_poll_pauses_with_old_server():
    pauses = []

    class Stop:
        def is_set(self):
            return len(pauses) >= 2

        def wait(self, seconds):
            pauses.append(seconds)

    class Client:
        settings = SimpleNamespace(poll_seconds=45, wait_seconds=25)

        def inbox(self, wait=0):
            return {"messages": []}

    poll(Client(), Stop(), output=lambda *a, **k: None, errors=lambda text: None)
    assert pauses == [45, 45]


@pytest.mark.parametrize("key", ["", "x" * 300])
def test_wait_bad_key_refused_at_once(api, key):
    started = time.monotonic()
    assert api.call("bob", "inbox", delivery_key=key, wait=5).status_code == 422
    assert time.monotonic() - started < 2


def test_poll_short_pause_after_error_with_wait():
    pauses = []

    class Stop:
        def is_set(self):
            return len(pauses) >= 2

        def wait(self, seconds):
            pauses.append(seconds)

    class Client:
        settings = SimpleNamespace(poll_seconds=45, wait_seconds=25)

        def inbox(self, wait=0):
            raise ClientError("Недоступно")

    poll(Client(), Stop(), output=lambda *a, **k: None, errors=lambda text: None)
    assert pauses == [5, 5]
