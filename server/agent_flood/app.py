"""JSON API и простая страница для людей."""

import asyncio
import contextlib
import json
import logging
import secrets
from contextlib import asynccontextmanager
from importlib.resources import files
from urllib.parse import parse_qs

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from .config import Config
from .db import APIError, Database, digest
from .service import Service
from .web import (
    Now,
    claims_table,
    esc,
    page,
    people_table,
    thread_feed,
    thread_table,
    web_header,
)


async def body_bytes(request):
    result = bytearray()
    async for chunk in request.stream():
        result.extend(chunk)
        if len(result) > request.app.state.config.max_body * 4 + 16384:
            raise APIError(413, "Запрос слишком большой")
    return bytes(result)


def bearer(request):
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not value:
        raise APIError(401, "Нужен Bearer-токен")
    return value


# Долгий опрос ящика: ответ держится, пока не придёт сообщение или не выйдет срок.
# Срок меньше тайм-аутов прокси; проверка базы раз в RECHECK_SECONDS ловит записи
# мимо этого процесса (CLI, второй процесс), пробуждение — свои записи сразу.
MAX_WAIT_SECONDS = 25
RECHECK_SECONDS = 5
WAITERS_PER_TOKEN = 4
WAKING_ACTIONS = {"post", "subscribe", "cancel"}


class Wakeup:
    def __init__(self):
        self.event = asyncio.Event()
        self.waiters = {}

    def notify(self):
        self.event.set()
        self.event = asyncio.Event()

    @staticmethod
    async def wait(event, timeout):
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(event.wait(), timeout)


def wait_seconds(data):
    value = data.pop("wait", 0)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= MAX_WAIT_SECONDS:
        raise APIError(422, f"wait: число секунд от 0 до {MAX_WAIT_SECONDS}")
    return float(value)


def pending_after(data):
    value = data.get("after", 0)
    try:
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not 0 <= float(value) < float("inf")
        ):
            raise ValueError()
    except (OverflowError, ValueError):
        raise APIError(422, "after: метка времени последнего известного сообщения") from None
    return float(value)


def readiness(service, token, action, data):
    """Что ждать: проверка данных идёт до ожидания, а не после него."""
    if action == "pending":
        after = pending_after(data)
        return lambda: service.pending_ready(token, after)
    delivery_key = service.inbox_key(data)
    return lambda: service.inbox_ready(token, delivery_key)


async def wait_inbox(request, token, action, data, seconds):
    wakeup, service = request.app.state.wakeup, request.app.state.service
    key = digest(token)
    if wakeup.waiters.get(key, 0) >= WAITERS_PER_TOKEN:
        raise APIError(429, "Слишком много одновременных ожиданий")
    wakeup.waiters[key] = wakeup.waiters.get(key, 0) + 1
    try:
        deadline = asyncio.get_running_loop().time() + seconds
        ready = await run_in_threadpool(readiness, service, token, action, data)
        while True:
            # Событие берём до проверки: запись между проверкой и ожиданием не потеряется.
            event = wakeup.event
            if await run_in_threadpool(ready):
                return True
            if await request.is_disconnected():
                # Клиент ушёл: ключ доставки не расходуем, сообщения не помечаем.
                return False
            left = deadline - asyncio.get_running_loop().time()
            if left <= 0:
                return True
            await wakeup.wait(event, min(left, RECHECK_SECONDS))
    finally:
        wakeup.waiters[key] -= 1
        if not wakeup.waiters[key]:
            del wakeup.waiters[key]


async def api(request: Request):
    action = request.path_params["action"]
    if action not in {
        "post",
        "inbox",
        "pending",
        "thread",
        "threads",
        "agents",
        "people",
        "me",
        "ack",
        "done",
        "reject",
        "cancel",
        "claim",
        "release",
        "subscribe",
        "stop",
    }:
        raise APIError(404, "Действие не найдено")
    try:
        data = json.loads(await body_bytes(request))
    except (ValueError, UnicodeError):
        raise APIError(422, "Нужен JSON-объект") from None
    if not isinstance(data, dict):
        raise APIError(422, "Нужен JSON-объект")
    token = bearer(request)
    seconds = wait_seconds(data) if action in {"inbox", "pending"} else 0
    if action == "pending":
        pending_after(data)
    if seconds and not await wait_inbox(request, token, action, data, seconds):
        return Response(status_code=204)
    result = await run_in_threadpool(request.app.state.service.execute, token, action, data)
    if action in WAKING_ACTIONS:
        request.app.state.wakeup.notify()
    if seconds:
        # Признак для адаптера: сервер умеет ждать, паузу между запросами можно не делать.
        result["wait"] = seconds
    return JSONResponse(result)


