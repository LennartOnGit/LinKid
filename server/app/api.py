import base64
import hashlib
import hmac
import html
import json
import logging
import re
import secrets
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Optional
from urllib.parse import urlsplit

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    Request,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from . import call_tokens
from .config import Settings, get_settings
from .models import MediaType, Role, safe_mime
from .signaling import Hub
from .storage import (
    MediaStore,
    UploadTooLarge,
    media_summary,
)
from .version import ASSET_VERSION

log = logging.getLogger(__name__)

router = APIRouter()

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


def get_hub(request: Request) -> Hub:
    return request.app.state.hub


def get_storage(request: Request) -> MediaStore:
    return request.app.state.storage


def get_telegram(request: Request):
    return request.app.state.telegram


SESSION_COOKIE_NAME = "linkid_session"
SESSION_COOKIE_MAX_AGE = 60 * 60 * 24 * 365  # revocation is server-side


def _extract_credential(
    request: Request,
    authorization: Optional[str],
    token: Optional[str],
    dt: Optional[str],
) -> Optional[str]:
    """Resolution order: Bearer header > ?dt=/?token= query > session cookie."""
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    if dt or token:
        return dt or token
    return request.cookies.get(SESSION_COOKIE_NAME)


@dataclass(slots=True)
class Principal:
    """An authenticated caller. `device_id` is None for a call-join token (a
    device-less parent joining a call), so device-keyed revocation skips it."""
    role: str
    device_id: Optional[str]
    kind: str  # 'device' | 'call'


async def _authenticate(storage: MediaStore, candidate: Optional[str]) -> Optional[Principal]:
    """Resolve a credential to a Principal, accepting either a per-device token
    or a stateless call-join token (`c1.` prefix). Role comes from the token,
    never client-claimed."""
    if not candidate:
        return None
    if candidate.startswith(call_tokens.TOKEN_PREFIX):
        role = call_tokens.verify(candidate)
        return Principal(role=role, device_id=None, kind="call") if role else None
    device = await storage.verify_device(candidate)
    return Principal(role=device.role, device_id=device.id, kind="device") if device else None


async def require_call_or_device(
    request: Request,
    authorization: Annotated[Optional[str], Header()] = None,
    token: Annotated[Optional[str], Query()] = None,
    dt: Annotated[Optional[str], Query()] = None,
) -> Principal:
    """Accept a per-device token OR a stateless call-join token. Used only by the
    call endpoints (/config; /ws authenticates inline). Returns the Principal so
    /config can scope the TURN credential TTL to the call-token lifetime."""
    candidate = _extract_credential(request, authorization, token, dt)
    principal = await _authenticate(request.app.state.storage, candidate)
    if principal is None:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED, "invalid or missing credentials"
        )
    return principal


async def require_device(
    request: Request,
    authorization: Annotated[Optional[str], Header()] = None,
    token: Annotated[Optional[str], Query()] = None,
    dt: Annotated[Optional[str], Query()] = None,
) -> Principal:
    """The principal for a per-device token (carrying its bound role). A stateless
    call-join token is rejected here, so it can never reach the gallery/media/push
    surface. Raises 401 if the credential is missing or invalid."""
    candidate = _extract_credential(request, authorization, token, dt)
    principal = await _authenticate(request.app.state.storage, candidate)
    if principal is None or principal.kind != "device":
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED, "invalid or missing credentials"
        )
    return principal


def _ws_origin_allowed(websocket: WebSocket, settings: Settings) -> bool:
    """Reject cross-site WebSocket upgrades. A missing Origin (non-browser clients)
    is allowed; when present, Origin must match PUBLIC_BASE_URL scheme/host/port."""
    origin = websocket.headers.get("origin")
    if not origin:
        return True
    want = urlsplit(settings.PUBLIC_BASE_URL)
    got = urlsplit(origin)
    return (got.scheme, got.hostname, got.port) == (want.scheme, want.hostname, want.port)


