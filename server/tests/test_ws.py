"""The /ws connection role is bound to the authenticated device.

These call ws_endpoint() directly with a fake WebSocket (the FastAPI WS plumbing
isn't what's under test — the auth/role-binding logic is).
"""
import pytest
from fastapi import WebSocketDisconnect
from starlette.websockets import WebSocketState

from app import api as api_module
from app.api import ws_endpoint
from app.models import Role
from app.signaling import Hub


class _AppState:
    def __init__(self, **kw):
        self.__dict__.update(kw)


class _FakeApp:
    def __init__(self, storage, hub):
        self.state = _AppState(storage=storage, hub=hub)


class _FakeWS:
    def __init__(self, app, cookies=None, headers=None):
        self.app = app
        self.cookies = cookies or {}
        self.headers = headers or {}
        self.client_state = WebSocketState.CONNECTED
        self.sent = []
        self.closed_code = None
        self.accepted = False

    async def accept(self):
        self.accepted = True

    async def send_json(self, data):
        self.sent.append(data)

    async def receive_text(self):
        # Exit the receive loop immediately so accepted connections tear down.
        raise WebSocketDisconnect(code=1000)

    async def close(self, code=1000, reason=""):
        self.closed_code = code
        self.client_state = WebSocketState.DISCONNECTED


@pytest.fixture
def ws_setup(settings, store, monkeypatch):
    # ws_endpoint calls get_settings() directly; point it at the test settings.
    monkeypatch.setattr(api_module, "get_settings", lambda: settings)
    hub = Hub(storage=store)
    return _FakeApp(store, hub), hub


async def test_ws_rejects_role_mismatch(ws_setup, store):
    app, hub = ws_setup
    _, token = await store.create_device("kiosk", None)
    ws = _FakeWS(app)
    # A kiosk-paired device must not connect as parent.
    await ws_endpoint(ws, role="parent", token=None, dt=token)
    assert ws.closed_code == 4403
    assert ws.accepted is False
    assert Role.parent not in hub.connections


async def test_ws_accepts_matching_role(ws_setup, store):
    app, hub = ws_setup
    _, token = await store.create_device("kiosk", None)
    ws = _FakeWS(app)
    await ws_endpoint(ws, role="kiosk", token=None, dt=token)
    assert ws.accepted is True
    assert ws.closed_code is None


async def test_ws_role_mismatch_uses_cookie_credential(ws_setup, store):
    app, hub = ws_setup
    _, token = await store.create_device("parent", None)
    # Credential via the session cookie (as a real <img>/WS load carries it).
    ws = _FakeWS(app, cookies={"linkid_session": token})
    await ws_endpoint(ws, role="kiosk", token=None, dt=None)
    assert ws.closed_code == 4403
    assert ws.accepted is False


async def test_ws_rejects_cross_origin(ws_setup, store):
    # A browser WS handshake from another site carries an Origin that doesn't
    # match PUBLIC_BASE_URL — reject it (CSWSH defense) before accepting.
    app, hub = ws_setup
    _, token = await store.create_device("kiosk", None)
    ws = _FakeWS(app, headers={"origin": "https://evil.example"})
    await ws_endpoint(ws, role="kiosk", token=None, dt=token)
    assert ws.closed_code == 4403
    assert ws.accepted is False


async def test_ws_allows_matching_origin(ws_setup, store):
    app, hub = ws_setup
    _, token = await store.create_device("kiosk", None)
    # PUBLIC_BASE_URL is https://test.example in the test settings.
    ws = _FakeWS(app, headers={"origin": "https://test.example"})
    await ws_endpoint(ws, role="kiosk", token=None, dt=token)
    assert ws.accepted is True
    assert ws.closed_code is None


async def test_ws_invalid_credential_rejected(ws_setup):
    app, hub = ws_setup
    ws = _FakeWS(app)
    await ws_endpoint(ws, role="kiosk", token="bogus", dt=None)
    assert ws.closed_code == 4401
    assert ws.accepted is False


async def test_ws_accepts_parent_call_token(ws_setup):
    # A device-less parent join: a valid call-join token authenticates as parent,
    # no device row required, and the connection is accepted.
    from app import call_tokens
    app, hub = ws_setup
    call_tokens.configure("ws-test-secret")
    tok = call_tokens.mint("parent", 900)
    ws = _FakeWS(app)
    await ws_endpoint(ws, role="parent", token=None, dt=tok)
    assert ws.accepted is True
    assert ws.closed_code is None
    # No device id is tracked for a call-token connection (revocation reaper skips it).
    assert hub._conn_device.get(Role.parent) is None


async def test_ws_call_token_role_mismatch_rejected(ws_setup):
    from app import call_tokens
    app, hub = ws_setup
    call_tokens.configure("ws-test-secret")
    tok = call_tokens.mint("parent", 900)
    ws = _FakeWS(app)
    # A parent call-token must not connect as the kiosk.
    await ws_endpoint(ws, role="kiosk", token=None, dt=tok)
    assert ws.closed_code == 4403
    assert ws.accepted is False


async def test_ws_expired_call_token_rejected(ws_setup):
    from app import call_tokens
    app, hub = ws_setup
    call_tokens.configure("ws-test-secret")
    ws = _FakeWS(app)
    await ws_endpoint(ws, role="parent", token=None, dt=call_tokens.mint("parent", -1))
    assert ws.closed_code == 4401
    assert ws.accepted is False
