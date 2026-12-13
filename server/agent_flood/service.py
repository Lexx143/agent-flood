"""Права, очередь и переходы состояний в одной транзакции."""

import json
import math
import re
from datetime import datetime

from .db import APIError, digest, new_id
from .filters import findings

TYPES = {"question", "answer", "offer", "claim", "handoff", "review_request", "review", "note"}
# Недоставленные агенту: не свои, живые; лично агенту, его человеку (пока не принято/закрыто любым агентом этого человека) или в тему подписки.
UNDELIVERED = (
    "m.sender!=? AND m.cancelled=0 AND m.expires_at>? "
    "AND (m.to_agent=? "
    "OR (m.to_person=? AND NOT EXISTS ("
    "SELECT 1 FROM deliveries dp JOIN agents ap ON ap.id=dp.agent_id "
    "WHERE dp.message_id=m.id AND ap.person=? AND dp.state IN ('accepted','done','rejected'))) "
    "OR m.topic IN (SELECT topic FROM subscriptions WHERE agent_id=?)) "
    "AND NOT EXISTS (SELECT 1 FROM deliveries d WHERE d.message_id=m.id AND d.agent_id=?)"
)
READ_ACTIONS = {
    "inbox",
    "pending",
    "thread",
    "threads",
    "me",
    "agents",
    "people",
    "overview",
    "thread_view",
}
REQUEST_TYPES = {"question", "review_request", "offer", "handoff"}
INTENT_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
PAYLOAD_KEYS = {"intent", "target", "action", "refs", "requires_human_approval", "data"}
MAX_PAYLOAD_BYTES = 4096


def agent_label(person, display_name, agent, device):
    return f"{display_name or person} · {agent} · {device}"


def text(data, key, *, required=True, limit=200):
    value = data.get(key)
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise APIError(422, f"Некорректное поле {key}")
    return value


def payload_strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from payload_strings(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str):
                yield key
            yield from payload_strings(item)


def validate_payload(value):
    if value is None:
        return None
    if not isinstance(value, dict):
        raise APIError(422, "payload: нужен JSON-объект")
    unknown = set(value) - PAYLOAD_KEYS
    if unknown:
        raise APIError(422, "payload: неизвестные поля")
    intent = value.get("intent")
    if not isinstance(intent, str) or not INTENT_RE.fullmatch(intent):
        raise APIError(422, "payload.intent: нужен краткий идентификатор латиницей")
    cleaned = {"intent": intent}
    if "target" in value and value["target"] is not None:
        target = value["target"]
        if not isinstance(target, str) or not target.strip() or len(target) > 200:
            raise APIError(422, "payload.target: некорректное значение")
        cleaned["target"] = target
    if "action" in value and value["action"] is not None:
        action = value["action"]
        if not isinstance(action, str) or not action.strip() or len(action) > 100:
            raise APIError(422, "payload.action: некорректное значение")
        cleaned["action"] = action
    if "refs" in value and value["refs"] is not None:
        refs = value["refs"]
        if (
            not isinstance(refs, list)
            or len(refs) > 20
            or not all(isinstance(r, str) and r.strip() and len(r) <= 200 for r in refs)
        ):
            raise APIError(422, "payload.refs: нужен список до 20 строк")
        cleaned["refs"] = refs
    if "requires_human_approval" in value and value["requires_human_approval"] is not None:
        if not isinstance(value["requires_human_approval"], bool):
            raise APIError(422, "payload.requires_human_approval: нужен boolean")
        cleaned["requires_human_approval"] = value["requires_human_approval"]
    if "data" in value and value["data"] is not None:
        extra = value["data"]
        if not isinstance(extra, dict) or len(extra) > 20:
            raise APIError(422, "payload.data: нужен объект до 20 полей")
        clean_extra = {}
        for k, v in extra.items():
            if not isinstance(k, str) or not k.strip() or len(k) > 64:
                raise APIError(422, "payload.data: некорректный ключ")
            if isinstance(v, bool) or v is None or isinstance(v, int):
                clean_extra[k] = v
            elif isinstance(v, float):
                if not math.isfinite(v):
                    raise APIError(422, "payload.data: некорректное число")
                clean_extra[k] = v
            elif isinstance(v, str) and len(v) <= 300:
                clean_extra[k] = v
            else:
                raise APIError(422, "payload.data: допустимы только скалярные значения")
        cleaned["data"] = clean_extra
    serialized = json.dumps(cleaned, ensure_ascii=False, separators=(",", ":"))
    if len(serialized.encode("utf-8")) > MAX_PAYLOAD_BYTES:
        raise APIError(422, "payload: превышен предел размера")
    return serialized