# Grace on top of the call-token TTL when scoping a call-token-minted TURN
# credential, so the relay survives the ICE-gather + offer/answer handshake.
_TURN_CRED_SETUP_MARGIN_SECONDS = 120


def _coturn_credentials(settings: Settings, ttl_seconds: int) -> tuple[str, str, int]:
    exp = int(time.time()) + ttl_seconds
    username = f"{exp}:linkid"
    mac = hmac.new(
        settings.COTURN_STATIC_AUTH_SECRET.encode(),
        username.encode(),
        hashlib.sha1,
    ).digest()
    credential = base64.b64encode(mac).decode()
    return username, credential, exp


# ---------------- security headers ----------------

# Applied via setdefault so a route with a stricter CSP wins.
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Strict-Transport-Security": "max-age=63072000",  # no includeSubDomains (siblings may be HTTP)
}


def _call_csp(nonce: str) -> str:
    """App-shell CSP for /call. The per-request nonce gates the inline
    runtime-config script. style-src requires 'unsafe-inline' because the UI uses
    React inline style="" attributes, which carry no nonce or hash; scripts stay
    strict ('self' + nonce)."""
    return "; ".join([
        "default-src 'self'",
        f"script-src 'self' 'nonce-{nonce}'",
        "style-src 'self' 'unsafe-inline'",  # required by React inline styles
        "img-src 'self' data: blob:",
        "media-src 'self' blob:",
        "font-src 'self' data:",
        "connect-src 'self'",
        "worker-src 'self'",
        "manifest-src 'self'",
        "object-src 'none'",
        "base-uri 'self'",
        "frame-ancestors 'none'",
        "form-action 'self'",
    ])


def add_security_headers(app) -> None:
    @app.middleware("http")
    async def _set_security_headers(request: Request, call_next):
        response = await call_next(request)
        for key, value in SECURITY_HEADERS.items():
            response.headers.setdefault(key, value)
        return response


# ---------------- upload safety ----------------

def _reject_if_content_length_over(request: Request, limit: int) -> None:
    """Advisory fast-reject; the header can lie, so MediaStore.stream_save is authoritative."""
    raw = request.headers.get("content-length")
    if raw is None:
        return
    try:
        declared = int(raw)
    except ValueError:
        return
    if declared > limit:
        raise HTTPException(
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            f"upload too large (max {limit} bytes)",
        )


def _parse_media_type(media_type: str) -> MediaType:
    try:
        return MediaType(media_type)
    except ValueError:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"bad mediaType: {media_type}")


# Client-generated upload idempotency keys: hex UUIDs or similar opaque ids.
_CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9-]{8,64}$")


async def _store_and_broadcast_upload(
    request: Request,
    file: UploadFile,
    mt: MediaType,
    *,
    caption: Optional[str],
    sender: Optional[str],
    push_kiosk: bool,
    telegram_forward: bool,
    client_id: Optional[str] = None,
) -> str:
    """Shared write path for kiosk-capture uploads: stream the body to disk under
    a size cap, coerce the MIME, persist the row, broadcast media.new, and forward
    to the parent's Telegram chat. Returns the id.

    The row is stamped at receipt (storage.record defaults ts to now), so a
    deferred offline-queued upload lands at the time it arrives.

    client_id makes the upload idempotent: the kiosk's offline queue may resend a
    request whose response was lost, and a dupe must not re-persist or re-notify."""
    settings = get_settings()
    _reject_if_content_length_over(request, settings.MAX_UPLOAD_BYTES)
    mime = safe_mime(mt, file.content_type)
    storage = get_storage(request)
    hub = get_hub(request)
    if client_id is not None:
        existing = await storage.get_by_client_id(client_id)
        if existing is not None:
            return existing.id
    try:
        media_id, filename, size = await storage.stream_save(
            file.file, mime, settings.MAX_UPLOAD_BYTES,
        )
    except UploadTooLarge as e:
        raise HTTPException(
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            f"upload too large (max {e.limit} bytes)",
        )
    if size == 0:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "empty body")
    try:
        row = await storage.record(
            media_id, mt, mime, filename, caption=caption, sender=sender,
            size_bytes=size, client_id=client_id,
        )
    except sqlite3.IntegrityError:
        # Concurrent retry with the same client_id won the insert; drop our blob
        # and answer with the winner.
        await storage.remove_blob(filename)
        existing = await storage.get_by_client_id(client_id) if client_id else None
        if existing is None:
            raise
        return existing.id
    await hub.emit_media_new(row, settings.PUBLIC_BASE_URL, push_kiosk=push_kiosk)
    if telegram_forward:
        tg = get_telegram(request)
        if tg is not None:
            try:
                await tg.send_kiosk_media(row)
            except Exception:
                log.exception("send_kiosk_media failed")
    return media_id


