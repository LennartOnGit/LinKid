"""Per-device pairing: storage, auth, pairing endpoint, manifest, admin CLI."""
import io

import pytest

from app.models import MediaType


async def _add_media(store, data: bytes = b"x", mime="image/jpeg", mt=MediaType.photo):
    media_id, filename, _ = await store.stream_save(io.BytesIO(data), mime, len(data) + 1)
    return await store.record(media_id, mt, mime, filename, caption=None)


async def test_create_and_verify_device(store):
    device_id, token = await store.create_device("kiosk", "Kid iPad")
    assert token.startswith(device_id + ".")
    dev = await store.verify_device(token)
    assert dev is not None
    assert dev.id == device_id
    assert dev.role == "kiosk"
    assert dev.label == "Kid iPad"


async def test_create_device_rejects_bad_role(store):
    # role must be one of ROLES ("parent"/"kiosk"); anything else fails closed
    # rather than minting a device/pairing code with an unrecognized role.
    with pytest.raises(ValueError):
        await store.create_device("bogus")
    with pytest.raises(ValueError):
        await store.create_pairing_code("bogus")


async def test_verify_rejects_bad_tokens(store):
    device_id, token = await store.create_device("parent", None)
    assert await store.verify_device(None) is None
    assert await store.verify_device("") is None
    assert await store.verify_device("garbage-no-dot") is None
    assert await store.verify_device(f"{device_id}.wrongsecret") is None
    assert await store.verify_device("nonexistent.secret") is None


async def test_revoke_device(store):
    device_id, token = await store.create_device("parent", None)
    assert await store.verify_device(token) is not None
    assert await store.revoke_device(device_id) is True
    assert await store.verify_device(token) is None        # revoked => denied
    assert await store.revoke_device(device_id) is False   # already gone


async def test_list_and_count_devices(store):
    await store.create_device("kiosk", "a")
    await store.create_device("parent", "b")
    await store.create_device("parent", "c")
    assert await store.count_devices() == 3
    assert await store.count_devices("parent") == 2
    assert await store.count_devices("kiosk") == 1
    devices = await store.list_devices()
    assert {d["role"] for d in devices} == {"kiosk", "parent"}
    assert all("secret_hash" not in d for d in devices)    # never expose the hash


async def test_secret_is_stored_only_as_hash(store):
    device_id, token = await store.create_device("kiosk", None)
    secret = token.split(".", 1)[1]
    async with store.conn.execute(
        "SELECT secret_hash FROM device WHERE id = ?", (device_id,)
    ) as cur:
        row = await cur.fetchone()
    assert row["secret_hash"] != secret
    assert len(row["secret_hash"]) == 64  # sha256 hex


async def test_pairing_code_single_use(store):
    code = await store.create_pairing_code("kiosk", "Kid iPad")
    assert await store.consume_pairing_code(code) == ("kiosk", "Kid iPad")
    assert await store.consume_pairing_code(code) is None  # single-use


async def test_pairing_code_expiry(store):
    code = await store.create_pairing_code("parent", None, ttl_seconds=-1)
    assert await store.consume_pairing_code(code) is None


async def test_create_pairing_code_purges_expired(store):
    # Lazy GC: minting a new code prunes already-expired ones in the same write.
    await store.create_pairing_code("kiosk", None, ttl_seconds=-1)     # already expired
    await store.create_pairing_code("parent", None, ttl_seconds=3600)  # valid; triggers GC
    async with store.conn.execute("SELECT COUNT(*) AS n FROM pairing_code") as cur:
        row = await cur.fetchone()
    assert row["n"] == 1  # only the still-valid code remains


# ---------------- auth: device tokens via bearer / query / cookie ----------------