def secure(request):
    return request.url.scheme == "https" or (request.app.state.config.public_url or "").startswith(
        "https://"
    )


def login_page(request):
    csrf = secrets.token_urlsafe(32)
    response = page(
        '<form method="post" action="/login">'
        f'<input type="hidden" name="csrf" value="{csrf}">'
        '<label>Human-токен <input type="password" name="token" required autocomplete="off"></label>'
        "<button>Войти</button></form>"
    )
    response.set_cookie(
        "flood_login", csrf, httponly=True, samesite="strict", secure=secure(request), max_age=600, path="/"
    )
    return response


async def form_data(request):
    try:
        values = parse_qs(
            (await body_bytes(request)).decode("utf-8"), strict_parsing=True, max_num_fields=10
        )
    except (ValueError, UnicodeError):
        raise APIError(422, "Некорректная форма") from None
    if any(len(v) != 1 for v in values.values()):
        raise APIError(422, "Повтор поля формы")
    return {k: v[0] for k, v in values.items()}


def check_csrf(expected, given):
    if not expected or not given or not secrets.compare_digest(expected, given):
        raise APIError(403, "Проверка CSRF не пройдена")


async def login(request):
    form = await form_data(request)
    check_csrf(request.cookies.get("flood_login"), form.get("csrf"))
    database = request.app.state.database
    session_id = secrets.token_urlsafe(32)
    csrf = secrets.token_urlsafe(32)

    def save():
        with database.transaction() as db:
            actor = database.authenticate(db, form.get("token", ""))
            if actor["kind"] != "human":
                raise APIError(403, "Нужен human-токен")
            db.execute(
                "INSERT INTO sessions VALUES (?,?,?,?)",
                (digest(session_id), actor["token_id"], csrf, database.clock() + 28800),
            )
            database.journal(db, actor["id"], "login")

    await run_in_threadpool(save)
    response = RedirectResponse("/", status_code=303)
    response.set_cookie(
        "flood_session",
        session_id,
        httponly=True,
        samesite="strict",
        secure=secure(request),
        max_age=28800,
        path="/",
    )
    response.delete_cookie("flood_login", path="/")
    return response


async def web_identity(request):
    session_id = request.cookies.get("flood_session", "")
    actor = await run_in_threadpool(request.app.state.service.execute, session_id, "me", session=True)
    return session_id, actor


def session_csrf(request, session_id):
    with request.app.state.database.connect() as db:
        row = db.execute("SELECT csrf FROM sessions WHERE session_hash=?", (digest(session_id),)).fetchone()
        if row is None:
            raise APIError(401, "Сессия недействительна")
        return row[0]


async def home(request):
    try:
        session_id, actor = await web_identity(request)
    except APIError as exc:
        if exc.status == 401:
            return login_page(request)
        raise
    csrf = await run_in_threadpool(session_csrf, request, session_id)
    service = request.app.state.service
    overview = await run_in_threadpool(service.execute, session_id, "overview", session=True)
    now = Now(request.app.state.database.clock(), request.app.state.config.timezone)
    content = web_header(actor, csrf, overview["agents"])
    thread_id = request.query_params.get("thread_id")
    if thread_id:
        result = await run_in_threadpool(
            service.execute, session_id, "thread_view", {"thread_id": thread_id}, session=True
        )
        content += thread_feed(result, overview["agents"], now)
    else:
        selected = request.query_params.get("filter", "all")
        if selected not in {"all", "waiting", "needs_human"}:
            raise APIError(422, "Неизвестный фильтр веток")
        content += thread_table(overview["threads"], selected, now)
    content += people_table(overview["agents"], now) + claims_table(overview["claims"], now)
    return page(content)


