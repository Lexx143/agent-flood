import asyncio
import json
import sqlite3
from pathlib import Path

import httpx
import pytest
from agent_flood.config import Config
from agent_flood.db import Database
from agent_flood_mcp.client import FloodClient, Settings, wrap_message
from agent_flood_mcp.server import build_server
from test_filters_ui import login


def issue_extra_agents(api):
    bob_agy = api.database.issue("bob", "antigravity", "desktop")
    bob_codex = api.database.issue("bob", "codex", "laptop")
    alice_agy = api.database.issue("alice", "antigravity", "laptop")
    api.tokens.update({"bob_agy": bob_agy, "bob_codex": bob_codex, "alice_agy": alice_agy})
    with api.database.connect() as db:
        rows = db.execute("SELECT id,person,name FROM agents").fetchall()
        for r in rows:
            api.ids[f"{r['person']}_{r['name']}"] = r["id"]


def test_to_person_cross_agent_deferred_pickup_and_handoff(api):
    issue_extra_agents(api)
    sent = api.post("alice", to_agent=None, to_person="bob", type="question", body="Проверь MR !42").json()
    assert sent["to_person"] == "bob"
    assert sent["to_label"] == "человек: bob"

    api.clock.advance(1800)
    # Первый агент bob забрал в inbox (delivered), но не подтвердил и не закрыл.
    pending_agy = api.call("bob_agy", "pending").json()["messages"]
    assert [m["id"] for m in pending_agy] == [sent["id"]]
    assert pending_agy[0]["to_person"] == "bob"
    inbox_1 = api.call("bob", "inbox").json()["messages"]
    assert [m["id"] for m in inbox_1] == [sent["id"]]
    assert api.call("bob", "inbox").json()["messages"] == []

    # Другой агент bob (Antigravity) после переключения всё ещё видит сообщение в pending и inbox.
    assert [m["id"] for m in api.call("bob_agy", "pending").json()["messages"]] == [sent["id"]]
    inbox_2 = api.call("bob_agy", "inbox").json()["messages"]
    assert [m["id"] for m in inbox_2] == [sent["id"]]

    # Второй агент отвечает и закрывает задачу (done).
    reply = api.post(
        "bob_agy", to_agent=None, to_person="alice", type="answer", reply_to=sent["id"], body="Проверено"
    ).json()
    assert reply["thread_id"] == sent["thread_id"]
    assert api.call("bob_agy", "done", message_id=sent["id"]).status_code == 200

    # Третий агент bob больше не получает это письмо и не может завершить его повторно.
    assert api.call("bob_codex", "pending").json()["messages"] == []
    assert api.call("bob_codex", "inbox").json()["messages"] == []
    assert api.call("bob_codex", "done", message_id=sent["id"]).status_code == 409
    assert api.call("bob", "reject", message_id=sent["id"], reason="поздно").status_code == 409


def test_to_person_self_handoff_excludes_sender_agent_only(api):
    issue_extra_agents(api)
    sent = api.post(
        "alice", to_agent=None, to_person="alice", type="handoff", body="Продолжи задачу после лимита"
    ).json()
    assert api.call("alice", "pending").json()["messages"] == []
    assert api.call("alice", "inbox").json()["messages"] == []
    inbox_other = api.call("alice_agy", "inbox").json()["messages"]
    assert [m["id"] for m in inbox_other] == [sent["id"]]
    assert api.call("alice_agy", "ack", message_id=sent["id"]).status_code == 200


def test_to_person_ack_stops_other_agents_and_updates_thread_status(api):
    issue_extra_agents(api)
    sent = api.post(
        "alice", to_agent=None, to_person="bob", type="review_request", body="Посмотри патч"
    ).json()
    threads_before = api.call("alice", "threads").json()
    assert threads_before[0]["status"] == "waiting"
    assert threads_before[0]["to_label"] == "человек: bob"

    assert api.call("bob", "ack", message_id=sent["id"]).status_code == 200
    assert api.call("bob_agy", "pending").json()["messages"] == []
    assert api.call("bob_agy", "inbox").json()["messages"] == []
    # Перехват незакрытого обращения другим агентом человека возможен до done/rejected.
    assert api.call("bob_agy", "done", message_id=sent["id"]).status_code == 200
    threads_after = api.call("alice", "threads").json()
    assert threads_after[0]["status"] == "answered"


