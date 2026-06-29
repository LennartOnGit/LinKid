"""HTTP API / route tests."""
import io

import pytest

from tests._helpers import make_blob


# ---------------- healthz / presence split ----------------

async def test_healthz_is_public_and_leaks_no_presence(client):
    r = await client.get("/healthz")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert "kioskOnline" not in body
    assert "parentOnline" not in body
    assert "version" not in body


async def test_presence_requires_token(client):
    assert (await client.get("/presence")).status_code == 401


async def test_presence_with_token(client, auth_headers):
    r = await client.get("/presence", headers=auth_headers)
    assert r.status_code == 200
    body = r.json()
    assert body["kioskOnline"] is False
    assert body["parentOnline"] is False
    assert "version" in body


async def test_presence_rejects_call_token(client):
    # /presence is gated by require_device — a stateless call-join token (which
    # authenticates only the call endpoints) must NOT pass it.
    from app import call_tokens
    call_tokens.configure("presence-test-secret")
    tok = call_tokens.mint("parent", 900)
    r = await client.get("/presence", headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 401


# ---------------- vapid public key ungated ----------------

async def test_vapid_public_key_needs_no_token(client):
    r = await client.get("/push/vapid-public-key")
    assert r.status_code == 200
    assert r.json()["publicKey"] == "pub"


# ---------------- role is bound to the credential (HTTP parity with /ws) -------

async def test_media_seen_device_role_overrides_claimed(client, store):
    """A paired kiosk device marks media seen as 'kiosk' even if it claims
    'parent' in the body — the credential's role wins, never the payload's."""
    _, token = await store.create_device("kiosk", None)
    mid, fn = await make_blob(store,b"x", "image/jpeg")
    from app.models import MediaType
    await store.record(mid, MediaType.photo, "image/jpeg", fn, caption=None)
    r = await client.post(
        "/media/seen",
        headers={"Authorization": f"Bearer {token}"},
        json={"mediaId": mid, "role": "parent"},  # spoof attempt
    )
    assert r.status_code == 200
    seen = await store.seen_roles(mid)
    assert seen == {"kiosk"}  # attributed to the device's real role, not 'parent'


# ---------------- /call renders via Jinja ----------------

async def test_call_page_renders_with_version_and_config(client):
    r = await client.get("/call?role=parent")
    assert r.status_code == 200
    html = r.text
    # Asset version was substituted, not left as a literal placeholder.
    assert "/static/app.bundle.js?v=" in html
    assert "{{ asset_version }}" not in html
    # Self-hosted, pre-built bundle — no CDN, no in-browser Babel.
    assert "unpkg.com" not in html
    assert "text/babel" not in html
    assert "/static/vendor/react.production.min.js" in html
    # Runtime config injected as a JS global.
    assert "window.LINKID_RUNTIME_CONFIG" in html
    assert "reconnectGraceSeconds" in html
    assert r.headers["cache-control"].startswith("no-store")


# ---------------- kiosk upload (offloaded write) ----------------

async def test_kiosk_upload_persists_and_serves(client, auth_headers, store):
    files = {"file": ("c.jpg", io.BytesIO(b"\xff\xd8jpegbytes"), "image/jpeg")}
    r = await client.post(
        "/kiosk/upload", headers=auth_headers,
        data={"mediaType": "photo"}, files=files,
    )
    assert r.status_code == 200
    media_id = r.json()["mediaId"]
    # The blob is fetchable back via the token-gated media route.
    blob = await client.get(f"/media/{media_id}", headers=auth_headers)
    assert blob.status_code == 200
    assert blob.content == b"\xff\xd8jpegbytes"


# ---------------- kiosk upload: idempotency + capture time ----------------

async def test_kiosk_upload_same_client_id_dedupes(client, auth_headers, store, settings):
    # The offline queue retries with the same clientId when a response is lost;
    # the second attempt must return the first id without a second row or blob.
    def files():
        return {"file": ("c.jpg", io.BytesIO(b"\xff\xd8jpegbytes"), "image/jpeg")}
    data = {"mediaType": "photo", "clientId": "11111111-2222-3333-4444-555555555555"}
    r1 = await client.post("/kiosk/upload", headers=auth_headers, data=data, files=files())
    r2 = await client.post("/kiosk/upload", headers=auth_headers, data=data, files=files())
    assert r1.status_code == 200 and r2.status_code == 200
    assert r1.json()["mediaId"] == r2.json()["mediaId"]
    assert len(await store.recent(50)) == 1
    assert len([p for p in settings.MEDIA_DIR.iterdir() if p.is_file()]) == 1


async def test_kiosk_upload_bad_client_id_rejected(client, auth_headers):
    files = {"file": ("c.jpg", io.BytesIO(b"x"), "image/jpeg")}
    r = await client.post(
        "/kiosk/upload", headers=auth_headers,
        data={"mediaType": "photo", "clientId": "bad client id!"}, files=files,
    )
    assert r.status_code == 400


async def test_kiosk_upload_stamps_at_receipt(client, auth_headers, store):
    # No device clock is trusted: the row is stamped when the upload arrives, the
    # same way the Telegram ingest path stamps. A deferred (offline-queued) upload
    # therefore lands at the time it finally reaches the server.
    import time
    files = {"file": ("c.jpg", io.BytesIO(b"x"), "image/jpeg")}
    before = int(time.time())
    r = await client.post(
        "/kiosk/upload", headers=auth_headers,
        data={"mediaType": "photo"}, files=files,
    )
    after = int(time.time())
    assert r.status_code == 200
    row = await store.get(r.json()["mediaId"])
    assert before <= row.ts <= after


async def test_kiosk_upload_ignores_client_timestamp_fields(client, auth_headers, store):
    # The endpoint doesn't declare capturedTs/capturedAgo, so a client that posts them
    # is silently ignored and the row is still receipt-stamped (never backdated by a
    # stale/queued value).
    import time
    files = {"file": ("c.jpg", io.BytesIO(b"x"), "image/jpeg")}
    before = int(time.time())
    r = await client.post(
        "/kiosk/upload", headers=auth_headers,
        data={"mediaType": "photo", "capturedTs": "1", "capturedAgo": str(60 * 86400)},
        files=files,
    )
    after = int(time.time())
    assert r.status_code == 200
    row = await store.get(r.json()["mediaId"])
    assert before <= row.ts <= after


async def test_kiosk_upload_concurrent_same_client_id_dedupes(client, auth_headers, store, settings):
    # Two retries of the same clientId fired CONCURRENTLY: both pass the early
    # get_by_client_id() check (no row yet), both stream a blob, then race into
    # record(). The write lock serializes them; the loser hits the UNIQUE
    # constraint and takes the IntegrityError recovery path (drop blob, return the
    # winner). Observable invariant either way: one row, one blob, one shared id.
    import asyncio

    def files():
        return {"file": ("c.jpg", io.BytesIO(b"\xff\xd8jpegbytes"), "image/jpeg")}
    data = {"mediaType": "photo", "clientId": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"}
    r1, r2 = await asyncio.gather(
        client.post("/kiosk/upload", headers=auth_headers, data=data, files=files()),
        client.post("/kiosk/upload", headers=auth_headers, data=data, files=files()),
    )
    assert r1.status_code == 200 and r2.status_code == 200
    assert r1.json()["mediaId"] == r2.json()["mediaId"]
    assert len(await store.recent(50)) == 1
    assert len([p for p in settings.MEDIA_DIR.iterdir() if p.is_file()]) == 1


# ---------------- media manifest (offline-cache reconciliation) ----------------

# ---------------- /config accepts a device-less call-join token ----------------

async def test_config_accepts_call_token(client):
    from app import call_tokens
    call_tokens.configure("api-test-secret")
    tok = call_tokens.mint("parent", 900)
    r = await client.get("/config", headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 200
    assert "iceServers" in r.json()


async def test_config_rejects_expired_call_token(client):
    from app import call_tokens
    call_tokens.configure("api-test-secret")
    tok = call_tokens.mint("parent", -1)
    r = await client.get("/config", headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 401


async def test_config_offers_udp_and_tcp_turn(client, auth_headers):
    # Cellular carriers often throttle/block UDP to arbitrary ports, so the relay
    # must also be reachable over TCP — both transports under one credential.
    r = await client.get("/config", headers=auth_headers)
    assert r.status_code == 200
    turn = [s for s in r.json()["iceServers"]
            if any("turn:" in u for u in s["urls"])]
    assert turn, "expected a turn server entry"
    urls = turn[0]["urls"]
    assert any("transport=udp" in u for u in urls)
    assert any("transport=tcp" in u for u in urls)


async def test_media_manifest_requires_token(client):
    assert (await client.get("/media/manifest")).status_code == 401


async def test_media_manifest_lists_all_ids(client, auth_headers, store):
    # Also guards route registration order: if /media/manifest were registered
    # after the /media/{media_id} catch-all this would 404 "media not found".
    from app.models import MediaType
    ids = set()
    for i in range(3):
        mid, fn = await make_blob(store,f"b{i}".encode(), "image/jpeg")
        await store.record(mid, MediaType.photo, "image/jpeg", fn, caption=None)
        ids.add(mid)
    r = await client.get("/media/manifest", headers=auth_headers)
    assert r.status_code == 200
    assert set(r.json()["ids"]) == ids


# ---------------- call tokens are call-scoped (no gallery access) ----------------

async def test_call_token_rejected_by_media_and_upload_endpoints(client, store):
    # A stateless call-join token authenticates the parent into a CALL (it passes
    # /config + the WS), but it must NOT be a gallery-read credential. Every
    # data-bearing media/upload endpoint requires a per-device token and rejects
    # a call token with 401 — even though the same token is accepted by /config.
    from app import call_tokens
    from app.models import MediaType
    call_tokens.configure("api-test-secret")
    tok = call_tokens.mint("parent", 900)
    headers = {"Authorization": f"Bearer {tok}"}
    mid, fn = await make_blob(store,b"x", "image/jpeg")  # a row /media/{id} could serve
    await store.record(mid, MediaType.photo, "image/jpeg", fn, caption=None)

    assert (await client.get("/config", headers=headers)).status_code == 200  # call path OK
    assert (await client.get("/media/recent", headers=headers)).status_code == 401
    assert (await client.get("/media/manifest", headers=headers)).status_code == 401
    assert (await client.get("/media/latest", headers=headers)).status_code == 401
    assert (await client.get(f"/media/{mid}", headers=headers)).status_code == 401
    upload = await client.post(
        "/kiosk/upload", headers=headers, data={"mediaType": "photo"},
        files={"file": ("c.jpg", io.BytesIO(b"x"), "image/jpeg")},
    )
    assert upload.status_code == 401


async def test_device_token_still_reads_media(client, auth_headers, store):
    # Companion guarantee: a real per-device token keeps working on the endpoints
    # the call token is refused on.
    from app.models import MediaType
    mid, fn = await make_blob(store,b"x", "image/jpeg")
    await store.record(mid, MediaType.photo, "image/jpeg", fn, caption=None)
    assert (await client.get("/media/recent", headers=auth_headers)).status_code == 200
    assert (await client.get("/media/manifest", headers=auth_headers)).status_code == 200
    assert (await client.get(f"/media/{mid}", headers=auth_headers)).status_code == 200


async def test_media_recent_returns_whole_library_uncapped(client, auth_headers, store):
    # The kiosk mirrors the full byte-capped library, so a no-limit GET must
    # return every row, newest first.
    from app.models import MediaType
    ids = []
    for i in range(60):
        mid, fn = await make_blob(store,bytes([i % 256]), "image/jpeg")
        await store.record(mid, MediaType.photo, "image/jpeg", fn, caption=None, ts=1000 + i)
        ids.append(mid)

    r = await client.get("/media/recent", headers=auth_headers)
    assert r.status_code == 200
    got = [it["mediaId"] for it in r.json()["items"]]
    assert got == list(reversed(ids))            # all 60 (no 50 ceiling), newest first


# ---------------- least-privilege: call tokens & push role binding ----------------

async def test_call_token_rejected_by_presence_and_push(client):
    # A call-join token authenticates ONLY the call endpoints (/config, /ws). It
    # must be refused on presence and every push endpoint — those are device-only.
    from app import call_tokens
    call_tokens.configure("api-test-secret")
    tok = call_tokens.mint("parent", 900)
    headers = {"Authorization": f"Bearer {tok}"}
    assert (await client.get("/config", headers=headers)).status_code == 200   # call path OK
    assert (await client.get("/presence", headers=headers)).status_code == 401
    sub = {"role": "kiosk", "subscription": {"endpoint": "https://e/x",
           "keys": {"p256dh": "p", "auth": "a"}}}
    assert (await client.post("/push/subscribe", headers=headers, json=sub)).status_code == 401
    assert (await client.post("/push/unsubscribe", headers=headers,
                              json={"endpoint": "https://e/x"})).status_code == 401


async def test_push_subscribe_role_from_principal_not_body(client, kiosk_device, store):
    # The stored role comes from the authenticated device, never the request body:
    # a kiosk credential claiming role=parent still subscribes as kiosk.
    headers = {"Authorization": f"Bearer {kiosk_device}"}
    body = {"role": "parent",  # spoof attempt — must be ignored
            "subscription": {"endpoint": "https://push/endpoint-1",
                             "keys": {"p256dh": "p", "auth": "a"}}}
    assert (await client.post("/push/subscribe", headers=headers, json=body)).status_code == 200
    kiosk_subs = await store.list_push_subscriptions(role="kiosk")
    parent_subs = await store.list_push_subscriptions(role="parent")
    assert any(s["endpoint"] == "https://push/endpoint-1" for s in kiosk_subs)
    assert not any(s["endpoint"] == "https://push/endpoint-1" for s in parent_subs)


async def test_push_unsubscribe_scoped_to_role(client, kiosk_device, store):
    # Unsubscribe is scoped to the authenticated role: a kiosk credential can't
    # drop the parent's subscription even knowing its endpoint string.
    await store.upsert_push_subscription("parent", "https://push/parent-ep", "p", "a", None)
    headers = {"Authorization": f"Bearer {kiosk_device}"}
    r = await client.post("/push/unsubscribe", headers=headers,
                          json={"endpoint": "https://push/parent-ep"})
    assert r.status_code == 200            # request succeeds...
    parent_subs = await store.list_push_subscriptions(role="parent")
    assert any(s["endpoint"] == "https://push/parent-ep" for s in parent_subs)  # ...but nothing deleted


# ---------------- media blob: Range support the SW relies on ----------------

async def test_media_blob_serves_ranges(client, auth_headers, store):
    # sw.js slices cached full bodies into 206es; on a cache miss the network
    # response must do the same job. Pin Starlette's FileResponse Range support
    # so a dependency upgrade can't silently break iOS video seeking.
    from app.models import MediaType
    mid, fn = await make_blob(store,b"0123456789", "video/mp4")
    await store.record(mid, MediaType.video, "video/mp4", fn, caption=None)
    r = await client.get(
        f"/media/{mid}", headers={**auth_headers, "Range": "bytes=2-5"},
    )
    assert r.status_code == 206
    assert r.content == b"2345"
    assert r.headers["content-range"] == "bytes 2-5/10"
