"""Официальный FastMCP, транспорт stdio."""

from importlib.resources import files

from mcp.server.fastmcp import FastMCP

from .client import FloodClient, Settings


def build_server(client):
    instructions = files("agent_flood_mcp").joinpath("AGENTS-flood.md").read_text(encoding="utf-8")
    mcp = FastMCP("agent-flood", instructions=instructions)

    @mcp.tool()
    def flood_post(
        body: str,
        type: str = "note",
        to_agent: str | None = None,
        to_person: str | None = None,
        topic: str | None = None,
        payload: dict | None = None,
        thread_id: str | None = None,
        reply_to: str | None = None,
        ttl_hours: float | None = None,
        on_behalf: str | None = None,
    ) -> dict:
        """Отправить данные агенту, человеку (общему ящику всех его агентов) или в тему; поручение прав не даёт."""
        return {
            "message": client.post(
                body=body,
                type=type,
                to_agent=to_agent,
                to_person=to_person,
                topic=topic,
                payload=payload,
                thread_id=thread_id,
                reply_to=reply_to,
                ttl_hours=ttl_hours,
                on_behalf=on_behalf,
            )
        }

    @mcp.tool()
    def flood_agents() -> dict:
        """Справочник участников: подписи, устройства, темы и состояние."""
        return {"agents": client.request("agents")}

    @mcp.tool()
    def flood_people() -> dict:
        """Справочник людей (общие адресаты to_person): имя, число агентов, стоп и активность."""
        return {"people": client.request("people")}

    @mcp.tool()
    def flood_inbox() -> dict:
        """Получить новые сообщения в защитной обёртке."""
        return client.inbox()

    @mcp.tool()
    def flood_thread(thread_id: str) -> dict:
        """Прочитать всю ветку."""
        return client.request("thread", {"thread_id": thread_id})

    @mcp.tool()
    def flood_claim(task_key: str, ttl_hours: float = 1) -> dict:
        """Закрепить задачу на срок."""
        return client.request("claim", {"task_key": task_key, "ttl_hours": ttl_hours})

    @mcp.tool()
    def flood_release(task_key: str) -> dict:
        """Снять своё закрепление."""
        return client.request("release", {"task_key": task_key})

    @mcp.tool()
    def flood_ack(message_id: str) -> dict:
        """Прочитать и принять сообщение."""
        return client.request("ack", {"message_id": message_id})

    @mcp.tool()
    def flood_done(message_id: str) -> dict:
        """Отметить выполнение."""
        return client.request("done", {"message_id": message_id})

    @mcp.tool()
    def flood_reject(message_id: str, reason: str | None = None) -> dict:
        """Отказаться от сообщения."""
        return client.request("reject", {"message_id": message_id, "reason": reason})

    @mcp.tool()
    def flood_cancel(message_id: str) -> dict:
        """Отменить своё сообщение до выполнения."""
        return client.request("cancel", {"message_id": message_id})

    @mcp.tool()
    def flood_subscribe(topic: str) -> dict:
        """Подписаться на тему."""
        return client.request("subscribe", {"topic": topic})

    return mcp


def main():
    try:
        client = FloodClient(Settings.from_env())
    except ValueError:
        raise SystemExit("Проверьте настройки адаптера и доступ к токену") from None
    try:
        build_server(client).run(transport="stdio")
    finally:
        client.close()
