from concurrent.futures import ThreadPoolExecutor

from agent_flood.app import create_app
from starlette.testclient import TestClient


def test_sleep_then_receive_once(api):
    message = api.post().json()
    api.clock.advance(3600)
    inbox = api.call("bob", "inbox").json()["messages"]
    assert [m["id"] for m in inbox] == [message["id"]]
    assert inbox[0]["states"] == [{"agent_id": api.ids["bob"], "state": "delivered"}]
    assert api.call("bob", "inbox").json()["messages"] == []


def test_idempotency_and_lost_response(api):
    first = api.post(idempotency_key="request-one").json()
    duplicate = api.post(idempotency_key="request-one").json()
    assert first["id"] == duplicate["id"]
    inbox = api.call("bob", "inbox", delivery_key="batch-one").json()
    api.call("bob", "ack", message_id=first["id"])
    assert (
        api.call("bob", "inbox", delivery_key="batch-one").json()["messages"][0]["states"][0]["state"]
        == "accepted"
    )
    assert inbox["messages"][0]["id"] == first["id"]
    assert api.call("bob", "inbox").json()["messages"] == []
    with api.database.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM journal WHERE type='delivered'").fetchone()[0] == 1


def test_concurrent_post_and_delivery(api):
    with ThreadPoolExecutor(max_workers=4) as pool:
        ids = list(pool.map(lambda _: api.post(idempotency_key="same-request").json()["id"], range(8)))
        batches = list(pool.map(lambda _: api.call("bob", "inbox").json()["messages"], range(4)))
    assert len(set(ids)) == 1
    assert sum(map(len, batches)) == 1


def test_restart_queue_states_journal(env):
    from conftest import API

    with TestClient(create_app(env[0], clock=env[1]), base_url="https://flood.example.com") as client:
        api = API(client, env)
        first = api.post().json()
        api.call("bob", "ack", message_id=first["id"])
        waiting = api.post().json()
        with api.database.connect() as db:
            entries = db.execute("SELECT COUNT(*) FROM journal").fetchone()[0]
    with TestClient(create_app(env[0], clock=env[1]), base_url="https://flood.example.com") as client:
        api = API(client, env)
        assert [m["id"] for m in api.call("bob", "inbox").json()["messages"]] == [waiting["id"]]
        state = api.call("bob", "thread", thread_id=first["thread_id"]).json()["messages"][0]["states"]
        assert state[0]["state"] == "accepted"
        with api.database.connect() as db:
            assert db.execute("SELECT COUNT(*) FROM journal").fetchone()[0] >= entries
            assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_cancel_and_done(api):
    cancelled = api.post().json()
    assert api.call("alice", "cancel", message_id=cancelled["id"]).status_code == 200
    assert api.call("bob", "inbox").json()["messages"] == []
    assert api.call("bob", "done", message_id=cancelled["id"]).status_code == 409
    completed = api.post().json()
    assert api.call("bob", "done", message_id=completed["id"]).status_code == 200
    assert api.call("alice", "cancel", message_id=completed["id"]).status_code == 409
    assert api.call("bob", "reject", message_id=completed["id"]).status_code == 409
    assert api.call("bob", "ack", message_id=completed["id"]).status_code == 409


def test_topics_and_read(api):
    assert api.call("bob", "subscribe", topic="support").status_code == 200
    message = api.post(to_agent=None, topic="support").json()
    assert api.call("alice", "inbox").json()["messages"] == []
    assert api.call("carol", "inbox").json()["messages"] == []
    assert api.call("carol", "ack", message_id=message["id"]).status_code == 403
    assert len(api.call("bob", "inbox").json()["messages"]) == 1
    result = api.call("bob", "thread", thread_id=message["thread_id"]).json()
    assert result["messages"][0]["states"][0]["state"] == "read"
    assert api.call("bob", "ack", message_id=message["id"]).status_code == 200
    assert api.call("bob", "done", message_id=message["id"]).status_code == 200


def test_claim_conflict_expiry_and_release(api):
    claim = api.call("alice", "claim", task_key="task-one", ttl_hours=1).json()
    conflict = api.call("bob", "claim", task_key="task-one")
    assert conflict.status_code == 409
    assert conflict.json()["owner"] == api.ids["alice"]
    assert conflict.json()["expires_at"] == claim["expires_at"]
    assert api.call("bob", "release", task_key="task-one").status_code == 403
    api.clock.advance(3601)
    assert api.call("bob", "claim", task_key="task-one").status_code == 200
    assert api.call("bob", "release", task_key="task-one").status_code == 200


def test_validation(api):
    assert api.post(to_agent=None).status_code == 422
    assert api.post(topic="support").status_code == 422
    assert api.post(body=" ").status_code == 422
    assert api.post(body="я" * 8001).status_code == 422
    assert api.post(type="execute").status_code == 422
    assert api.post(ttl_hours=-1).status_code == 422
    assert api.post(expires_at="вчера").status_code == 422
    assert api.post(expires_at="2020-01-01T00:00:00Z").status_code == 422
    assert api.post(to_agent=api.ids["alice"]).status_code == 422
    own = api.post().json()
    assert api.post(reply_to=own["id"], to_agent=api.ids["alice"]).status_code == 422
    assert api.post(reply_to=own["id"]).status_code == 422


def test_reply_thread_and_reject(api):
    first = api.post().json()
    reply = api.post("bob", to_agent=api.ids["alice"], type="answer", reply_to=first["id"]).json()
    assert reply["thread_id"] == first["thread_id"]
    assert api.call("alice", "reject", message_id=reply["id"], reason="Нужны детали").status_code == 200
    states = api.call("bob", "thread", thread_id=first["thread_id"]).json()["messages"][1]["states"]
    assert states[0]["reason"] == "Нужны детали"
    assert api.call("alice", "reject", message_id=reply["id"]).status_code == 200
