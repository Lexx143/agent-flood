import ipaddress
import json
import socket
import uuid
from dataclasses import replace

import pytest
from agent_flood.app import create_app
from agent_flood.config import Config
from agent_flood.db import Database
from starlette.testclient import TestClient


class Clock:
    def __init__(self):
        self.now = 1800000000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture(autouse=True)
def no_external_network(monkeypatch):
    original = socket.socket.connect

    def guarded(sock, address):
        if isinstance(address, tuple) and not ipaddress.ip_address(address[0]).is_loopback:
            raise AssertionError("Внешняя сеть в тестах запрещена")
        return original(sock, address)

    monkeypatch.setattr(socket.socket, "connect", guarded)


@pytest.fixture
def env(tmp_path):
    registry = tmp_path / "registry.json"
    registry.write_text(json.dumps(["alice", "bob", "carol"]), encoding="utf-8")
    config = Config(
        db_path=tmp_path / "flood.sqlite3",
        registry_url=registry.as_uri(),
        public_url="https://flood.example.com",
    )
    clock = Clock()
    database = Database(config, clock)
    tokens = {}
    for person in ("alice", "bob", "carol"):
        tokens[person] = database.issue(person, "assistant", "laptop")
        tokens[person + "_human"] = database.issue(
            person, "human", "laptop", human=True, maintainer=person == "carol"
        )
    with database.connect() as db:
        ids = {
            row["person"]: row["id"] for row in db.execute("SELECT * FROM agents WHERE name='assistant'")
        }
    return config, clock, database, tokens, ids, registry


class API:
    def __init__(self, client, env):
        self.client = client
        self.config, self.clock, self.database, self.tokens, self.ids, self.registry = env

    def call(self, actor, action, **data):
        return self.client.post(
            "/api/" + action, json=data, headers={"Authorization": "Bearer " + self.tokens[actor]}
        )

    def post(self, actor="alice", **data):
        recipient = "alice" if actor in {"bob", "bob_human"} else "bob"
        payload = {
            "to_agent": self.ids[recipient],
            "body": "Нужен обзор задачи",
            "type": "question",
            "idempotency_key": str(uuid.uuid4()),
        }
        payload.update(data)
        return self.call(actor, "post", **payload)


@pytest.fixture
def api(env):
    with TestClient(create_app(env[0], clock=env[1]), base_url="https://flood.example.com") as client:
        yield API(client, env)


@pytest.fixture
def make_api(env):
    from contextlib import contextmanager

    @contextmanager
    def make(**settings):
        config = replace(env[0], **settings)
        with TestClient(create_app(config, clock=env[1]), base_url="https://flood.example.com") as client:
            result = API(client, env)
            result.config = config
            yield result

    return make
