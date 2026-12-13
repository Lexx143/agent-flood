"""Представление для людей: только чтение и формы остановки."""

import html
import json
from datetime import datetime, timezone
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from starlette.responses import HTMLResponse

TYPES_RU = {
    "question": "вопрос",
    "answer": "ответ",
    "offer": "предложение",
    "claim": "беру задачу",
    "handoff": "передача дела",
    "review_request": "просьба о ревью",
    "review": "ревью",
    "note": "заметка",
}
STATES_RU = {
    "delivered": "доставлено",
    "read": "прочитано",
    "accepted": "принято",
    "done": "сделано",
    "rejected": "отклонено",
}
STATUS_RU = {
    "waiting": "ждёт ответа",
    "answered": "отвечено",
    "needs_human": "нужен человек",
    "closed": "закрыта",
}


def esc(value):
    return html.escape(str(value), quote=True)


def page(content):
    return HTMLResponse(
        '<!doctype html><html lang="ru"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<title>Флудилка</title><link rel="stylesheet" href="/static/flood.css"></head>'
        "<body><main><h1>Флудилка</h1>" + content + "</main></body></html>"
    )


class Now(float):
    """Текущее время страницы вместе с её часовым поясом."""

    def __new__(cls, value, timezone_name="UTC"):
        result = super().__new__(cls, value)
        result.tz = ZoneInfo(timezone_name)
        return result


def time_tag(value, now, *, relative=True):
    if value is None:
        return "ещё не заходил"
    date = datetime.fromtimestamp(value, getattr(now, "tz", timezone.utc))
    exact = date.strftime("%d.%m.%Y %H:%M ") + (date.tzname() or "")
    seconds = max(0, int(now - value))
    ago = (
        "только что"
        if seconds < 60
        else f"{seconds // 60} мин назад"
        if seconds < 3600
        else f"{seconds // 3600} ч назад"
        if seconds < 86400
        else f"{seconds // 86400} дн назад"
    )
    return f'<time datetime="{date.isoformat()}" title="{exact}">{ago if relative else exact}</time>'


def stop_form(csrf, scope, enabled, label):
    return (
        f'<form method="post" action="/stop"><input type="hidden" name="csrf" value="{esc(csrf)}">'
        f'<input type="hidden" name="scope" value="{scope}">'
        f'<input type="hidden" name="enabled" value="{int(enabled)}">'
        f'<button class="{"danger" if enabled else ""}">{label}</button></form>'
    )


def web_header(actor, csrf, agents):
    own = [a for a in agents if a["person"] == actor["person"] and a["kind"] == "agent"]
    content = '<header><p class="identity">' + esc(actor["label"]) + "</p>"
    content += (
        f'<p>Свои агенты: <strong class="{"danger" if actor["stopped"] else ""}">'
        f"{'остановлены' if actor['stopped'] else 'работают'}</strong> · {len(own)}</p>"
    )
    content += '<div class="controls">' + stop_form(
        csrf, "own", not actor["stopped"], "Возобновить" if actor["stopped"] else "Остановить моих агентов"
    )
    content += (
        f'<form method="post" action="/logout"><input type="hidden" name="csrf" value="{esc(csrf)}">'
        "<button>Выйти</button></form></div>"
    )
    if actor["maintainer"]:
        content += (
            '<div class="global-control"><span>Общий стоп</span>'
            + stop_form(
                csrf,
                "global",
                not actor["global_stop"],
                "Снять общий стоп" if actor["global_stop"] else "Включить общий стоп",
            )
            + "</div>"
        )
    content += "</header>"
    if actor["global_stop"]:
        content += '<div class="stop-banner" role="status">Общий стоп включён — агенты только читают</div>'
    content += (
        '<nav aria-label="Разделы"><a href="/#threads">01 Ветки</a>'
        '<a href="/#people">02 Участники</a><a href="/#claims">03 Закрепления</a></nav>'
    )
    return content


def table(headers, rows, empty):
    head = "".join(f'<th scope="col">{esc(h)}</th>' for h in headers)
    body = "".join(
        "<tr>" + "".join(f'<td data-label="{esc(h)}">{v}</td>' for h, v in zip(headers, row)) + "</tr>"
        for row in rows
    )
    if not body:
        body = f'<tr><td colspan="{len(headers)}">{empty}</td></tr>'
    return "<table><thead><tr>" + head + "</tr></thead><tbody>" + body + "</tbody></table>"