async def test_device_token_via_bearer(client, store):
    _, token = await store.create_device("parent", "p")
    r = await client.get("/presence", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200


async def test_device_token_via_query(client, store):
    _, token = await store.create_device("kiosk", None)
    assert (await client.get("/presence", params={"dt": token})).status_code == 200


async def test_device_token_via_cookie(client, store):
    _, token = await store.create_device("parent", None)
    r = await client.get("/presence", headers={"Cookie": f"linkid_session={token}"})
    assert r.status_code == 200


async def test_revoked_device_denied(client, store):
    device_id, token = await store.create_device("parent", None)
    assert (await client.get("/presence", params={"dt": token})).status_code == 200
    await store.revoke_device(device_id)
    assert (await client.get("/presence", params={"dt": token})).status_code == 401


async def test_unpaired_credential_denied(client):
    # No device token, no cookie — auth is per-device only.
    assert (await client.get("/presence")).status_code == 401
    assert (await client.get("/presence", params={"dt": "bogus.token"})).status_code == 401


async def test_call_sets_session_cookie_with_valid_token(client, store):
    _, token = await store.create_device("kiosk", None)
    r = await client.get("/call", params={"role": "kiosk", "dt": token})
    assert r.status_code == 200
    setck = r.headers.get("set-cookie", "")
    assert "linkid_session=" in setck and "HttpOnly" in setck


async def test_call_no_cookie_without_token(client):
    r = await client.get("/call", params={"role": "kiosk"})
    assert r.status_code == 200
    assert "linkid_session=" not in r.headers.get("set-cookie", "")


async def test_call_cookie_secure_on_https(client, store):
    # PUBLIC_BASE_URL is https in the test settings -> Secure cookie.
    _, token = await store.create_device("kiosk", None)
    r = await client.get("/call", params={"role": "kiosk", "dt": token})
    assert "Secure" in r.headers.get("set-cookie", "")


async def test_call_cookie_not_secure_on_http(client, store, settings):
    # On a plain-HTTP LAN deployment a Secure cookie would be silently dropped,
    # so it must be omitted.
    settings.PUBLIC_BASE_URL = "http://lan.local:8080"
    _, token = await store.create_device("kiosk", None)
    r = await client.get("/call", params={"role": "kiosk", "dt": token})
    setck = r.headers.get("set-cookie", "")
    assert "linkid_session=" in setck and "Secure" not in setck


# ---------------- pairing endpoint + manifest ----------------

async def test_pair_post_sets_cookie_and_redirects_without_token(client, store):
    code = await store.create_pairing_code("kiosk", "Kid iPad")
    r = await client.post("/pair", data={"code": code})
    assert r.status_code == 303
    loc = r.headers["location"]
    # The token must NOT ride the redirect URL (keeps it out of access logs)...
    assert loc == "/call?role=kiosk"
    assert "dt=" not in loc and "token=" not in loc
    # ...it's delivered via the httpOnly session cookie instead.
    setck = r.headers.get("set-cookie", "")
    assert "linkid_session=" in setck and "httponly" in setck.lower()
    token = setck.split("linkid_session=", 1)[1].split(";", 1)[0]
    # And that cookie's token is a real, usable device credential.
    assert (await client.get("/presence", params={"dt": token})).status_code == 200
    assert await store.count_devices("kiosk") == 1


async def test_pair_post_rejects_bad_code(client):
    assert (await client.post("/pair", data={"code": "nope"})).status_code == 410


async def test_pair_code_single_use_via_endpoint(client, store):
    code = await store.create_pairing_code("parent", None)
    assert (await client.post("/pair", data={"code": code})).status_code == 303
    assert (await client.post("/pair", data={"code": code})).status_code == 410


async def test_pair_get_is_side_effect_free(client, store):
    # GET renders a confirmation page and must NOT consume the code, so a link
    # preview / URL scanner / forward can't burn the single-use grant.
    code = await store.create_pairing_code("kiosk", None)
    r = await client.get("/pair", params={"code": code})
    assert r.status_code == 200
    assert "Pair this device" in r.text
    assert await store.count_devices("kiosk") == 0          # not consumed by GET
    # The deliberate POST still works afterwards.
    assert (await client.post("/pair", data={"code": code})).status_code == 303
    assert await store.count_devices("kiosk") == 1


async def test_pair_get_escapes_reflected_code(client):
    r = await client.get("/pair", params={"code": 'x"><script>alert(1)</script>'})
    assert r.status_code == 200
    assert "<script>alert(1)</script>" not in r.text        # reflected code escaped


async def test_manifest_uses_dt_when_provided(client):
    r = await client.get("/manifest.webmanifest", params={"role": "kiosk", "dt": "abc.def"})
    assert r.json()["start_url"] == "/call?role=kiosk&dt=abc.def"


async def test_manifest_no_dt_is_tokenless(client):
    # The manifest is unauthenticated by necessity, so it must NEVER embed a
    # server-side secret. With no dt the start_url is tokenless (the installed
    # app authenticates via the session cookie set on /call during pairing).
    r = await client.get("/manifest.webmanifest", params={"role": "parent"})
    start_url = r.json()["start_url"]
    assert start_url == "/call?role=parent"
    assert "token=" not in start_url
    assert "dt=" not in start_url


# ---------------- token-free media URLs (cookie-authed) ----------------

async def _upload_one(client, token) -> str:
    files = {"file": ("c.jpg", io.BytesIO(b"\xff\xd8ok"), "image/jpeg")}
    r = await client.post(
        "/kiosk/upload", headers={"Authorization": f"Bearer {token}"},
        data={"mediaType": "photo"}, files=files,
    )
    return r.json()["mediaId"]


async def test_media_recent_urls_carry_no_token(client, parent_device):
    mid = await _upload_one(client, parent_device)
    r = await client.get(
        "/media/recent", headers={"Authorization": f"Bearer {parent_device}"},
    )
    items = r.json()["items"]
    assert items and items[0]["mediaId"] == mid
    assert "token=" not in items[0]["url"]
    assert items[0]["url"].endswith(f"/media/{mid}")


async def test_media_blob_authenticates_via_cookie(client, store):
    _, devtoken = await store.create_device("parent", None)
    mid = await _upload_one(client, devtoken)
    # No query token, no bearer — an <img>-style GET authed purely by the cookie.
    r = await client.get(f"/media/{mid}", headers={"Cookie": f"linkid_session={devtoken}"})
    assert r.status_code == 200
    assert r.content == b"\xff\xd8ok"


# ---------------- admin CLI device commands ----------------

async def test_admin_devices_and_revoke(store, capsys):
    from app.admin import cmd_devices, cmd_revoke
    device_id, _ = await store.create_device("kiosk", "Kid iPad")
    await cmd_devices(store)
    out = capsys.readouterr().out
    assert device_id in out and "Kid iPad" in out
    await cmd_revoke(store, device_id)
    assert capsys.readouterr().out.startswith("revoked")
    assert await store.count_devices() == 0


async def test_admin_mkdevice_prints_usable_token(store, settings, monkeypatch, capsys):
    from app import admin as admin_module
    monkeypatch.setattr(admin_module, "get_settings", lambda: settings)
    await admin_module.cmd_mkdevice(store, "kiosk", ["Kid", "iPad"])
    out = capsys.readouterr().out
    token = next(l for l in out.splitlines() if l.startswith("device token:")).split(":", 1)[1].strip()
    dev = await store.verify_device(token)
    assert dev is not None and dev.role == "kiosk" and dev.label == "Kid iPad"
    assert "dt=" in out  # call URL uses the per-device dt param


# ---------------- admin CLI: backup ----------------

async def test_admin_backup_writes_snapshot_with_media_count(store, settings, capsys, tmp_path):
    import aiosqlite

    from app.admin import cmd_backup

    await _add_media(store)
    await _add_media(store)

    dest = tmp_path / "backups"
    dest.mkdir()
    rc = await cmd_backup(settings.DB_PATH, str(dest))
    assert rc == 0

    out = capsys.readouterr().out
    assert "media rows : 2" in out
    # Help/output must call out that blobs are not included.
    assert "media" in out.lower() and "separately" in out.lower()

    files = list(dest.glob("linkid-*.sqlite"))
    assert len(files) == 1
    snap = files[0]
    assert snap.stat().st_size > 0
    # The snapshot is a real, queryable SQLite DB with the rows in it.
    conn = await aiosqlite.connect(snap)
    try:
        async with conn.execute("SELECT COUNT(*) FROM media") as cur:
            (n,) = await cur.fetchone()
    finally:
        await conn.close()
    assert n == 2
    # VACUUM INTO produces a standalone file, no sidecar WAL/SHM.
    assert not snap.with_name(snap.name + "-wal").exists()


async def test_admin_backup_explicit_file_path(store, settings, capsys, tmp_path):
    from app.admin import cmd_backup

    target = tmp_path / "nested" / "snap.sqlite"
    rc = await cmd_backup(settings.DB_PATH, str(target))
    assert rc == 0
    assert target.exists()
    assert f"backup written: {target}" in capsys.readouterr().out


async def test_admin_backup_refuses_overwrite(store, settings, capsys, tmp_path):
    from app.admin import cmd_backup

    target = tmp_path / "snap.sqlite"
    target.write_text("existing")
    rc = await cmd_backup(settings.DB_PATH, str(target))
    assert rc == 1
    assert target.read_text() == "existing"  # untouched


# ---------------- admin CLI: purge hardening ----------------

async def test_admin_purge_dry_run_reports_count_without_deleting(store, capsys):
    from app.admin import cmd_purge

    await _add_media(store)
    await _add_media(store)
    await _add_media(store)

    rc = await cmd_purge(store, assume_yes=False, dry_run=True)
    assert rc == 0
    out = capsys.readouterr().out
    assert "[dry-run]" in out and "3" in out
    # Nothing deleted.
    assert len(await store.all_media_ids()) == 3


async def test_admin_purge_yes_prints_count_and_deletes(store, capsys):
    from app.admin import cmd_purge

    await _add_media(store)
    await _add_media(store)

    rc = await cmd_purge(store, assume_yes=True)
    assert rc == 0
    assert "purged 2 files" in capsys.readouterr().out
    assert await store.all_media_ids() == []


async def test_admin_purge_non_tty_without_yes_aborts_with_count(store, capsys, monkeypatch):
    from app.admin import cmd_purge

    await _add_media(store)
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)

    rc = await cmd_purge(store, assume_yes=False)
    assert rc == 1
    err = capsys.readouterr().err
    assert "1 media file" in err and "--yes" in err
    # Aborted: nothing deleted.
    assert len(await store.all_media_ids()) == 1
