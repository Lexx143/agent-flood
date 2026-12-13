"""SQLite, миграция и журнал только для дозаписи."""

import hashlib
import json
import secrets
import sqlite3
import time
import uuid
from contextlib import contextmanager
from urllib.parse import urlparse
from urllib.request import urlopen

from .filters import findings

SCHEMA = """
CREATE TABLE IF NOT EXISTS persons (
 id TEXT PRIMARY KEY, active INTEGER NOT NULL DEFAULT 1,
 maintainer INTEGER NOT NULL DEFAULT 0, stopped INTEGER NOT NULL DEFAULT 0,
 display_name TEXT
);
CREATE TABLE IF NOT EXISTS agents (
 id TEXT PRIMARY KEY, person TEXT NOT NULL REFERENCES persons(id),
 name TEXT NOT NULL, device TEXT NOT NULL, last_seen REAL, UNIQUE(person,name,device)
);
CREATE TABLE IF NOT EXISTS tokens (
 id TEXT PRIMARY KEY, token_hash TEXT UNIQUE NOT NULL,
 agent_id TEXT NOT NULL REFERENCES agents(id), kind TEXT NOT NULL CHECK(kind IN ('agent','human')),
 revoked INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
INSERT OR IGNORE INTO settings VALUES ('global_stop','0');
CREATE TABLE IF NOT EXISTS threads (
 id TEXT PRIMARY KEY, last_activity REAL NOT NULL, agent_streak INTEGER NOT NULL DEFAULT 0,
 closed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS messages (
 id TEXT PRIMARY KEY, thread_id TEXT NOT NULL REFERENCES threads(id),
 sender TEXT NOT NULL REFERENCES agents(id), sender_kind TEXT NOT NULL,
 to_agent TEXT REFERENCES agents(id), to_person TEXT REFERENCES persons(id),
 topic TEXT, type TEXT NOT NULL, body TEXT NOT NULL, payload TEXT,
 reply_to TEXT REFERENCES messages(id), expires_at REAL NOT NULL,
 idempotency_key TEXT NOT NULL, created_at REAL NOT NULL, cancelled INTEGER NOT NULL DEFAULT 0,
 on_behalf TEXT, UNIQUE(sender,idempotency_key),
 CHECK((to_agent IS NOT NULL) + (to_person IS NOT NULL) + (topic IS NOT NULL) = 1)
);
CREATE INDEX IF NOT EXISTS messages_thread ON messages(thread_id,created_at);
CREATE INDEX IF NOT EXISTS messages_recipient ON messages(to_agent,expires_at);
CREATE INDEX IF NOT EXISTS messages_person ON messages(to_person,expires_at);
CREATE INDEX IF NOT EXISTS messages_rate ON messages(sender,created_at);
CREATE TABLE IF NOT EXISTS subscriptions (
 agent_id TEXT NOT NULL REFERENCES agents(id), topic TEXT NOT NULL, PRIMARY KEY(agent_id,topic)
);
CREATE TABLE IF NOT EXISTS inbox_batches (
 agent_id TEXT NOT NULL REFERENCES agents(id), delivery_key TEXT NOT NULL,
 PRIMARY KEY(agent_id,delivery_key)
);
CREATE TABLE IF NOT EXISTS deliveries (
 message_id TEXT NOT NULL REFERENCES messages(id), agent_id TEXT NOT NULL REFERENCES agents(id),
 state TEXT NOT NULL CHECK(state IN ('delivered','read','accepted','done','rejected')),
 delivery_key TEXT, reason TEXT, PRIMARY KEY(message_id,agent_id)
);
CREATE TABLE IF NOT EXISTS claims (
 task_key TEXT PRIMARY KEY, agent_id TEXT NOT NULL REFERENCES agents(id), expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
 session_hash TEXT PRIMARY KEY, token_id TEXT NOT NULL REFERENCES tokens(id),
 csrf TEXT NOT NULL, expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS journal (
 id INTEGER PRIMARY KEY AUTOINCREMENT, created_at REAL NOT NULL,
 actor TEXT NOT NULL, recipient TEXT, type TEXT NOT NULL,
 message_id TEXT, on_behalf TEXT, outcome TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS journal_no_update BEFORE UPDATE ON journal
 BEGIN SELECT RAISE(ABORT, 'Журнал: UPDATE запрещён'); END;
CREATE TRIGGER IF NOT EXISTS journal_no_delete BEFORE DELETE ON journal
 BEGIN SELECT RAISE(ABORT, 'Журнал: DELETE запрещён'); END;
CREATE TRIGGER IF NOT EXISTS journal_no_replace BEFORE INSERT ON journal
 WHEN EXISTS (SELECT 1 FROM journal WHERE id=NEW.id)
 BEGIN SELECT RAISE(ABORT, 'Журнал: замена запрещена'); END;
"""


