"""Telegram bot tests: allowlist gate, pairing, reaction mirroring, ingest limits."""
from types import SimpleNamespace

import pytest
from telegram import ReactionTypeEmoji
from telegram.ext import ApplicationHandlerStop

from app.models import MediaType
from app.signaling import Hub
from app.telegram_bot import PARENT_CHAT_KEY, TelegramService

from tests._helpers import make_blob


def _fake_update(chat_id):
    return SimpleNamespace(effective_chat=SimpleNamespace(id=chat_id))


def _service(settings, store):
    hub = Hub(storage=store)
    return TelegramService(settings, store, hub)


async def test_ignores_non_allowlisted_chat(settings, store):
    # Allowlist = {4242 (parent), 7777}; cache starts at the parent chat.
    s = settings.model_copy(update={"TELEGRAM_ALLOWED_CHAT_IDS": [7777]})
    svc = _service(s, store)
    assert svc._parent_chat_id_cache == 4242
    await svc._capture_chat(_fake_update(9999), None)
    # A stranger's chat must not become the new target.
    assert svc._parent_chat_id_cache == 4242
    assert await store.get_kv(PARENT_CHAT_KEY) is None


async def test_adopts_allowlisted_chat(settings, store):
    s = settings.model_copy(update={"TELEGRAM_ALLOWED_CHAT_IDS": [7777]})
    svc = _service(s, store)
    await svc._capture_chat(_fake_update(7777), None)
    assert svc._parent_chat_id_cache == 7777
    assert await store.get_kv(PARENT_CHAT_KEY) == "7777"


async def test_is_allowed_logic(settings, store):
    s = settings.model_copy(update={"TELEGRAM_ALLOWED_CHAT_IDS": [7777]})
    svc = _service(s, store)
    assert svc._is_allowed(4242) is True   # configured parent
    assert svc._is_allowed(7777) is True   # allowlisted
    assert svc._is_allowed(1) is False


# ---------------- fail-closed gate stops stranger updates ----------------

async def test_gate_blocks_non_allowlisted_chat(settings, store):
    # The group -2 gate must RAISE (not return) so command/media handlers in
    # group 0 never run for a stranger — a bare return wouldn't stop propagation.
    svc = _service(settings, store)  # configured parent chat = 4242
    with pytest.raises(ApplicationHandlerStop):
        await svc._gate(_fake_update(9999), None)


async def test_gate_allows_allowlisted_chat(settings, store):
    svc = _service(settings, store)
    await svc._gate(_fake_update(4242), None)  # must not raise


async def test_on_call_ignored_from_non_allowlisted_chat(settings, store):
    # Even reachable directly, on_call must not ring the kiosk for a stranger.
    svc = _service(settings, store)  # parent chat = 4242
    stranger = _pair_update(9999)
    await svc.on_call(stranger, SimpleNamespace(args=[]))
    assert stranger.message.replies == []  # no link handed out, no ring


class _MsgKb:
    def __init__(self):
        self.replies = []
        self.markups = []

    async def reply_text(self, text, **kw):
        self.replies.append(text)
        self.markups.append(kw.get("reply_markup"))


async def test_on_call_rings_and_offers_join_button(settings, store):
    from app import call_tokens
    from app.models import Role
    call_tokens.configure("tg-test-secret")
    hub = Hub(storage=store)
    rung = []

    async def fake_start_ring(initiator, mode="video"):
        rung.append((initiator, mode))

    hub.start_ring = fake_start_ring
    svc = TelegramService(settings, store, hub)
    msg = _MsgKb()
    upd = SimpleNamespace(message=msg, effective_chat=SimpleNamespace(id=4242))
    await svc.on_call(upd, SimpleNamespace(args=[]))
    # The parent dispatches the call (initiator=parent, video by default).
    assert rung == [(Role.parent, "video")]
    kb = msg.markups[-1]
    btn = kb.inline_keyboard[0][0]
    # The token rides the URL *fragment* (#ct=…), never the query, so it stays out
    # of link previews / history / access logs.
    assert "role=parent" in btn.url and "#ct=" in btn.url
    assert call_tokens.verify(btn.url.split("#ct=", 1)[1]) == "parent"


async def test_notify_incoming_call_sends_join_button(settings, store):
    from app import call_tokens
    call_tokens.configure("tg-test-secret")
    svc = _service(settings, store)               # parent chat cache = 4242
    sent = []

    class _Bot:
        async def send_message(self, chat_id, text, **kw):
            sent.append((chat_id, text, kw.get("reply_markup")))

    svc.app = SimpleNamespace(bot=_Bot())
    await svc.notify_incoming_call("video")
    assert sent and sent[0][0] == 4242
    btn = sent[0][2].inline_keyboard[0][0]
    assert "#ct=" in btn.url
    assert call_tokens.verify(btn.url.split("#ct=", 1)[1]) == "parent"


# ---------------- fail-closed default + first-run pairing ----------------