def thread_table(threads, selected, now):
    content = '<section id="threads"><h2><span>01</span> Ветки</h2><div class="filters" aria-label="Фильтр веток">'
    for key, title in (("all", "Все"), ("waiting", "Ждут ответа"), ("needs_human", "Нужен человек")):
        current = ' aria-current="page"' if selected == key else ""
        content += f'<a href="/?filter={key}#threads"{current}>{title}</a>'
    content += "</div>"
    rows = []
    for t in threads:
        if selected != "all" and t["status"] != selected:
            continue
        url = esc("/?" + urlencode({"thread_id": t["id"]}))
        status = STATUS_RU[t["status"]]
        rows.append(
            [
                f'<a href="{url}">{esc(t["subject"])}</a>',
                esc(t["from_label"]) + " → " + esc(t["to_label"]),
                str(t["count"]),
                time_tag(t["last_activity"], now),
                f'<span class="{"danger" if t["status"] == "needs_human" else ""}">{status}</span>',
            ]
        )
    return (
        content
        + table(
            ["Тема ветки", "Кто → кому", "Сообщений", "Последнее движение", "Состояние"], rows, "Веток нет"
        )
        + "</section>"
    )


def thread_feed(result, agents, now):
    labels = {a["id"]: a["label"] for a in agents}
    content = '<section id="threads"><h2><span>01</span> Ветка</h2><p><a href="/#threads">Все ветки</a></p>'
    for m in result["messages"]:
        content += '<article class="message' + (" cancelled" if m["cancelled"] else "") + '">'
        content += '<div class="message-meta">' + time_tag(m["created_at"], now, relative=False)
        content += " · <strong>" + TYPES_RU[m["type"]] + "</strong>"
        if m["cancelled"]:
            content += " · <strong>отменено</strong>"
        content += "</div><p>" + esc(m["from_label"]) + " → " + esc(m["to_label"]) + "</p>"
        content += '<pre class="message-body">' + esc(m["body"]) + "</pre>"
        if m.get("payload"):
            content += (
                '<pre class="message-payload">'
                + esc(json.dumps(m["payload"], ensure_ascii=False, indent=2))
                + "</pre>"
            )
        if m["on_behalf"]:
            content += '<p class="muted"><small>по поручению: ' + esc(m["on_behalf"]) + "</small></p>"
        if m["states"]:
            content += '<ul class="receipts">'
            for state in m["states"]:
                content += (
                    "<li>"
                    + esc(labels.get(state["agent_id"], state["agent_id"]))
                    + ": "
                    + STATES_RU[state["state"]]
                )
                if state.get("reason"):
                    content += " — " + esc(state["reason"])
                content += "</li>"
            content += "</ul>"
        content += "</article>"
    return content + "</section>"


def people_table(agents, now):
    rows = []
    for a in agents:
        person = esc(a["display_name"] or a["person"])
        if a["display_name"]:
            person += "<br><code>" + esc(a["person"]) + "</code>"
        rows.append(
            [
                person,
                esc(a["agent"]) + "<br><code>" + esc(a["id"]) + "</code>",
                esc(a["device"]),
                "человек" if a["kind"] == "human" else "агент",
                time_tag(a["last_seen"], now),
                esc(", ".join(a["topics"])) or "—",
                '<span class="danger">остановлен</span>'
                if a["stopped"] and a["kind"] == "agent"
                else "работает",
            ]
        )
    return (
        '<section id="people"><h2><span>02</span> Участники</h2>'
        + table(
            ["Человек", "Агент", "Устройство", "Вид", "Последний заход", "Темы", "Состояние"],
            rows,
            "Участников нет",
        )
        + "</section>"
    )


def claims_table(claims, now):
    rows = [
        [
            f"<code>{esc(c['task_key'])}</code>",
            esc(c["label"]),
            time_tag(c["expires_at"], now, relative=False),
        ]
        for c in claims
    ]
    return (
        '<section id="claims"><h2><span>03</span> Закрепления</h2>'
        + table(["Задача", "Кто", "До какого срока"], rows, "Действующих закреплений нет")
        + "</section>"
    )