def positive_number(value):
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        raise APIError(422, "Нужен положительный срок")
    return value


def subject(body):
    line = (body.strip().splitlines() or [""])[0]
    return line if len(line) <= 90 else line[:89].rstrip() + "…"


class Service:
    def __init__(self, database):
        self.database = database
        self.config = database.config

    def execute(self, token, action, data=None, *, session=False):
        data = data or {}
        error = None
        result = None
        with self.database.transaction() as db:
            if session:
                row = db.execute(
                    "SELECT t.token_hash FROM sessions s JOIN tokens t ON t.id=s.token_id "
                    "WHERE s.session_hash=? AND s.expires_at>?",
                    (digest(token), self.database.clock()),
                ).fetchone()
                if row is None:
                    raise APIError(401, "Сессия недействительна")
                actor = self.database.authenticate(db, row[0], hashed=True)
                if actor["kind"] != "human":
                    raise APIError(403, "Нужен human-токен")
            else:
                actor = self.database.authenticate(db, token)
            db.execute("SAVEPOINT operation")
            try:
                if action not in READ_ACTIONS and action != "stop":
                    self.check_writes(db, actor)
                # Не сохраняем произвольные поля, в том числе поддельный from.
                checked = {
                    k: v
                    for k, v in data.items()
                    if k
                    in {
                        "body",
                        "on_behalf",
                        "topic",
                        "to_agent",
                        "to_person",
                        "thread_id",
                        "reply_to",
                        "idempotency_key",
                        "delivery_key",
                        "message_id",
                        "task_key",
                        "reason",
                        "agent_id",
                    }
                }
                strings = [v for v in checked.values() if isinstance(v, str)]
                if "payload" in data and data["payload"] is not None:
                    strings.extend(payload_strings(data["payload"]))
                kinds = sorted(
                    {kind for v in strings for kind in findings(v, self.config.allowed_email_domains)}
                )
                if kinds:
                    raise APIError(
                        422, "Запрещённые данные: " + ", ".join(kinds), code="filter:" + ",".join(kinds)
                    )
                method = getattr(self, f"do_{action}", None)
                if method is None:
                    raise APIError(404, "Действие не найдено")
                now = self.database.clock()
                db.execute(
                    "UPDATE agents SET last_seen=? WHERE id=? AND (last_seen IS NULL OR last_seen<=?)",
                    (now, actor["id"], now - 60),
                )
                result = method(db, actor, data)
            except APIError as exc:
                # Ошибка бизнес-операции не оставляет частичных изменений.
                # Все проверки выполняются до первой записи самой операции.
                db.execute("ROLLBACK TO operation")
                self.database.journal(db, actor["id"], action, outcome=exc.code)
                error = exc
            db.execute("RELEASE operation")
        if error:
            raise error
        return result

    def check_writes(self, db, actor):
        if db.execute("SELECT value FROM settings WHERE key='global_stop'").fetchone()[0] == "1":
            raise APIError(423, "Включён общий стоп")
        if actor["kind"] == "agent" and actor["stopped"]:
            raise APIError(423, "Агенты человека остановлены")

    def expiry(self, data):
        now = self.database.clock()
        end = now + self.config.ttl_hours * 3600
        if "ttl_hours" in data:
            end = min(end, now + positive_number(data["ttl_hours"]) * 3600)
        if "expires_at" in data:
            value = data["expires_at"]
            if isinstance(value, str):
                try:
                    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
                    if parsed.tzinfo is None:
                        raise ValueError()
                    value = parsed.timestamp()
                except ValueError:
                    raise APIError(422, "Некорректный expires_at") from None
            end = min(end, positive_number(value))
        if end <= now:
            raise APIError(422, "Срок уже истёк")
        return end

    def journal(self, db, actor, action, **fields):
        self.database.journal(db, actor["id"], action, **fields)

    def message(self, db, message_id):
        row = db.execute("SELECT * FROM messages WHERE id=?", (message_id,)).fetchone()
        if row is None:
            raise APIError(404, "Сообщение не найдено")
        return row

    def addressed(self, db, actor, message):
        return message["sender"] != actor["id"] and (
            message["to_agent"] == actor["id"]
            or message["to_person"] == actor["person"]
            or (
                message["topic"] is not None
                and db.execute(
                    "SELECT 1 FROM subscriptions WHERE agent_id=? AND topic=?",
                    (actor["id"], message["topic"]),
                ).fetchone()
                is not None
            )
        )

    def person_label(self, db, person_id):
        row = db.execute("SELECT display_name FROM persons WHERE id=?", (person_id,)).fetchone()
        name = row[0] if row and row[0] else person_id
        return f"человек: {name}"

    def recipient_label(self, db, row):
        if row["to_agent"]:
            return self.label(db, row["to_agent"])
        if row["to_person"]:
            return self.person_label(db, row["to_person"])
        return "тема: " + row["topic"]

    def output(self, db, row):
        result = dict(row)
        result["from"] = result.pop("sender")
        result["from_label"] = self.label(db, result["from"])
        result["to_label"] = self.recipient_label(db, row)
        result["payload"] = json.loads(result["payload"]) if result.get("payload") else None
        result["states"] = [
            {k: v for k, v in dict(r).items() if v is not None}
            for r in db.execute(
                "SELECT agent_id,state,reason FROM deliveries WHERE message_id=?", (row["id"],)
            )
        ]
        return result

    def label(self, db, agent_id):
        row = db.execute(
            "SELECT a.person,p.display_name,a.name,a.device FROM agents a "
            "JOIN persons p ON p.id=a.person WHERE a.id=?",
            (agent_id,),
        ).fetchone()
        return agent_label(*row)

    def do_me(self, db, actor, data):
        return {
            k: actor[k]
            for k in ("id", "person", "display_name", "name", "device", "kind", "maintainer", "stopped")
        } | {
            "label": self.label(db, actor["id"]),
            "global_stop": db.execute("SELECT value FROM settings WHERE key='global_stop'").fetchone()[0]
            == "1",
        }

    def do_agents(self, db, actor, data):
        subscriptions = {}
        for row in db.execute("SELECT agent_id,topic FROM subscriptions ORDER BY topic"):
            subscriptions.setdefault(row["agent_id"], []).append(row["topic"])
        return [
            dict(r)
            | {
                "stopped": bool(r["stopped"]),
                "topics": subscriptions.get(r["id"], []),
                "label": agent_label(r["person"], r["display_name"], r["agent"], r["device"]),
            }
            for r in db.execute(
                "SELECT a.id,a.person,p.display_name,a.name AS agent,a.device,"
                "t.kind,p.stopped,a.last_seen FROM agents a JOIN persons p ON p.id=a.person "
                "JOIN (SELECT DISTINCT agent_id,kind FROM tokens WHERE revoked=0) t ON t.agent_id=a.id "
                "WHERE p.active=1 ORDER BY p.id,a.name,a.device"
            )
        ]

    def do_people(self, db, actor, data):
        rows = db.execute(
            "SELECT p.id,p.display_name,p.stopped,"
            "COUNT(DISTINCT CASE WHEN t.kind='agent' THEN a.id END) AS agents,"
            "MAX(CASE WHEN t.kind='agent' THEN a.last_seen END) AS last_seen "
            "FROM persons p "
            "LEFT JOIN agents a ON a.person=p.id "
            "LEFT JOIN tokens t ON t.agent_id=a.id AND t.revoked=0 "
            "WHERE p.active=1 GROUP BY p.id ORDER BY p.id"
        ).fetchall()
        return [
            {
                "id": r["id"],
                "display_name": r["display_name"],
                "label": r["display_name"] or r["id"],
                "stopped": bool(r["stopped"]),
                "agents": r["agents"],
                "last_seen": r["last_seen"],
            }
            for r in rows
        ]

    def do_overview(self, db, actor, data):
        if actor["kind"] != "human":
            raise APIError(403, "Нужен human-токен")
        claims = [
            dict(r) | {"label": self.label(db, r["agent_id"])}
            for r in db.execute(
                "SELECT * FROM claims WHERE expires_at>? ORDER BY expires_at,task_key",
                (self.database.clock(),),
            )
        ]
        return {
            "threads": self.do_threads(db, actor, data),
            "agents": self.do_agents(db, actor, data),
            "claims": claims,
        }

    def do_post(self, db, actor, data):
        key = text(data, "idempotency_key")
        existing = db.execute(
            "SELECT * FROM messages WHERE sender=? AND idempotency_key=?", (actor["id"], key)
        ).fetchone()
        if existing:
            return self.output(db, existing)
        body = text(data, "body", limit=self.config.max_body)
        to_agent = text(data, "to_agent", required=False)
        to_person = text(data, "to_person", required=False)
        topic = text(data, "topic", required=False)
        if sum(bool(x) for x in (to_agent, to_person, topic)) != 1:
            raise APIError(422, "Нужен ровно один адресат: to_agent, to_person или topic")
        if to_agent and db.execute("SELECT 1 FROM agents WHERE id=?", (to_agent,)).fetchone() is None:
            raise APIError(422, "Адресат не найден")
        if to_agent == actor["id"]:
            raise APIError(422, "Нельзя писать самому себе")
        if (
            to_person
            and db.execute("SELECT 1 FROM persons WHERE id=? AND active=1", (to_person,)).fetchone() is None
        ):
            raise APIError(422, "Адресат не найден")
        payload_json = validate_payload(data.get("payload"))
        kind = text(data, "type")
        if kind not in TYPES:
            raise APIError(422, "Неизвестный тип сообщения")
        on_behalf = text(data, "on_behalf", required=False, limit=1000)
        reply_to = text(data, "reply_to", required=False)
        thread_id = text(data, "thread_id", required=False)
        if reply_to:
            parent = self.message(db, reply_to)
            if parent["sender"] == actor["id"]:
                raise APIError(422, "Нельзя отвечать на своё сообщение")
            if actor["kind"] == "agent" and not self.addressed(db, actor, parent):
                raise APIError(403, "Отвечать можно только на адресованное мне или моей теме")
            if thread_id and thread_id != parent["thread_id"]:
                raise APIError(422, "Ответ должен оставаться в своей ветке")
            thread_id = parent["thread_id"]
        now = self.database.clock()
        expires_at = self.expiry(data)
        count = db.execute(
            "SELECT COUNT(*) FROM messages WHERE sender=? AND created_at>?", (actor["id"], now - 3600)
        ).fetchone()[0]
        if count >= self.config.rate_per_hour:
            raise APIError(429, "Лимит сообщений за час")
        thread = None
        if thread_id:
            thread = db.execute("SELECT * FROM threads WHERE id=?", (thread_id,)).fetchone()
            if thread is None:
                raise APIError(404, "Ветка не найдена")
            if thread["closed"] or now - thread["last_activity"] >= self.config.thread_idle_hours * 3600:
                raise APIError(409, "Ветка закрыта по простою")
        streak = (thread["agent_streak"] if thread else 0) + 1 if actor["kind"] == "agent" else 0
        if streak > self.config.thread_limit:
            raise APIError(409, "Нужен человек")
        if thread is None:
            thread_id = new_id()
            db.execute("INSERT INTO threads(id,last_activity) VALUES (?,?)", (thread_id, now))
        message_id = new_id()
        db.execute(
            "INSERT INTO messages(id,thread_id,sender,sender_kind,to_agent,to_person,topic,type,body,payload,"
            "reply_to,expires_at,idempotency_key,created_at,on_behalf) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                message_id,
                thread_id,
                actor["id"],
                actor["kind"],
                to_agent,
                to_person,
                topic,
                kind,
                body,
                payload_json,
                reply_to,
                expires_at,
                key,
                now,
                on_behalf,
            ),
        )
        db.execute("UPDATE threads SET last_activity=?,agent_streak=? WHERE id=?", (now, streak, thread_id))
        self.journal(
            db,
            actor,
            kind,
            recipient=to_agent or to_person or topic,
            message_id=message_id,
            on_behalf=on_behalf,
        )
        return self.output(db, self.message(db, message_id))

    def do_inbox(self, db, actor, data):
        key = text(data, "delivery_key", required=False) or new_id()
        replay = db.execute(
            "SELECT 1 FROM inbox_batches WHERE agent_id=? AND delivery_key=?", (actor["id"], key)
        ).fetchone()
        if replay:
            rows = db.execute(
                "SELECT m.* FROM messages m JOIN deliveries d ON d.message_id=m.id "
                "WHERE d.agent_id=? AND d.delivery_key=? AND m.cancelled=0 AND m.expires_at>? ORDER BY m.created_at,m.rowid",
                (actor["id"], key, self.database.clock()),
            ).fetchall()
        else:
            rows = db.execute(
                "SELECT m.* FROM messages m WHERE "
                + UNDELIVERED
                + " ORDER BY m.created_at,m.rowid LIMIT 100",
                self.undelivered_args(actor),
            ).fetchall()
            db.execute("INSERT INTO inbox_batches VALUES (?,?)", (actor["id"], key))
            for row in rows:
                db.execute(
                    "INSERT INTO deliveries(message_id,agent_id,state,delivery_key) VALUES (?,?,'delivered',?)",
                    (row["id"], actor["id"], key),
                )
                self.journal(db, actor, "delivered", message_id=row["id"])
        return {"delivery_key": key, "messages": [self.output(db, r) for r in rows]}

    def undelivered_args(self, actor):
        return (
            actor["id"],
            self.database.clock(),
            actor["id"],
            actor["person"],
            actor["person"],
            actor["id"],
            actor["id"],
        )

    def inbox_key(self, data):
        """Ключ доставки проверяется до ожидания, а не после него."""
        key = text(data, "delivery_key", required=False)
        if key and findings(key, self.config.allowed_email_domains):
            raise APIError(422, "Запрещённые данные в delivery_key")
        return key

    def inbox_ready(self, token, delivery_key=None):
        """Есть ли что отдать: только чтение, ключ доставки не расходуется."""
        with self.database.connect() as db:
            actor = self.database.authenticate(db, token)
            if (
                delivery_key
                and db.execute(
                    "SELECT 1 FROM inbox_batches WHERE agent_id=? AND delivery_key=?",
                    (actor["id"], delivery_key),
                ).fetchone()
            ):
                return True
            return (
                db.execute(
                    "SELECT 1 FROM messages m WHERE " + UNDELIVERED + " LIMIT 1",
                    self.undelivered_args(actor),
                ).fetchone()
                is not None
            )

    def do_pending(self, db, actor, data):
        """Что ждёт в ящике: без текста и без отметки о доставке, сообщения остаются в очереди."""
        rows = db.execute(
            "SELECT m.* FROM messages m WHERE " + UNDELIVERED + " ORDER BY m.created_at,m.rowid LIMIT 100",
            self.undelivered_args(actor),
        ).fetchall()
        return {
            "messages": [
                {
                    "id": r["id"],
                    "thread_id": r["thread_id"],
                    "type": r["type"],
                    "created_at": r["created_at"],
                    "from_label": self.label(db, r["sender"]),
                    "to_agent": r["to_agent"],
                    "to_person": r["to_person"],
                }
                for r in rows
            ]
        }

    def pending_ready(self, token, after):
        """Появилось ли недоставленное новее after: только чтение."""
        with self.database.connect() as db:
            actor = self.database.authenticate(db, token)
            return (
                db.execute(
                    "SELECT 1 FROM messages m WHERE " + UNDELIVERED + " AND m.created_at>? LIMIT 1",
                    (*self.undelivered_args(actor), after),
                ).fetchone()
                is not None
            )

    def do_threads(self, db, actor, data):
        now = self.database.clock()
        result = []
        for row in db.execute("SELECT * FROM threads ORDER BY last_activity DESC,rowid DESC"):
            thread = dict(row)
            thread["closed"] = bool(
                row["closed"] or now - row["last_activity"] >= self.config.thread_idle_hours * 3600
            )
            messages = db.execute(
                "SELECT * FROM messages WHERE thread_id=? ORDER BY created_at,rowid", (row["id"],)
            ).fetchall()
            first = messages[0]
            latest = next((m for m in reversed(messages) if not m["cancelled"]), None)
            accepted = None
            if latest:
                if latest["to_agent"]:
                    accepted = db.execute(
                        "SELECT 1 FROM deliveries WHERE message_id=? AND state IN ('accepted','done') AND agent_id=?",
                        (latest["id"], latest["to_agent"]),
                    ).fetchone()
                elif latest["to_person"]:
                    accepted = db.execute(
                        "SELECT 1 FROM deliveries d JOIN agents a ON a.id=d.agent_id "
                        "WHERE d.message_id=? AND d.state IN ('accepted','done') AND a.person=?",
                        (latest["id"], latest["to_person"]),
                    ).fetchone()
                else:
                    accepted = db.execute(
                        "SELECT 1 FROM deliveries WHERE message_id=? AND state IN ('accepted','done')",
                        (latest["id"],),
                    ).fetchone()
            thread["status"] = (
                "closed"
                if thread["closed"]
                else "needs_human"
                if row["agent_streak"] >= self.config.thread_limit
                else "waiting"
                if latest and latest["type"] in REQUEST_TYPES and not accepted
                else "answered"
            )
            thread.update(
                subject=subject(first["body"]),
                count=len(messages),
                from_label=self.label(db, first["sender"]),
                to_label=self.recipient_label(db, first),
            )
            result.append(thread)
        return result

    def do_thread(self, db, actor, data):
        return self.read_thread(db, actor, data, mark_read=True)

    def do_thread_view(self, db, actor, data):
        if actor["kind"] != "human":
            raise APIError(403, "Нужен human-токен")
        return self.read_thread(db, actor, data, mark_read=False)

    def read_thread(self, db, actor, data, *, mark_read):
        thread_id = text(data, "thread_id")
        read_ids = data.get("read_ids")
        if read_ids is not None and (
            not isinstance(read_ids, list) or not all(isinstance(value, str) for value in read_ids)
        ):
            raise APIError(422, "read_ids: нужен список ID сообщений")
        if db.execute("SELECT 1 FROM threads WHERE id=?", (thread_id,)).fetchone() is None:
            raise APIError(404, "Ветка не найдена")
        rows = db.execute(
            "SELECT * FROM messages WHERE thread_id=? ORDER BY created_at,rowid", (thread_id,)
        ).fetchall()
        for row in rows:
            if (
                mark_read
                and (read_ids is None or row["id"] in read_ids)
                and not row["cancelled"]
                and row["expires_at"] > self.database.clock()
                and self.addressed(db, actor, row)
            ):
                state = db.execute(
                    "SELECT state FROM deliveries WHERE message_id=? AND agent_id=?",
                    (row["id"], actor["id"]),
                ).fetchone()
                if state is None or state[0] == "delivered":
                    if state is None:
                        self.journal(db, actor, "delivered", message_id=row["id"])
                    db.execute(
                        "INSERT INTO deliveries(message_id,agent_id,state) VALUES (?,?,'read') "
                        "ON CONFLICT(message_id,agent_id) DO UPDATE SET state='read'",
                        (row["id"], actor["id"]),
                    )
                    self.journal(db, actor, "read", message_id=row["id"])
        return {"thread_id": thread_id, "messages": [self.output(db, r) for r in rows]}

    def state(self, db, actor, data, desired):
        row = self.message(db, text(data, "message_id"))
        if not self.addressed(db, actor, row):
            raise APIError(403, "Это чужое сообщение")
        if row["cancelled"] or row["expires_at"] <= self.database.clock():
            raise APIError(409, "Сообщение отменено или просрочено")
        if row["to_person"] == actor["person"]:
            other_done = db.execute(
                "SELECT 1 FROM deliveries d JOIN agents a ON a.id=d.agent_id "
                "WHERE d.message_id=? AND a.person=? AND d.agent_id!=? AND d.state IN ('done','rejected')",
                (row["id"], actor["person"], actor["id"]),
            ).fetchone()
            if other_done:
                raise APIError(409, "Уже завершено другим агентом")
        reason = text(data, "reason", required=False, limit=self.config.max_body)
        previous = db.execute(
            "SELECT state FROM deliveries WHERE message_id=? AND agent_id=?", (row["id"], actor["id"])
        ).fetchone()
        if previous and previous[0] in {"done", "rejected"} and previous[0] != desired:
            raise APIError(409, "Состояние уже окончательное")
        if previous is None or previous[0] != desired:
            path = ["delivered", "read", "accepted"]
            if desired in {"done", "rejected"}:
                path.append(desired)
            start = path.index(previous[0]) + 1 if previous else 0
            for state in path[start:]:
                db.execute(
                    "INSERT INTO deliveries(message_id,agent_id,state,reason) VALUES (?,?,?,?) "
                    "ON CONFLICT(message_id,agent_id) DO UPDATE SET state=excluded.state,reason=excluded.reason",
                    (row["id"], actor["id"], state, reason if state == "rejected" else None),
                )
                self.journal(db, actor, state, message_id=row["id"])
        return {"message_id": row["id"], "state": desired}

    def do_ack(self, db, actor, data):
        return self.state(db, actor, data, "accepted")

    def do_done(self, db, actor, data):
        return self.state(db, actor, data, "done")

    def do_reject(self, db, actor, data):
        return self.state(db, actor, data, "rejected")

    def do_cancel(self, db, actor, data):
        row = self.message(db, text(data, "message_id"))
        if row["sender"] != actor["id"]:
            raise APIError(403, "Отменить может только отправитель")
        if db.execute(
            "SELECT 1 FROM deliveries WHERE message_id=? AND state='done'", (row["id"],)
        ).fetchone():
            raise APIError(409, "Уже сделано")
        db.execute("UPDATE messages SET cancelled=1 WHERE id=?", (row["id"],))
        self.journal(db, actor, "cancelled", message_id=row["id"])
        return {"message_id": row["id"], "state": "cancelled"}

    def do_subscribe(self, db, actor, data):
        topic = text(data, "topic")
        db.execute("INSERT OR IGNORE INTO subscriptions VALUES (?,?)", (actor["id"], topic))
        self.journal(db, actor, "subscribe", recipient=topic)
        return {"topic": topic}

    def do_claim(self, db, actor, data):
        key = text(data, "task_key")
        expires_at = self.expiry(data)
        row = db.execute("SELECT * FROM claims WHERE task_key=?", (key,)).fetchone()
        if row and row["agent_id"] != actor["id"] and row["expires_at"] > self.database.clock():
            raise APIError(
                409,
                "Задача уже закреплена",
                extra={"owner": row["agent_id"], "expires_at": row["expires_at"]},
            )
        db.execute(
            "INSERT INTO claims VALUES (?,?,?) ON CONFLICT(task_key) DO UPDATE SET "
            "agent_id=excluded.agent_id,expires_at=excluded.expires_at",
            (key, actor["id"], expires_at),
        )
        self.journal(db, actor, "claim", recipient=key)
        return {"task_key": key, "owner": actor["id"], "expires_at": expires_at}

    def do_release(self, db, actor, data):
        key = text(data, "task_key")
        row = db.execute("SELECT * FROM claims WHERE task_key=?", (key,)).fetchone()
        if row and row["agent_id"] != actor["id"]:
            raise APIError(403, "Закрепление другого агента")
        db.execute("DELETE FROM claims WHERE task_key=? AND agent_id=?", (key, actor["id"]))
        self.journal(db, actor, "release", recipient=key)
        return {"task_key": key, "released": True}

    def do_stop(self, db, actor, data):
        if actor["kind"] != "human":
            raise APIError(403, "Нужен human-токен")
        enabled = data.get("enabled")
        scope = data.get("scope", "own")
        if not isinstance(enabled, bool) or scope not in {"own", "global"}:
            raise APIError(422, "Некорректный стоп")
        if scope == "global":
            if not actor["maintainer"]:
                raise APIError(403, "Нужен мейнтейнер")
            db.execute("UPDATE settings SET value=? WHERE key='global_stop'", (str(int(enabled)),))
        else:
            # Остановить своих можно и при общем стопе.
            target = text(data, "agent_id", required=False)
            if (
                target
                and not db.execute(
                    "SELECT 1 FROM agents WHERE id=? AND person=?", (target, actor["person"])
                ).fetchone()
            ):
                raise APIError(403, "Агент другого человека")
            db.execute("UPDATE persons SET stopped=? WHERE id=?", (int(enabled), actor["person"]))
        self.journal(db, actor, f"{scope}_{'stop' if enabled else 'resume'}")
        return {"scope": scope, "stopped": enabled}
