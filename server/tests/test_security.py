"""Upload limits, MIME coercion, and response security headers."""
import io
import re

import pytest


# ---------------- upload size cap ----------------

async def test_kiosk_upload_rejects_oversize(client, auth_headers, settings):
    settings.MAX_UPLOAD_BYTES = 10  # tiny cap for the test
    files = {"file": ("c.jpg", io.BytesIO(b"x" * 50), "image/jpeg")}
    r = await client.post(
        "/kiosk/upload", headers=auth_headers,
        data={"mediaType": "photo"}, files=files,
    )
    assert r.status_code == 413


async def test_upload_within_limit_ok(client, auth_headers, settings):
    settings.MAX_UPLOAD_BYTES = 1024
    files = {"file": ("c.jpg", io.BytesIO(b"\xff\xd8ok"), "image/jpeg")}
    r = await client.post(
        "/kiosk/upload", headers=auth_headers,
        data={"mediaType": "photo"}, files=files,
    )
    assert r.status_code == 200


# ---------------- mime coercion + hardened media response ----------------

async def test_unsafe_mime_is_coerced_and_media_is_hardened(client, auth_headers):
    # An attacker-declared text/html upload must never be stored/served as HTML.
    files = {"file": ("x.html", io.BytesIO(b"<script>alert(1)</script>"), "text/html")}
    r = await client.post(
        "/kiosk/upload", headers=auth_headers,
        data={"mediaType": "photo"}, files=files,
    )
    assert r.status_code == 200
    media_id = r.json()["mediaId"]

    blob = await client.get(f"/media/{media_id}", headers=auth_headers)
    assert blob.status_code == 200
    # Declared text/html was coerced to the safe default for a photo.
    ctype = blob.headers["content-type"]
    assert ctype.startswith("image/")
    assert "html" not in ctype
    # Response is locked down so even a malicious stored row can't execute.
    assert blob.headers["x-content-type-options"] == "nosniff"
    assert "default-src 'none'" in blob.headers["content-security-policy"]


async def test_global_security_headers_present(client):
    r = await client.get("/healthz")
    assert r.status_code == 200
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["referrer-policy"] == "no-referrer"
    assert r.headers["x-frame-options"] == "DENY"
    assert r.headers["strict-transport-security"].startswith("max-age=")


# ---------------- app-shell CSP with per-request nonce ----------------

async def test_call_page_csp_nonce(client):
    r = await client.get("/call?role=parent")
    assert r.status_code == 200
    csp = r.headers.get("content-security-policy", "")
    assert "script-src 'self' 'nonce-" in csp
    assert "object-src 'none'" in csp
    assert "frame-ancestors 'none'" in csp
    # The header nonce must match the inline <script nonce="..."> in the HTML,
    # or the runtime-config script would be blocked and the app wouldn't boot.
    m = re.search(r"'nonce-([A-Za-z0-9_-]+)'", csp)
    assert m, csp
    nonce = m.group(1)
    assert f'nonce="{nonce}"' in r.text


async def test_call_page_csp_nonce_is_per_request(client):
    n1 = re.search(r"'nonce-([A-Za-z0-9_-]+)'",
                   (await client.get("/call?role=parent")).headers.get("content-security-policy", ""))
    n2 = re.search(r"'nonce-([A-Za-z0-9_-]+)'",
                   (await client.get("/call?role=parent")).headers.get("content-security-policy", ""))
    assert n1 and n2 and n1.group(1) != n2.group(1)