# ---------------- health & config ----------------

@router.get("/healthz")
async def healthz() -> dict:
    """Public liveness probe; presence data is in the token-gated /presence endpoint."""
    return {"ok": True, "time": int(time.time())}


@router.get("/presence", dependencies=[Depends(require_device)])
async def presence(hub: Annotated[Hub, Depends(get_hub)]) -> dict:
    return {
        "kioskOnline": hub.kiosk_online,
        "parentOnline": hub.parent_online,
        "time": int(time.time()),
        "version": ASSET_VERSION,
    }


@router.get("/version")
async def version() -> dict:
    return {"version": ASSET_VERSION}


@router.get("/config")
async def turn_config(
    settings: Annotated[Settings, Depends(get_settings)],
    principal: Annotated[Principal, Depends(require_call_or_device)],
) -> dict:
    host = settings.COTURN_HOST
    # Cap a call-token-minted TURN credential to the call-token lifetime (+ setup
    # margin) so it can't outlive the token that authorized it; a per-device token
    # keeps the full TURN TTL.
    ttl = settings.TURN_CRED_TTL_SECONDS
    if principal.kind == "call":
        ttl = min(ttl, settings.CALL_TOKEN_TTL_SECONDS + _TURN_CRED_SETUP_MARGIN_SECONDS)
    username, credential, exp = _coturn_credentials(settings, ttl)
    return {
        "iceServers": [
            {"urls": [f"stun:{host}:{settings.COTURN_PORT}"]},
            {
                # TCP relay alongside UDP: cellular carriers often block UDP to
                # arbitrary ports. The browser prefers UDP and falls back to TCP.
                "urls": [
                    f"turn:{host}:{settings.COTURN_PORT}?transport=udp",
                    f"turn:{host}:{settings.COTURN_PORT}?transport=tcp",
                ],
                "username": username,
                "credential": credential,
            },
        ],
        "expiresAt": exp,
    }


# ---------------- media (device tokens only) ----------------
# These read/serve the library and accept kiosk captures, so they require a
# per-device token (require_device). A call-join token is rejected here.

@router.get("/media/latest", dependencies=[Depends(require_device)])
async def media_latest(
    storage: Annotated[MediaStore, Depends(get_storage)],
) -> dict:
    row = await storage.latest()
    if row is None:
        return {"mediaId": None}
    settings = get_settings()
    seen = await storage.seen_roles(row.id)
    reactions = await storage.list_reactions(row.id)
    return media_summary(row, settings.PUBLIC_BASE_URL, seen, reactions)


@router.get("/media/recent", dependencies=[Depends(require_device)])
async def media_recent(
    storage: Annotated[MediaStore, Depends(get_storage)],
    limit: int | None = None,
) -> dict:
    # No ?limit → the whole library (byte-capped); a positive limit pages.
    rows = await storage.recent(limit if limit is None else max(1, limit))
    settings = get_settings()
    ids = [r.id for r in rows]
    seen = await storage.seen_map(ids)
    reactions = await storage.reactions_map(ids)
    return {
        "items": [
            media_summary(
                r, settings.PUBLIC_BASE_URL,
                seen.get(r.id, set()), reactions.get(r.id, []),
            )
            for r in rows
        ],
    }