class APIError(Exception):
    def __init__(self, status: int, detail: str, *, code: str = "refused", extra=None):
        self.status = status
        self.detail = detail
        self.code = code
        self.extra = extra or {}


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def new_id() -> str:
    return str(uuid.uuid4())


def load_registry(url: str) -> list[dict]:
    parsed = urlparse(url)
    if parsed.scheme not in {"file", "https"} or (parsed.scheme == "file" and parsed.netloc):
        raise ValueError("Реестр: нужен локальный file или https")
    with urlopen(url, timeout=10) as response:
        if parsed.scheme == "https" and urlparse(response.geturl()).scheme != "https":
            raise ValueError("Реестр: перенаправление без HTTPS запрещено")
        raw = response.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError("Реестр слишком большой")
    data = json.loads(raw)
    if not isinstance(data, list):
        raise ValueError("Реестр: нужен список участников")
    people = {}
    for entry in data:
        if isinstance(entry, str):
            entry = {"id": entry}
        if not isinstance(entry, dict) or set(entry) - {"id", "name"} or "id" not in entry:
            raise ValueError("Реестр: нужен id или объект id/name")
        if any(not isinstance(v, str) or not v.strip() or len(v) > 200 for v in entry.values()):
            raise ValueError("Реестр: некорректные id/name")
        person = {"id": entry["id"], "name": entry.get("name")}
        if person["id"] in people and people[person["id"]] != person:
            raise ValueError("Реестр: конфликт имён одного id")
        people[person["id"]] = person
    return list(people.values())


def split_schema(script):
    """Схема по одной инструкции: executescript сам закрыл бы нашу транзакцию."""
    statement = ""
    for line in script.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            yield statement.strip()
            statement = ""


