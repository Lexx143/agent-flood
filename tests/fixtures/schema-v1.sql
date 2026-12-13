-- Исходная схема v1 первого MR. Фикстура миграции.

CREATE TABLE IF NOT EXISTS persons (
 id TEXT PRIMARY KEY, active INTEGER NOT NULL DEFAULT 1,
 maintainer INTEGER NOT NULL DEFAULT 0, stopped INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS agents (
 id TEXT PRIMARY KEY, person TEXT NOT NULL REFERENCES persons(id),
 name TEXT NOT NULL, device TEXT NOT NULL, UNIQUE(person,name,device)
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
 to_agent TEXT REFERENCES agents(id), topic TEXT, type TEXT NOT NULL, body TEXT NOT NULL,
 reply_to TEXT REFERENCES messages(id), expires_at REAL NOT NULL,
 idempotency_key TEXT NOT NULL, created_at REAL NOT NULL, cancelled INTEGER NOT NULL DEFAULT 0,
 on_behalf TEXT, UNIQUE(sender,idempotency_key), CHECK((to_agent IS NULL) != (topic IS NULL))
);
CREATE INDEX IF NOT EXISTS messages_thread ON messages(thread_id,created_at);
CREATE INDEX IF NOT EXISTS messages_recipient ON messages(to_agent,expires_at);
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

PRAGMA user_version=1;