@router.get("/media/manifest", dependencies=[Depends(require_device)])
async def media_manifest(
    storage: Annotated[MediaStore, Depends(get_storage)],
) -> dict:
    """Full id list of the current library; clients reconcile their offline caches
    against it (anything cached but absent here was removed server-side). Must be
    registered before the /media/{media_id} catch-all below."""
    return {"ids": await storage.all_media_ids()}


@router.get("/media/{media_id}", dependencies=[Depends(require_device)])
async def media_blob(
    media_id: str,
    storage: Annotated[MediaStore, Depends(get_storage)],
):
    row = await storage.get(media_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "media not found")
    path = storage.path_for(row.filename)
    if not path.exists():
        raise HTTPException(status.HTTP_410_GONE, "media file missing")
    return FileResponse(
        path,
        media_type=row.mime,
        filename=row.filename,
        headers={
            "Content-Security-Policy": "default-src 'none'; sandbox; frame-ancestors 'none'",
            "X-Content-Type-Options": "nosniff",
            # Content for a given id never changes, so let HTTP caches keep it.
            "Cache-Control": "private, max-age=31536000, immutable",
        },
    )


# ---------------- mark seen ----------------

@router.post("/media/seen")
async def media_seen(
    payload: dict,
    storage: Annotated[MediaStore, Depends(get_storage)],
    hub: Annotated[Hub, Depends(get_hub)],
    device: Annotated[Principal, Depends(require_device)],
) -> dict:
    media_id = payload.get("mediaId")
    if not media_id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "mediaId required")
    role = device.role  # role is bound to the credential, never client-claimed
    changed = await storage.mark_seen(media_id, role)
    if changed:
        await hub.emit_media_seen(media_id, role)
    return {"ok": True, "changed": changed}


# ---------------- kiosk upload (token-only) ----------------

@router.post("/kiosk/upload", dependencies=[Depends(require_device)])
async def kiosk_upload(
    request: Request,
    file: UploadFile = File(...),
    mediaType: str = Form(...),
    clientId: Optional[str] = Form(None),
) -> dict:
    if clientId is not None and not _CLIENT_ID_RE.fullmatch(clientId):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "bad clientId")
    media_id = await _store_and_broadcast_upload(
        request, file, _parse_media_type(mediaType),
        caption=None, sender="kiosk",
        push_kiosk=False, telegram_forward=True,
        client_id=clientId,
    )
    return {"ok": True, "mediaId": media_id}


# ---------------- /call (static page) ----------------

@router.get("/call")
async def call_page(request: Request) -> Response:
    settings = get_settings()
    runtime_config = {
        "reactions": {"quick": settings.REACTION_QUICK_EMOJIS},
        "call": {
            "reconnectGraceSeconds": settings.CALL_RECONNECT_GRACE_SECONDS,
        },
    }
    nonce = secrets.token_urlsafe(16)  # per-request; safe to embed in the no-store CSP
    response = templates.TemplateResponse(
        request,
        "call.html",
        {
            "asset_version": ASSET_VERSION,
            "runtime_config": runtime_config,
            "csp_nonce": nonce,
        },
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
            "Content-Security-Policy": _call_csp(nonce),
        },
    )
    cred = request.query_params.get("dt") or request.query_params.get("token")
    principal = await _authenticate(get_storage(request), cred) if cred else None
    if principal is not None and principal.kind == "device":
        # Only a per-device token may seed the session cookie, never a call-join token.
        # Secure follows scheme: a Secure cookie on plain HTTP is silently dropped.
        secure = settings.PUBLIC_BASE_URL.lower().startswith("https")
        response.set_cookie(
            SESSION_COOKIE_NAME, cred,
            max_age=SESSION_COOKIE_MAX_AGE, httponly=True, secure=secure,
            samesite="lax", path="/",
        )
    return response


# ---------------- PWA + Web Push ----------------

# ---------------- pairing ----------------

