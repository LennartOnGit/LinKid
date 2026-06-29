import asyncio
import logging
import secrets
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from . import call_tokens
from .api import STATIC_DIR, add_security_headers, router
from .config import get_settings
from .push import PushSender
from .signaling import Hub
from .single_instance import acquire_single_process_lock, release_single_process_lock
from .storage import MediaStore
from .telegram_bot import TelegramService


def create_app() -> FastAPI:
    settings = get_settings()
    logging.basicConfig(
        level=getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    storage = MediaStore(settings.DB_PATH, settings.MEDIA_DIR)
    hub = Hub(
        storage=storage,
        room_empty_collapse_s=settings.ROOM_EMPTY_COLLAPSE_SECONDS,
        room_lone_s=settings.ROOM_LONE_SECONDS,
        call_token_ttl=settings.CALL_TOKEN_TTL_SECONDS,
        ws_idle_reap_s=settings.WS_IDLE_REAP_SECONDS,
    )
    telegram = TelegramService(settings, storage, hub)
    push = PushSender(settings, storage)
    hub.set_reaction_notifier(telegram.notify_reaction)
    hub.set_push_sender(push.send_to_role)
    # Ring the parent on Telegram when the kiosk starts a call and no parent is connected.
    hub.set_call_notifier(telegram.notify_incoming_call)

    async def cap_monitor() -> None:
        """Safety-net cap enforcement via storage.enforce_cap(); catches drift
        (e.g. a lowered cap), hence the long interval."""
        log = logging.getLogger("linkid.cap")
        interval = settings.CAP_MONITOR_INTERVAL_SECONDS
        while True:
            try:
                n = await storage.enforce_cap()
                if n:
                    log.info("cap drift: evicted %d oldest row(s) to fit cap", n)
            except Exception:
                log.exception("cap_monitor tick failed")
            await asyncio.sleep(interval)

    async def device_maintenance() -> None:
        """Drop connections whose device was revoked via the admin CLI. (Expired
        pairing codes prune lazily on next create; dead push subs prune on 404/410.)"""
        log = logging.getLogger("linkid.maint")
        interval = settings.DEVICE_MAINTENANCE_INTERVAL_SECONDS
        while True:
            try:
                await hub.close_revoked_connections()
            except Exception:
                log.exception("device_maintenance tick failed")
            await asyncio.sleep(interval)

    async def idle_reaper() -> None:
        """Force-close half-open sockets so presence stays truthful. An active
        call pings continuously and is never reaped."""
        log = logging.getLogger("linkid.reaper")
        interval = max(3, settings.WS_IDLE_REAP_SECONDS // 3)
        while True:
            await asyncio.sleep(interval)
            try:
                await hub.sweep_idle()
            except Exception:
                log.exception("idle_reaper tick failed")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Fail fast if another worker is already running (see single_instance).
        lock_fh = acquire_single_process_lock(settings.DB_PATH)
        tasks: list[asyncio.Task] = []
        try:
            await storage.init()
            # Signing key for stateless call-join tokens; persisted in kv so
            # issued links survive restarts.
            secret = await storage.get_kv("call_token_secret")
            if not secret:
                secret = secrets.token_urlsafe(32)
                await storage.set_kv("call_token_secret", secret)
            call_tokens.configure(secret)
            # Crash-consistency cleanup: remove blobs written without a committed row.
            await storage.sweep_orphan_files()
            await telegram.start()
            tasks = [
                asyncio.create_task(cap_monitor()),
                asyncio.create_task(device_maintenance()),
                asyncio.create_task(idle_reaper()),
            ]
            app.state.storage = storage
            app.state.hub = hub
            app.state.telegram = telegram
            app.state.push = push
            app.state.settings = settings
            yield
        finally:
            # Unwind whatever started, so a partial startup never leaks the
            # lock, the SQLite connection, or the Telegram poller.
            for t in tasks:
                t.cancel()
            for t in tasks:
                try:
                    await t
                except asyncio.CancelledError:
                    pass
            await telegram.stop()
            await storage.close()
            release_single_process_lock(lock_fh)

    app = FastAPI(title="LinKid", lifespan=lifespan)
    add_security_headers(app)
    # Available before lifespan completes (OpenAPI gen, endpoint inspection).
    app.state.storage = storage
    app.state.hub = hub
    app.state.telegram = telegram
    app.state.push = push
    app.state.settings = settings

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    app.include_router(router)
    return app


app = create_app()