def _unconfigured(settings, **extra):
    # "No parent configured" is None, not 0: the service gates on `is not None`
    # (a chat id of 0 is implausible but valid), so 0 would seed a real
    # parent/allowlist.
    return settings.model_copy(update={
        "TELEGRAM_PARENT_CHAT_ID": None,
        "TELEGRAM_ALLOWED_CHAT_IDS": [],
        **extra,
    })


async def test_fail_closed_when_nothing_configured(settings, store):
    svc = _service(_unconfigured(settings), store)
    assert svc._has_explicit_allowlist is False
    # No pairing flag => ignore everyone, adopt nobody.
    assert svc._is_allowed(9999) is False
    await svc._capture_chat(_fake_update(9999), None)
    assert svc._parent_chat_id_cache is None
    assert await store.get_kv(PARENT_CHAT_KEY) is None


async def test_first_run_pairing_adopts_then_latches(settings, store):
    svc = _service(_unconfigured(settings, TELEGRAM_FIRST_RUN_PAIRING=True), store)
    # First contact is adopted...
    await svc._capture_chat(_fake_update(5555), None)
    assert svc._parent_chat_id_cache == 5555
    assert await store.get_kv(PARENT_CHAT_KEY) == "5555"
    # ...and the pairing window latches shut: a later stranger is refused.
    assert svc._is_allowed(6666) is False
    await svc._capture_chat(_fake_update(6666), None)
    assert svc._parent_chat_id_cache == 5555


# ---------------- reaction add/remove mirroring ----------------

def _reaction_update(chat_id, message_id, old, new):
    mr = SimpleNamespace(
        chat=SimpleNamespace(id=chat_id),
        message_id=message_id,
        old_reaction=[ReactionTypeEmoji(emoji=e) for e in old],
        new_reaction=[ReactionTypeEmoji(emoji=e) for e in new],
    )
    return SimpleNamespace(message_reaction=mr)


# ---------------- /pair command ----------------

class _Msg:
    def __init__(self):
        self.replies = []

    async def reply_text(self, text, **kw):
        self.replies.append(text)


def _pair_update(chat_id):
    return SimpleNamespace(message=_Msg(), effective_chat=SimpleNamespace(id=chat_id))


async def test_pair_command_is_parent_only(settings, store):
    svc = _service(settings, store)  # configured parent chat = 4242
    stranger = _pair_update(9999)
    await svc.on_pair(stranger, SimpleNamespace(args=["kiosk"]))
    assert "Not authorized" in stranger.message.replies[-1]
    assert await store.count_devices() == 0  # nothing minted


async def test_pair_command_issues_single_use_link(settings, store):
    svc = _service(settings, store)
    upd = _pair_update(4242)
    await svc.on_pair(upd, SimpleNamespace(args=["kiosk", "Kid", "iPad"]))
    reply = upd.message.replies[-1]
    assert "/pair?code=" in reply
    code = reply.split("/pair?code=", 1)[1].split()[0].strip()
    # The code resolves to the requested role + label, once.
    assert await store.consume_pairing_code(code) == ("kiosk", "Kid iPad")


async def test_pair_command_usage_on_bad_role(settings, store):
    svc = _service(settings, store)
    upd = _pair_update(4242)
    await svc.on_pair(upd, SimpleNamespace(args=["banana"]))
    assert "Usage:" in upd.message.replies[-1]
    assert await store.count_devices() == 0


async def test_message_reaction_mirrors_add_then_remove(settings, store):
    svc = _service(settings, store)  # settings parent chat = 4242
    mid, fn = await make_blob(store,b"x", "image/jpeg")
    await store.record(mid, MediaType.photo, "image/jpeg", fn, caption=None, sender="kiosk")
    await store.set_tg_message(mid, 4242, 555)

    # Parent adds ❤️ on Telegram -> mirrored onto the row.
    await svc.on_message_reaction(_reaction_update(4242, 555, [], ["❤️"]), None)
    assert await store.list_reactions(mid) == [{"emoji": "❤️", "role": "parent"}]

    # Parent clears it -> removal mirrored too.
    await svc.on_message_reaction(_reaction_update(4242, 555, ["❤️"], []), None)
    assert await store.list_reactions(mid) == []


async def test_message_reaction_ignored_from_non_allowlisted_chat(settings, store):
    svc = _service(settings, store)  # allowlist = {4242}
    mid, fn = await make_blob(store,b"x", "image/jpeg")
    await store.record(mid, MediaType.photo, "image/jpeg", fn, caption=None, sender="kiosk")
    # Pretend the message lives in a chat that is NOT allowlisted.
    await store.set_tg_message(mid, 9999, 555)
    await svc.on_message_reaction(_reaction_update(9999, 555, [], ["❤️"]), None)
    assert await store.list_reactions(mid) == []  # gate dropped the reaction


# ---------------- upload-size limit on the Telegram ingest path ----------------