class Database:
    def __init__(self, config, clock=time.time):
        self.config = config
        self.clock = clock
        config.db_path.parent.mkdir(parents=True, exist_ok=True)
        for attempt in range(50):
            try:
                with self.connect() as db:
                    if db.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
                        db.execute("PRAGMA journal_mode=WAL")
                    # SQLite игнорирует переключение foreign_keys внутри активной транзакции.
                    db.execute("PRAGMA foreign_keys=OFF")
                    # Версию читаем под той же блокировкой, что и миграцию: иначе два процесса
                    # одновременно увидят старую версию и второй повторит миграцию.
                    db.execute("BEGIN IMMEDIATE")
                    try:
                        version = db.execute("PRAGMA user_version").fetchone()[0]
                        if version > 3:
                            raise ValueError("База новее программы")
                        if version == 1:
                            db.execute("ALTER TABLE persons ADD COLUMN display_name TEXT")
                            db.execute("ALTER TABLE agents ADD COLUMN last_seen REAL")
                        if version in (1, 2):
                            db.execute(
                                "CREATE TABLE messages_v3 ("
                                "id TEXT PRIMARY KEY, thread_id TEXT NOT NULL REFERENCES threads(id),"
                                "sender TEXT NOT NULL REFERENCES agents(id), sender_kind TEXT NOT NULL,"
                                "to_agent TEXT REFERENCES agents(id), to_person TEXT REFERENCES persons(id),"
                                "topic TEXT, type TEXT NOT NULL, body TEXT NOT NULL, payload TEXT,"
                                "reply_to TEXT REFERENCES messages_v3(id), expires_at REAL NOT NULL,"
                                "idempotency_key TEXT NOT NULL, created_at REAL NOT NULL,"
                                "cancelled INTEGER NOT NULL DEFAULT 0, on_behalf TEXT,"
                                "UNIQUE(sender,idempotency_key),"
                                "CHECK((to_agent IS NOT NULL) + (to_person IS NOT NULL) + (topic IS NOT NULL) = 1))"
                            )
                            db.execute(
                                "INSERT INTO messages_v3("
                                "id,thread_id,sender,sender_kind,to_agent,to_person,topic,type,body,payload,"
                                "reply_to,expires_at,idempotency_key,created_at,cancelled,on_behalf) "
                                "SELECT id,thread_id,sender,sender_kind,to_agent,NULL,topic,type,body,NULL,"
                                "reply_to,expires_at,idempotency_key,created_at,cancelled,on_behalf FROM messages"
                            )
                            db.execute("DROP TABLE messages")
                            db.execute("ALTER TABLE messages_v3 RENAME TO messages")
                        for statement in split_schema(SCHEMA):
                            db.execute(statement)
                        db.execute("PRAGMA user_version=3")
                        db.execute("COMMIT")
                    except BaseException:
                        if db.in_transaction:
                            db.execute("ROLLBACK")
                        raise
                    finally:
                        db.execute("PRAGMA foreign_keys=ON")
                    if db.execute("PRAGMA foreign_key_check").fetchall():
                        raise ValueError("Нарушена целостность базы данных")
                break
            except sqlite3.OperationalError as exc:
                msg = str(exc).lower()
                if attempt < 49 and ("locked" in msg or "busy" in msg):
                    time.sleep(0.05)
                    continue
                raise

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.config.db_path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            yield db
        finally:
            db.close()

    @contextmanager
    def transaction(self):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise

    def journal(self, db, actor, kind, outcome="ok", recipient=None, message_id=None, on_behalf=None):
        db.execute(
            "INSERT INTO journal(created_at,actor,recipient,type,message_id,on_behalf,outcome) VALUES (?,?,?,?,?,?,?)",
            (self.clock(), actor, recipient, kind, message_id, on_behalf, outcome),
        )

    def sync_registry(self):
        people = load_registry(self.config.registry_url)
        if any(
            findings(value, self.config.allowed_email_domains)
            for p in people
            for value in (p["id"], p["name"])
            if value is not None
        ):
            raise ValueError("Реестр: id/name содержит запрещённые данные")
        with self.transaction() as db:
            db.execute("UPDATE persons SET active=0")
            for person in people:
                db.execute(
                    "INSERT INTO persons(id,active,display_name) VALUES (?,1,?) "
                    "ON CONFLICT(id) DO UPDATE SET active=1,display_name=excluded.display_name",
                    (person["id"], person["name"]),
                )
            result = db.execute(
                "UPDATE tokens SET revoked=1 WHERE revoked=0 AND agent_id IN "
                "(SELECT a.id FROM agents a JOIN persons p ON p.id=a.person WHERE p.active=0)"
            ).rowcount
            self.journal(db, "registry", "registry_sync")
        return result

    def issue(self, person, agent, device, human=False, maintainer=False):
        if maintainer and not human:
            raise ValueError("Мейнтейнеру нужен human-токен")
        for value in (person, agent, device):
            if (
                not isinstance(value, str)
                or not value.strip()
                or len(value) > 200
                or findings(value, self.config.allowed_email_domains)
            ):
                raise ValueError("Недопустимые данные участника")
        self.sync_registry()
        token = "flood_" + secrets.token_urlsafe(32)
        with self.transaction() as db:
            row = db.execute("SELECT * FROM persons WHERE id=? AND active=1", (person,)).fetchone()
            if row is None:
                raise ValueError("Человека нет в реестре")
            if maintainer:
                db.execute("UPDATE persons SET maintainer=1 WHERE id=?", (person,))
            db.execute(
                "INSERT OR IGNORE INTO agents(id,person,name,device) VALUES (?,?,?,?)",
                (new_id(), person, agent, device),
            )
            agent_id = db.execute(
                "SELECT id FROM agents WHERE person=? AND name=? AND device=?", (person, agent, device)
            ).fetchone()[0]
            # Человек и агент — разные участники: иначе просмотр страницы забирает очередь агента.
            if db.execute(
                "SELECT 1 FROM tokens WHERE agent_id=? AND kind!=?",
                (agent_id, "human" if human else "agent"),
            ).fetchone():
                raise ValueError("У этого агента уже есть токен другого вида; выберите другое имя")
            token_id = new_id()
            db.execute(
                "INSERT INTO tokens VALUES (?,?,?,?,0,?)",
                (token_id, digest(token), agent_id, "human" if human else "agent", self.clock()),
            )
            self.journal(db, agent_id, "token_issue", recipient=token_id)
        return token

    def revoke(self, token_id):
        with self.transaction() as db:
            if not db.execute("UPDATE tokens SET revoked=1 WHERE id=?", (token_id,)).rowcount:
                raise ValueError("Токен не найден")
            self.journal(db, "admin", "token_revoke", recipient=token_id)

    def list_tokens(self):
        with self.connect() as db:
            return [
                dict(r)
                for r in db.execute(
                    "SELECT t.id,t.agent_id,a.person,a.name AS agent,a.device,t.kind,t.revoked,t.created_at "
                    "FROM tokens t JOIN agents a ON a.id=t.agent_id ORDER BY t.created_at"
                )
            ]

    def authenticate(self, db, token, *, hashed=False):
        row = db.execute(
            "SELECT t.id AS token_id,t.kind,a.*,p.display_name,p.maintainer,p.stopped FROM tokens t "
            "JOIN agents a ON a.id=t.agent_id JOIN persons p ON p.id=a.person "
            "WHERE t.token_hash=? AND t.revoked=0 AND p.active=1",
            (token if hashed else digest(token),),
        ).fetchone()
        if row is None:
            raise APIError(401, "Токен недействителен")
        return dict(row)

    def admin_stop(self, enabled):
        with self.transaction() as db:
            db.execute("UPDATE settings SET value=? WHERE key='global_stop'", (str(int(enabled)),))
            self.journal(db, "admin", "global_stop" if enabled else "global_resume")