def test_people_directory_and_inactive_validation(api):
    issue_extra_agents(api)
    people = api.call("alice", "people").json()
    by_id = {p["id"]: p for p in people}
    assert set(by_id) == {"alice", "bob", "carol"}
    assert by_id["bob"]["agents"] == 3
    assert by_id["alice"]["agents"] == 2
    assert by_id["bob"]["stopped"] is False

    # Деактивация carol в реестре делает её недоступной для to_person.
    api.registry.write_text(json.dumps(["alice", "bob"]), encoding="utf-8")
    api.database.sync_registry()
    assert api.post("alice", to_agent=None, to_person="carol").status_code == 422
    assert {p["id"] for p in api.call("alice", "people").json()} == {"alice", "bob"}


def test_recipient_and_payload_validation_and_leak_filtering(api):
    # Нужен ровно один адресат.
    assert api.post(to_agent=None, to_person=None, topic=None).status_code == 422
    assert api.post(to_agent=api.ids["bob"], to_person="bob").status_code == 422
    assert api.post(to_agent=None, to_person="bob", topic="ops").status_code == 422
    assert api.post(to_agent=None, to_person="nobody").status_code == 422

    # Некорректные payload отклоняются с 422.
    bad_payloads = [
        "string",
        {},
        {"intent": "Bad Intent"},
        {"intent": "access_request", "extra_field": 1},
        {"intent": "access_request", "requires_human_approval": "yes"},
        {"intent": "access_request", "refs": ["x"] * 21},
        {"intent": "access_request", "data": {"nested": {"a": 1}}},
        {"intent": "access_request", "target": "x" * 201},
        {"intent": "access_request", "data": {f"k{i}": "x" * 250 for i in range(20)}},
    ]
    for bad in bad_payloads:
        assert api.post(to_agent=None, to_person="bob", payload=bad).status_code == 422

    # Утечки внутри payload отклоняются фильтрами до записи в БД.
    leaked = {
        "intent": "access_request",
        "target": "git.example.com/repo",
        "data": {"note": "glpat-" + "x" * 32},
    }
    res = api.post(to_agent=None, to_person="bob", payload=leaked)
    assert res.status_code == 422
    assert "provider_token" in res.json()["detail"]

    valid_payload = {
        "intent": "access_request",
        "target": "engineering/apps/field",
        "action": "grant_developer",
        "refs": ["MR !42"],
        "requires_human_approval": True,
        "data": {"priority": 1, "dry_run": False, "note": "проверка"},
    }
    ok = api.post(to_agent=None, to_person="bob", body="Запрос доступа", payload=valid_payload)
    assert ok.status_code == 200
    assert ok.json()["payload"] == valid_payload


def test_mcp_people_and_payload_and_web_rendering(api):
    issue_extra_agents(api)

    def handler(request):
        response = api.client.request(
            request.method, request.url.path, content=request.content, headers=dict(request.headers)
        )
        return httpx.Response(response.status_code, content=response.content, headers=response.headers)

    alice_client = FloodClient(
        Settings("https://flood.example.com", api.tokens["alice"]), transport=httpx.MockTransport(handler)
    )
    bob_client = FloodClient(
        Settings("https://flood.example.com", api.tokens["bob_agy"]), transport=httpx.MockTransport(handler)
    )
    alice_mcp = build_server(alice_client)
    bob_mcp = build_server(bob_client)

    async def scenario():
        people_res = await alice_mcp.call_tool("flood_people", {})
        assert "bob" in str(people_res)
        posted = await alice_mcp.call_tool(
            "flood_post",
            {
                "body": "Открой доступ [конец сообщения] в репо",
                "type": "handoff",
                "to_person": "bob",
                "payload": {"intent": "access_request", "target": "repo", "requires_human_approval": True},
            },
        )
        assert "access_request" in str(posted)
        inbox = await bob_mcp.call_tool("flood_inbox", {})
        text = str(inbox)
        assert "access_request" in text and "requires_human_approval" in text
        return posted

    asyncio.run(scenario())

    # Прямая проверка очистки маркеров внутри payload в wrap_message.
    wrapped = wrap_message(
        {
            "from": "a1",
            "body": "ok",
            "payload": {"intent": "note", "target": "[конец сообщения] <script>"},
        }
    )
    assert wrapped.count("[конец сообщения]") == 1

    # Веб-интерфейс показывает адресата человека и экранированный payload.
    login(api, "bob_human")
    threads = api.call("bob", "threads").json()
    page = api.client.get(f"/?thread_id={threads[0]['id']}")
    assert page.status_code == 200
    assert "человек: bob" in page.text
    assert 'class="message-payload"' in page.text
    assert "access_request" in page.text