async def test_telegram_ingest_drops_oversize_data(settings, store):
    # Authoritative backstop: even if a download slips the pre-check, _ingest adopts
    # via adopt_file, which refuses to persist a file over MAX_UPLOAD_BYTES (parity
    # with the HTTP routes). The oversize source is left in place for the caller's
    # finally to clean up; nothing is adopted into the library.
    settings.MAX_UPLOAD_BYTES = 10
    svc = _service(settings, store)
    src = store.media_dir / ".incoming-oversize.tmp"
    src.write_bytes(b"x" * 50)
    await svc._ingest(src, MediaType.photo, "image/jpeg", None)
    assert await store.latest() is None  # nothing stored
    assert src.exists()                  # oversize source left for the caller


async def test_telegram_fetch_rejects_oversize_before_download(settings, store):
    settings.MAX_UPLOAD_BYTES = 10
    svc = _service(settings, store)

    class _Media:
        file_size = 50

        async def get_file(self):
            raise AssertionError("must not download an oversize file")

    msg = _Msg()
    upd = SimpleNamespace(message=msg, effective_chat=SimpleNamespace(id=4242))
    await svc._fetch_and_ingest(upd, _Media(), MediaType.photo, "image/jpeg")
    assert "too large" in msg.replies[-1].lower()
    assert await store.latest() is None


async def test_telegram_fetch_ingests_within_limit(settings, store):
    from pathlib import Path
    svc = _service(settings, store)  # default upload limit

    class _File:
        # PTB 21.x writes the download to disk (download_to_drive, no chunked API);
        # the app then adopts that on-disk file into the store with a single rename.
        async def download_to_drive(self, custom_path=None, **kw):
            Path(custom_path).write_bytes(b"abc")
            return Path(custom_path)

    class _Media:
        file_size = 3

        async def get_file(self):
            return _File()

    msg = SimpleNamespace(caption=None, message_id=999)
    upd = SimpleNamespace(message=msg, effective_chat=SimpleNamespace(id=4242))
    await svc._fetch_and_ingest(upd, _Media(), MediaType.photo, "image/jpeg")
    latest = await store.latest()
    assert latest is not None and latest.size_bytes == 3
    # Single-write proof: the download tmp was adopted (renamed) into exactly one
    # blob — no leftover .incoming-*.tmp, and no second .tmp from a re-stream.
    assert sorted(p.name for p in store.media_dir.iterdir()) == [latest.filename]


async def test_telegram_redelivered_update_ingested_once(settings, store):
    # Telegram redelivers queued updates (~24h) across restarts
    # (drop_pending_updates=False), so the same (chat_id, message_id) can arrive
    # twice. The single-threaded poll loop lets a pre-check in _ingest dedupe it:
    # the second delivery must NOT create a second row or a second blob.
    from pathlib import Path
    svc = _service(settings, store)

    class _File:
        async def download_to_drive(self, custom_path=None, **kw):
            Path(custom_path).write_bytes(b"abc")
            return Path(custom_path)

    class _Media:
        file_size = 3

        async def get_file(self):
            return _File()

    # Same message identity on both deliveries.
    msg = SimpleNamespace(caption=None, message_id=12345)
    upd = SimpleNamespace(message=msg, effective_chat=SimpleNamespace(id=4242))

    await svc._fetch_and_ingest(upd, _Media(), MediaType.photo, "image/jpeg")
    first = await store.latest()
    assert first is not None
    assert first.tg_chat_id == 4242 and first.tg_message_id == 12345

    # Redelivery of the identical update.
    await svc._fetch_and_ingest(upd, _Media(), MediaType.photo, "image/jpeg")

    # Exactly one row...
    second = await store.get_by_tg_message(4242, 12345)
    assert second is not None and second.id == first.id
    rows = await store.recent(limit=10)
    assert [r.id for r in rows] == [first.id]
    # ...and exactly one blob: no duplicate persisted file, no leftover tmp.
    assert sorted(p.name for p in store.media_dir.iterdir()) == [first.filename]


# ---------------- persistent Call keyboard reliability ----------------

async def test_assert_call_keyboard_pins_silently_on_startup(settings, store):
    # After a deploy the persistent Call keyboard is re-pinned silently, so it's
    # present even if no media flows and the parent never re-runs /start.
    svc = _service(settings, store)  # parent chat cache = 4242
    sent = []

    class _Bot:
        async def send_message(self, chat_id, text, **kw):
            sent.append((chat_id, kw.get("reply_markup"), kw.get("disable_notification")))

    svc.app = SimpleNamespace(bot=_Bot())
    await svc._assert_call_keyboard()
    assert sent and sent[0][0] == 4242
    kb = sent[0][1]
    assert kb is not None and kb.keyboard[0][0].text == svc._call_label
    assert sent[0][2] is True  # silent — no notification ping


async def test_status_and_whoami_repin_call_keyboard(settings, store):
    # Any routine parent interaction re-pins the persistent Call keyboard, so it
    # self-heals if Telegram ever dropped it (the "button went missing" report).
    svc = _service(settings, store)
    for handler in (svc.on_status, svc.on_whoami):
        msg = _MsgKb()
        upd = SimpleNamespace(message=msg, effective_chat=SimpleNamespace(id=4242))
        await handler(upd, SimpleNamespace(args=[]))
        kb = msg.markups[-1]
        assert kb is not None and kb.keyboard[0][0].text == svc._call_label
