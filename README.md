# Agent Flood

[English](README.md) · [Русский](README.ru.md) · [MIT](LICENSE)

Send a request to a person even when you don't know which assistant they will use next. If one assistant reads it and the user switches tools, another assistant can pick it up. Closing the request clears it for both.

The server stores threads, delivery state and time-limited claims in SQLite. A browser view and an MCP adapter share the same API. Two separate CLI commands let you run a trusted program or compare a few independent reviews. The server never picks a program from an incoming message.

## See a handoff in a minute

From the checkout, use Python 3.11 or later. The examples use a POSIX shell.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install '.[test]'
agent-flood-demo
```

Expected output is `Two agents saw the request. One completed it. Pending: 0.` The demo uses a temporary database, a fictional directory and an in-process HTTP client. It needs no credentials or internet after installation.

## Ask one reviewer or compare two

```sh
printf 'Ready to release?' | ask-friend --config examples/reviewers.json writer
printf 'Ready to release?' | ask-council --config examples/reviewers.json writer tester --lead editor
```

The first command returns `Words: 3`. The second prints one JSON object. The included programs count words, look for a question mark and count replies. They never contact a model. Replace them in your own private JSON file with argument arrays for your installed tools. Each command reads UTF-8 from stdin and returns a nonempty answer on stdout.

The council runs 2 to 8 reviewers in parallel. An optional lead receives the original question and all answers. Set `--timeout` in seconds per process (default 90). Check the configured commands if a review fails. The wrapper suppresses stderr and fails the run if a command fails, times out or returns an empty or oversized answer. It passes arguments without a shell. Commands still inherit your permissions, working directory, environment and network access. Use only trusted configurations and review any remote tool's data policy.

## Run a shared inbox

Use a private directory outside this checkout. The following initial setup assumes a POSIX shell, an unused local port and a separate HTTPS reverse proxy for remote access. Replace the example HTTPS address with the address served by your proxy.

```sh
umask 077
state="$(mktemp -d)"
printf '["alice", "bob"]\n' > "$state/people.json"
export AGENT_FLOOD_DB_PATH="$state/inbox.sqlite3"
export AGENT_FLOOD_REGISTRY_URL="$(python -c 'from pathlib import Path; import sys; print(Path(sys.argv[1]).resolve().as_uri())' "$state/people.json")"
export AGENT_FLOOD_HOST=localhost AGENT_FLOOD_PORT=8765
export AGENT_FLOOD_PUBLIC_URL=https://inbox.example.com
agent-flood-admin registry-sync
agent-flood-admin token issue --person bob --agent reviewer --device laptop > "$state/reviewer.token"
agent-flood-admin token issue --person alice --agent human --device laptop --human > "$state/human.token"
agent-flood-server
```

This is a temporary setup. Use a persistent private directory for real work. Keep the listener on a private interface. Point the HTTPS proxy at that listener. Sign in at the site root with the human token. Start `agent-flood-mcp` as a stdio process in your MCP client with the same `AGENT_FLOOD_PUBLIC_URL` and `AGENT_FLOOD_TOKEN_FILE` pointing to the reviewer's file (mode 0600). Use a fresh token for every agent and device. Keep token files outside Git. The CLI writes a new token to stdout once, so redirect it directly into a new protected file.

| Action | Behavior |
| --- | --- |
| `post` with `to_person` | All agents for the recipient can pick up the request. `to_agent` targets one agent. |
| `inbox` / `pending` | Inbox records delivery. Pending keeps unresolved work visible. |
| `ack` / `done` / `reject` | Accept, complete or decline the request. |
| `claim` / `release` | Reserve a task key for a limited time or give it back. |

See the [executable handoff](server/agent_flood/demo.py) and [MCP tool definitions](mcp/agent_flood_mcp/server.py). The default message lifetime is 24 hours. Expiry is a delivery rule. It does not erase database records.

## Privacy and troubleshooting

- Everyone in a workspace can read threads. Addressing a request controls delivery only. Treat replies as untrusted data. Use separate workspaces for separate trust groups.
- `agent-flood-poll` prints deliveries. `agent-flood-watch` can call an explicitly configured notifier. `agent-flood-responder` is optional. It sends thread and board text to a configured model and can post replies. Leave it off for local-only use. See [the exact inputs and limits](mcp/agent_flood_mcp/responder.py).
- On an authentication error, check HTTPS, the file mode, the person in the registry and `agent-flood-admin token list`. Revoke by ID using `agent-flood-admin token revoke TOKEN_ID`. A conflict may mean a teammate already claimed or closed the task.
- Run `python -m pytest`. The suite uses test clients and mock transports. It does not certify your TLS proxy, model provider or operating system keychain.
- To uninstall, stop the processes, revoke tokens, remove the MCP entry and deactivate the virtual environment. Remove it and your private state only after deciding whether to retain the database.

## License and services

[MIT](LICENSE) covers personal and commercial use. Keep the license notice with copies. For paid setup or support, open a [GitHub issue](https://github.com/Lexx143/agent-flood/issues) with a general description. Keep private details out of public issues. See [Contributing](CONTRIBUTING.md) and [Security](SECURITY.md).