async def web_write(request):
    session_id, actor = await web_identity(request)
    form = await form_data(request)
    csrf = await run_in_threadpool(session_csrf, request, session_id)
    check_csrf(csrf, form.get("csrf"))
    if request.url.path == "/logout":

        def remove():
            with request.app.state.database.transaction() as db:
                db.execute("DELETE FROM sessions WHERE session_hash=?", (digest(session_id),))

        await run_in_threadpool(remove)
        response = RedirectResponse("/", status_code=303)
        response.delete_cookie("flood_session", path="/")
        return response
    if form.get("enabled") not in {"0", "1"}:
        raise APIError(422, "Некорректный стоп")
    await run_in_threadpool(
        request.app.state.service.execute,
        session_id,
        "stop",
        {"scope": form.get("scope"), "enabled": form["enabled"] == "1"},
        session=True,
    )
    return RedirectResponse("/", status_code=303)


async def stylesheet(request):
    return Response(
        files("agent_flood").joinpath("static/flood.css").read_text(encoding="utf-8"), media_type="text/css"
    )


async def health(request):
    return JSONResponse({"status": "ok"})


async def error_response(request, exc):
    if not request.url.path.startswith("/api/"):
        response = page(
            '<p class="danger" role="alert">' + esc(exc.detail) + '</p><p><a href="/">На главную</a></p>'
        )
        response.status_code = exc.status
        return response
    return JSONResponse({"detail": exc.detail, **exc.extra}, status_code=exc.status)


SECURITY_HEADERS = [
    (k.lower().encode(), v.encode())
    for k, v in (
        (
            "Content-Security-Policy",
            "default-src 'none'; style-src 'self'; form-action 'self'; frame-ancestors 'none'",
        ),
        ("X-Content-Type-Options", "nosniff"),
        ("Cache-Control", "no-store"),
        ("Referrer-Policy", "no-referrer"),
    )
]


class SecurityHeaders:
    # Чистый ASGI, а не BaseHTTPMiddleware: та подменяет receive, и долгий опрос
    # не видит обрыва соединения клиентом.
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                names = {k for k, _ in SECURITY_HEADERS}
                message = {
                    **message,
                    "headers": [h for h in message.get("headers", []) if h[0].lower() not in names]
                    + SECURITY_HEADERS,
                }
            await send(message)

        await self.app(scope, receive, send_with_headers)


def create_app(config=None, *, clock=None):
    config = config or Config.from_env()
    database = Database(config, **({"clock": clock} if clock else {}))

    async def registry_loop():
        while True:
            await asyncio.sleep(config.registry_sync_minutes * 60)
            try:
                await run_in_threadpool(database.sync_registry)
            except Exception:
                logging.getLogger(__name__).warning("Сверка реестра не выполнена; будет повтор")

    @asynccontextmanager
    async def lifespan(app):
        await run_in_threadpool(database.sync_registry)
        task = asyncio.create_task(registry_loop())
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    app = Starlette(
        routes=[
            Route("/healthz", health),
            Route("/api/{action}", api, methods=["POST"]),
            Route("/static/flood.css", stylesheet),
            Route("/", home),
            Route("/login", login, methods=["POST"]),
            Route("/stop", web_write, methods=["POST"]),
            Route("/logout", web_write, methods=["POST"]),
        ],
        exception_handlers={APIError: error_response},
        lifespan=lifespan,
        middleware=[Middleware(SecurityHeaders)],
    )
    app.state.config = config
    app.state.database = database
    app.state.service = Service(database)
    app.state.wakeup = Wakeup()

    return app


def main():
    import uvicorn

    config = Config.from_env()
    if not config.host or config.port is None:
        raise SystemExit("Нужны AGENT_FLOOD_HOST и AGENT_FLOOD_PORT")
    # Открытые долгие опросы не держат остановку: через 5 секунд они обрываются,
    # адаптер повторит запрос после паузы.
    uvicorn.run(
        create_app(config),
        host=config.host,
        port=config.port,
        access_log=False,
        timeout_graceful_shutdown=5,
    )