_PAIR_EXPIRED_HTML = (
    "<!doctype html><meta charset=utf-8>"
    "<meta name=viewport content='width=device-width,initial-scale=1'>"
    "<title>LinKid pairing</title>"
    "<body style='font-family:-apple-system,system-ui,sans-serif;background:#0F121A;"
    "color:#EEF2F8;display:flex;min-height:100vh;align-items:center;justify-content:center;"
    "text-align:center;margin:0;padding:24px'>"
    "<div><div style='font-size:48px'>⏰</div><h2>Pairing link expired</h2>"
    "<p style='color:#9FB0C4'>Ask the bot for a fresh <code>/pair</code> link and open "
    "it on this device within 15 minutes.</p></div>"
)


def _pair_confirm_html(code: str) -> str:
    """One-tap confirmation page; code in a POST form so a drive-by GET can't consume it."""
    safe = html.escape(code, quote=True)
    return (
        "<!doctype html><meta charset=utf-8>"
        "<meta name=viewport content='width=device-width,initial-scale=1'>"
        "<title>LinKid pairing</title>"
        "<body style='font-family:-apple-system,system-ui,sans-serif;background:#0F121A;"
        "color:#EEF2F8;display:flex;min-height:100vh;align-items:center;justify-content:center;"
        "text-align:center;margin:0;padding:24px'>"
        "<form method=post action='/pair' style='max-width:22rem'>"
        f"<input type=hidden name=code value=\"{safe}\">"
        "<div style='font-size:48px'>🔗</div><h2>Pair this device</h2>"
        "<p style='color:#9FB0C4'>Tap below to finish pairing this device with "
        "LinKid, then use <b>Add to Home Screen</b>.</p>"
        "<button type=submit style='font-size:1.1rem;padding:12px 28px;border:0;"
        "border-radius:12px;background:#8F7BF0;color:#0F121A;font-weight:600'>"
        "Pair this device</button></form>"
    )


@router.get("/pair")
async def pair_confirm(code: str = Query(...)) -> Response:
    """Side-effect-free: link previews issue GETs that would burn the single-use code; consume happens in POST."""
    return Response(
        _pair_confirm_html(code),
        media_type="text/html; charset=utf-8",
        headers={"Cache-Control": "no-store"},
    )


@router.post("/pair")
async def pair(request: Request, code: str = Form(...)) -> Response:
    """Consume a single-use pairing code, mint a per-device token, and redirect
    into the app. The token is delivered via the httpOnly session cookie, never in
    the redirect URL, so it can't leak into an access log."""
    storage = get_storage(request)
    settings = get_settings()
    consumed = await storage.consume_pairing_code(code)
    if consumed is None:
        return Response(
            _PAIR_EXPIRED_HTML,
            media_type="text/html; charset=utf-8",
            status_code=status.HTTP_410_GONE,
            headers={"Cache-Control": "no-store"},
        )
    role, label = consumed
    device_id, token = await storage.create_device(role, label)
    log.info("paired device id=%s role=%s label=%r", device_id, role, label)
    response = RedirectResponse(
        url=f"/call?role={role}",
        status_code=status.HTTP_303_SEE_OTHER,
        headers={"Cache-Control": "no-store"},
    )
    # Secure follows scheme: a Secure cookie on plain HTTP is silently dropped.
    secure = settings.PUBLIC_BASE_URL.lower().startswith("https")
    response.set_cookie(
        SESSION_COOKIE_NAME, token,
        max_age=SESSION_COOKIE_MAX_AGE, httponly=True, secure=secure,
        samesite="lax", path="/",
    )
    return response


