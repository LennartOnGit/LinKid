"""Shared pytest fixtures.

Wire a `MediaStore` against a temp SQLite file + media dir, and assemble a
FastAPI app with stub telegram/push so route tests run fully offline.
"""
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI


def _make_settings(tmp_path: Path):
    """Build a Settings instance with required fields filled, pointing storage
    at a temp dir. `_env_file=None` bypasses any real .env for determinism."""
    from app.config import Settings

    return Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="123:abc",
        TELEGRAM_PARENT_CHAT_ID=4242,
        COTURN_STATIC_AUTH_SECRET="secret",
        COTURN_HOST="turn.test",
        MEDIA_DIR=tmp_path / "media",
        DB_PATH=tmp_path / "linkid.sqlite",
        VAPID_PUBLIC_KEY="pub",
        VAPID_PRIVATE_KEY="priv",
        PUBLIC_BASE_URL="https://test.example",
    )


@pytest.fixture
def settings(tmp_path):
    return _make_settings(tmp_path)


@pytest.fixture(autouse=True)
def _reset_call_token_secret():
    """call_tokens keeps its signing key in a module global; reset it around
    each test so one test's configure() can't leak into another."""
    from app import call_tokens

    saved = call_tokens._secret
    call_tokens._secret = None
    yield
    call_tokens._secret = saved


@pytest_asyncio.fixture
async def store(settings):
    from app.storage import MediaStore

    s = MediaStore(settings.DB_PATH, settings.MEDIA_DIR)
    await s.init()
    try:
        yield s
    finally:
        await s.close()


class _StubPush:
    """Records calls instead of hitting a push service."""

    def __init__(self):
        self.calls = []

    async def send_to_role(self, role, payload):
        self.calls.append((role, payload))
        return 1


class _StubTelegram:
    def __init__(self):
        self.reactions = []

    async def notify_reaction(self, media_id, emoji, role):
        self.reactions.append((media_id, emoji, role))


@pytest_asyncio.fixture
async def app(settings, store, monkeypatch):
    """A FastAPI app wired with the real router + storage + hub, but stub
    telegram/push. Routes see the test settings via both a dependency override
    (for Depends(get_settings)) and a monkeypatch (for direct get_settings()
    calls in route bodies)."""
    from app import api as api_module
    from app.api import add_security_headers, router
    from app.config import get_settings
    from app.signaling import Hub

    monkeypatch.setattr(api_module, "get_settings", lambda: settings)

    hub = Hub(storage=store)
    push = _StubPush()
    telegram = _StubTelegram()
    hub.set_push_sender(push.send_to_role)
    hub.set_reaction_notifier(telegram.notify_reaction)

    application = FastAPI()
    add_security_headers(application)
    application.state.storage = store
    application.state.hub = hub
    application.state.push = push
    application.state.telegram = telegram
    application.state.settings = settings
    application.dependency_overrides[get_settings] = lambda: settings
    application.include_router(router)
    return application


@pytest_asyncio.fixture
async def client(app):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@pytest_asyncio.fixture
async def parent_device(store):
    """A paired parent device token; the default credential for token-gated routes."""
    _, token = await store.create_device("parent", "test-parent")
    return token


@pytest_asyncio.fixture
async def kiosk_device(store):
    """A paired kiosk device token, for role-bound assertions."""
    _, token = await store.create_device("kiosk", "test-kiosk")
    return token


@pytest.fixture
def auth_headers(parent_device):
    return {"Authorization": f"Bearer {parent_device}"}