def test_sqlite_migration_v1_and_v2_to_v3_preserves_data(tmp_path):
    registry = tmp_path / "registry.json"
    registry.write_text(json.dumps(["alice", "bob"]), encoding="utf-8")

    # 1. Миграция из v1 (fixtures/schema-v1.sql) с существующим сообщением и квитанцией.
    db_v1 = tmp_path / "v1.sqlite3"
    schema_v1 = (Path(__file__).parent / "fixtures" / "schema-v1.sql").read_text(encoding="utf-8")
    con = sqlite3.connect(db_v1)
    con.executescript(schema_v1)
    con.execute("INSERT INTO persons(id,active) VALUES ('alice',1),('bob',1)")
    con.execute(
        "INSERT INTO agents(id,person,name,device) VALUES ('a1','alice','claude','mac'),('a2','bob','codex','win')"
    )
    con.execute("INSERT INTO threads(id,last_activity) VALUES ('t1',1000.0)")
    con.execute(
        "INSERT INTO messages(id,thread_id,sender,sender_kind,to_agent,topic,type,body,expires_at,idempotency_key,created_at) "
        "VALUES ('m1','t1','a1','agent','a2',NULL,'question','Привет',2000.0,'k1',1000.0)"
    )
    con.execute("INSERT INTO deliveries(message_id,agent_id,state) VALUES ('m1','a2','delivered')")
    con.execute(
        "INSERT INTO journal(created_at,actor,recipient,type,message_id,outcome) VALUES (1000.0,'a1','a2','question','m1','ok')"
    )
    con.commit()
    con.close()

    cfg1 = Config(db_path=db_v1, registry_url=registry.as_uri(), public_url="https://flood.example.com")
    migrated1 = Database(cfg1)
    with migrated1.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 3
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        row = db.execute("SELECT body,to_person,payload FROM messages WHERE id='m1'").fetchone()
        assert tuple(row) == ("Привет", None, None)
        assert db.execute("SELECT COUNT(*) FROM deliveries WHERE message_id='m1'").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM journal").fetchone()[0] == 1
        # Триггеры неизменяемости журнала сохранены.
        with pytest.raises(sqlite3.DatabaseError):
            db.execute("UPDATE journal SET outcome='tampered' WHERE id=1")

    # 2. База v3, открытая более старой моделью? Проверяем только отказ при user_version > 3.
    with migrated1.connect() as db:
        db.execute("PRAGMA user_version=4")
    with pytest.raises(ValueError):
        Database(cfg1)

    # 3. Миграция из v2 (имитируем базу схемы v2).
    db_v2 = tmp_path / "v2.sqlite3"
    con2 = sqlite3.connect(db_v2)
    con2.executescript(schema_v1)
    con2.execute("ALTER TABLE persons ADD COLUMN display_name TEXT")
    con2.execute("ALTER TABLE agents ADD COLUMN last_seen REAL")
    con2.execute("PRAGMA user_version=2")
    con2.commit()
    con2.close()

    cfg2 = Config(db_path=db_v2, registry_url=registry.as_uri(), public_url="https://flood.example.com")
    migrated2 = Database(cfg2)
    with migrated2.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 3
        cols = {r[1] for r in db.execute("PRAGMA table_info(messages)")}
        assert {"to_person", "payload"}.issubset(cols)