@router.get("/manifest.webmanifest")
async def manifest(role: str = "kiosk", dt: Optional[str] = None) -> dict:
    """Unauthenticated by necessity; must not embed a server secret — only echoes the dt the caller already holds."""
    safe_role = role if role in ("kiosk", "parent") else "kiosk"
    start_url = f"/call?role={safe_role}&dt={dt}" if dt else f"/call?role={safe_role}"
    if safe_role == "kiosk":  # ASCII-only names: emoji breaks Apple Configurator PayloadIdentifier validation
        name = "LinKid Kiosk"
        short_name = "LinKid"
    else:
        name = "LinKid — Parent"
        short_name = "LinKid"
    return {
        "name": name,
        "short_name": short_name,
        "start_url": start_url,
        "scope": "/",
        "display": "standalone",
        "orientation": "portrait",
        "background_color": "#0F121A",
        "theme_color": "#8F7BF0",
        "icons": [
            {"src": "/static/icons/icon-192.png",          "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": "/static/icons/icon-512.png",          "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": "/static/icons/icon-maskable-192.png", "sizes": "192x192", "type": "image/png", "purpose": "maskable"},
            {"src": "/static/icons/icon-maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
        ],
    }


@router.get("/sw.js")
async def service_worker() -> Response:
    return FileResponse(STATIC_DIR / "sw.js", media_type="application/javascript")


@router.get("/push/vapid-public-key")
async def vapid_public_key() -> dict:
    settings = get_settings()
    return {"publicKey": settings.VAPID_PUBLIC_KEY}


@router.post("/push/subscribe")
async def push_subscribe(
    request: Request,
    payload: dict,
    device: Annotated[Principal, Depends(require_device)],
) -> dict:
    # Role comes from the authenticated device, never the request body.
    role = device.role
    sub = payload.get("subscription") or {}
    endpoint = sub.get("endpoint")
    keys = sub.get("keys") or {}
    p256dh = keys.get("p256dh")
    auth = keys.get("auth")
    if not endpoint or not p256dh or not auth:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "missing subscription fields")
    storage = get_storage(request)
    ua = request.headers.get("user-agent")
    await storage.upsert_push_subscription(role, endpoint, p256dh, auth, ua)
    log.info("push: subscribed role=%s endpoint=%s", role, endpoint[:64])
    return {"ok": True}


@router.post("/push/unsubscribe")
async def push_unsubscribe(
    request: Request,
    payload: dict,
    device: Annotated[Principal, Depends(require_device)],
) -> dict:
    endpoint = payload.get("endpoint")
    if not endpoint:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "endpoint required")
    storage = get_storage(request)
    # Scope to the authenticated role so one role can't drop another's subscription.
    await storage.delete_push_subscription(endpoint, role=device.role)
    return {"ok": True}


# ---------------- /ws ----------------

@router.websocket("/ws")
async def ws_endpoint(
    websocket: WebSocket,
    role: str = Query(...),
    token: Optional[str] = Query(None),
    dt: Optional[str] = Query(None),
) -> None:
    settings = get_settings()
    if not _ws_origin_allowed(websocket, settings):
        log.warning(
            "ws: rejected cross-origin upgrade origin=%s", websocket.headers.get("origin"),
        )
        await websocket.close(code=4403)
        return
    storage: MediaStore = websocket.app.state.storage
    candidate = dt or token or websocket.cookies.get(SESSION_COOKIE_NAME)
    principal = await _authenticate(storage, candidate)
    if principal is None:
        await websocket.close(code=4401)
        return
    try:
        role_enum = Role(role)
    except ValueError:
        await websocket.close(code=4400)
        return
    if role_enum == Role.server:
        await websocket.close(code=4400)
        return
    # The socket's role must match the role bound to its credential.
    if principal.role != role_enum.value:
        log.warning(
            "ws: role mismatch — principal kind=%s role=%s requested role=%s; closing",
            principal.kind, principal.role, role_enum.value,
        )
        await websocket.close(code=4403)
        return

    hub: Hub = websocket.app.state.hub
    await websocket.accept()
    if principal.device_id is not None:
        await storage.touch_device(principal.device_id)
    await hub.connect(websocket, role_enum, device_id=principal.device_id)
    try:
        while True:
            raw = await websocket.receive_text()
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                log.warning("ws: non-json frame from %s", role_enum.value)
                continue
            await hub.handle_envelope(role_enum, data)
    except WebSocketDisconnect:
        pass
    except Exception:
        log.exception("ws loop error role=%s", role_enum.value)
    finally:
        await hub.disconnect(websocket, role_enum)
