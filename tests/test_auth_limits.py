import json
import sqlite3

import pytest
from agent_flood.db import digest


def test_identity_and_foreign_rights(api):
    result = api.post(**{"from": api.ids["carol"]}).json()
    assert result["from"] == api.ids["alice"]
    for action in ("ack", "done", "reject", "cancel"):
        assert api.call("carol", action, message_id=result["id"]).status_code == 403
    assert api.call("alice_human", "stop", agent_id=api.ids["bob"], enabled=True).status_code == 403
    assert api.call("alice", "stop", enabled=True).status_code == 403
    assert api.call("alice_human", "stop", scope="global", enabled=True).status_code == 403


def test_revoke_and_registry(api):
    token_row = next(r for r in api.database.list_tokens() if r["agent_id"] == api.ids["alice"])
    api.database.revoke(token_row["id"])
    assert api.call("alice", "inbox").status_code == 401
    api.registry.write_text(json.dumps(["alice", "carol"]), encoding="utf-8")
    assert api.database.sync_registry() == 2
    assert api.call("bob", "inbox").status_code == 401
    assert api.call("bob_human", "threads").status_code == 401
    with pytest.raises(ValueError):
        api.database.issue("bob", "assistant", "laptop")
    api.registry.write_text(json.dumps(["alice", "bob", "carol"]), encoding="utf-8")
    api.database.sync_registry()
    assert api.call("bob", "inbox").status_code == 401


def test_tokens_only_hashes(api):
    with api.database.connect() as db:
        rows = [dict(r) for r in db.execute("SELECT * FROM tokens")]
        dump = "\n".join(db.iterdump())
    for token in api.tokens.values():
        assert token not in dump
        assert any(r["token_hash"] == digest(token) for r in rows)
    assert "token_hash" not in json.dumps(api.database.list_tokens())


def test_rate_limit(make_api):
    with make_api(rate_per_hour=2) as api:
        assert api.post().status_code == 200
        assert api.post().status_code == 200
        assert api.post().status_code == 429
        api.clock.advance(3601)
        assert api.post().status_code == 200


def test_thread_limit_and_human_reset(make_api):
    with make_api(thread_limit=2) as api:
        thread = api.post().json()["thread_id"]
        assert api.post(thread_id=thread).status_code == 200
        assert api.post(thread_id=thread).status_code == 409
        assert api.post("alice_human", thread_id=thread).status_code == 200
        assert api.post(thread_id=thread).status_code == 200


def test_ttl_and_idle(make_api):
    with make_api(ttl_hours=1, thread_idle_hours=2) as api:
        message = api.post(ttl_hours=0.5).json()
        capped = api.post(ttl_hours=100).json()
        assert capped["expires_at"] == api.clock() + 3600
        api.clock.advance(1801)
        ids = [m["id"] for m in api.call("bob", "inbox").json()["messages"]]
        assert message["id"] not in ids
        assert api.call("bob", "done", message_id=message["id"]).status_code == 409
        api.clock.advance(5400)
        assert api.post(thread_id=message["thread_id"]).status_code == 409
        assert all(t["closed"] for t in api.call("alice", "threads").json())


def test_own_and_global_stop(api):
    message = api.post("bob", to_agent=api.ids["alice"]).json()
    assert api.call("alice_human", "stop", enabled=True).status_code == 200
    assert api.post().status_code == 423
    assert api.call("alice", "ack", message_id=message["id"]).status_code == 423
    assert api.call("alice", "claim", task_key="task-one").status_code == 423
    assert api.call("alice", "inbox").status_code == 200
    assert api.post("bob").status_code == 200
    assert api.call("alice_human", "stop", enabled=False).status_code == 200
    assert api.post().status_code == 200
    assert api.call("carol_human", "stop", scope="global", enabled=True).status_code == 200
    for actor in ("alice", "bob", "carol", "alice_human", "carol_human"):
        assert api.post(actor).status_code == 423
        assert api.call(actor, "subscribe", topic="support").status_code == 423
        assert api.call(actor, "threads").status_code == 200
    # Свой стоп работает и при общем; запись всё равно закрыта общим стопом.
    assert api.call("alice_human", "stop", enabled=True).status_code == 200
    assert api.call("alice_human", "stop", enabled=False).status_code == 200
    assert api.post().status_code == 423
    assert api.call("alice_human", "stop", scope="global", enabled=False).status_code == 403
    assert api.call("carol_human", "stop", scope="global", enabled=False).status_code == 200
    assert api.post().status_code == 200
    with api.database.connect() as db:
        kinds = {r[0] for r in db.execute("SELECT type FROM journal")}
    assert {"own_stop", "own_resume", "global_stop", "global_resume"} <= kinds


def test_journal_immutable(api):
    api.post()
    with api.database.connect() as db:
        for statement in ("UPDATE journal SET outcome='changed'", "DELETE FROM journal"):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(statement)
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                "INSERT OR REPLACE INTO journal(id,created_at,actor,type,outcome) "
                "SELECT id,created_at,actor,type,'changed' FROM journal LIMIT 1"
            )


def test_bad_requests_and_health(api):
    assert api.client.get("/healthz").json() == {"status": "ok"}
    assert api.client.post("/api/inbox", json={}).status_code == 401
    for payload in ("[]", "null", "{"):
        assert api.client.post("/api/post", content=payload).status_code == 422
    assert api.client.post("/api/post", content="x" * 50000).status_code == 413


def test_human_and_agent_tokens_never_share_agent(api):
    import pytest

    with pytest.raises(ValueError):
        api.database.issue("alice", "assistant", "laptop", human=True)
    with pytest.raises(ValueError):
        api.database.issue("alice", "human", "laptop")


def test_reply_only_to_addressed(api):
    to_bob = api.post("alice").json()
    assert api.post("carol", reply_to=to_bob["id"], to_agent=api.ids["alice"]).status_code == 403
    assert api.post("bob", reply_to=to_bob["id"], to_agent=api.ids["alice"]).status_code == 200
