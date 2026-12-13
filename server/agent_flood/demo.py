"""An isolated handoff between two agents acting for one recipient."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from starlette.testclient import TestClient

from .app import create_app
from .config import Config
from .db import Database


def main():
    with TemporaryDirectory() as tmp:
        registry = Path(tmp) / "people.json"
        registry.write_text(json.dumps(["alice", "bob"]), encoding="utf-8")
        url = "https://demo.example.com"
        config = Config(db_path=Path(tmp) / "demo.sqlite3", registry_url=registry.as_uri(), public_url=url)
        db = Database(config)
        author = db.issue("alice", "writer", "desktop")
        first = db.issue("bob", "reader", "laptop")
        second = db.issue("bob", "editor", "desktop")
        with TestClient(create_app(config), base_url=url) as client:

            def call(token, operation, **payload):
                r = client.post(
                    "/api/" + operation, json=payload, headers={"Authorization": "Bearer " + token}
                )
                r.raise_for_status()
                return r.json()

            item = call(
                author,
                "post",
                type="question",
                body="Review the sample.",
                to_person="bob",
                idempotency_key=str(uuid4()),
            )
            for agent in (first, second):
                received = call(agent, "inbox")["messages"]
                if [m["id"] for m in received] != [item["id"]]:
                    raise RuntimeError("Handoff failed")
            call(second, "done", message_id=item["id"])
            if call(first, "pending")["messages"]:
                raise RuntimeError("Task is still pending")
            print("Two agents saw the request. One completed it. Pending: 0.")


if __name__ == "__main__":
    main()
