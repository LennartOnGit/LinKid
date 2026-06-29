import asyncio
import logging
import time
import uuid
from pathlib import Path
from typing import Optional

from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReactionTypeEmoji,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    MessageReactionHandler,
    filters,
)

from . import call_tokens
from .config import Settings
from .models import MediaType, Role, safe_mime
from .signaling import Hub
from .storage import MediaRow, MediaStore, UploadTooLarge

log = logging.getLogger(__name__)

PARENT_CHAT_KEY = "parent_chat_id"

# Telegram allows reactions only from a fixed emoji set; remap the few we use
# that fall outside it so the reaction lands on the media.
REACTION_REMAP = {
    "⭐": "🤩",
    "😂": "🤣",
}


class TelegramService:
    def __init__(self, settings: Settings, storage: MediaStore, hub: Hub) -> None:
        self.settings = settings
        self.storage = storage
        self.hub = hub
        # Chat id 0 is valid, so test `is not None` rather than truthiness.
        self._parent_chat_id_cache: Optional[int] = (
            settings.TELEGRAM_PARENT_CHAT_ID
            if settings.TELEGRAM_PARENT_CHAT_ID is not None
            else None
        )
        self._allowed_chat_ids: set[int] = set(settings.TELEGRAM_ALLOWED_CHAT_IDS)
        if settings.TELEGRAM_PARENT_CHAT_ID is not None:
            self._allowed_chat_ids.add(settings.TELEGRAM_PARENT_CHAT_ID)
        self._has_explicit_allowlist: bool = bool(self._allowed_chat_ids)
        # (chat_id, media_id, emoji) -> (message_id, last_ts_unix, count); pruned in _send_reaction_message.
        self._reaction_state: dict[tuple, tuple[int, float, int]] = {}
        self._coalesce_window: float = settings.REACTION_COALESCE_WINDOW_SECONDS
        # Strong refs to fire-and-forget startup tasks: the event loop only holds a
        # weak ref, so an un-referenced task can be GC'd mid-flight (asyncio docs).
        self._bg_tasks: set[asyncio.Task] = set()
        self.app: Application = (
            Application.builder().token(settings.TELEGRAM_BOT_TOKEN).build()
        )
        self._register_handlers()

    def _register_handlers(self) -> None:
        a = self.app
        # Group -2: fail-closed gate. Must raise ApplicationHandlerStop; a bare return won't halt propagation to later groups.
        a.add_handler(MessageHandler(filters.ALL, self._gate), group=-2)
        # Group -1: captures parent chat id from allowed messages.
        a.add_handler(MessageHandler(filters.ALL, self._capture_chat), group=-1)
        a.add_handler(CommandHandler("start", self.on_start))
        a.add_handler(CommandHandler("status", self.on_status))
        a.add_handler(CommandHandler("call", self.on_call))
        # Persistent reply-keyboard "Call" button: tapping it sends this exact text.
        self._call_label = f"📞 Call {self.settings.KID_NAME}"
        a.add_handler(MessageHandler(filters.Text([self._call_label]), self.on_call))
        a.add_handler(CommandHandler("whoami", self.on_whoami))
        a.add_handler(CommandHandler("pair", self.on_pair))
        a.add_handler(MessageHandler(filters.PHOTO, self.on_photo))
        a.add_handler(MessageHandler(filters.VIDEO, self.on_video))
        a.add_handler(MessageHandler(filters.VIDEO_NOTE, self.on_video_note))
        a.add_handler(MessageHandler(filters.AUDIO, self.on_audio))
        a.add_handler(MessageHandler(filters.VOICE, self.on_voice))
        a.add_handler(MessageHandler(filters.Document.ALL, self.on_document))
        # Reaction updates bypass MessageHandler groups, so on_message_reaction self-gates with _is_allowed.
        a.add_handler(MessageReactionHandler(self.on_message_reaction))

    # ---------- lifecycle ----------

    async def start(self) -> None:
        if self._parent_chat_id_cache is None:
            stored = await self.storage.get_kv(PARENT_CHAT_KEY)
            if stored:
                try:
                    stored_id = int(stored)
                except ValueError:
                    log.warning("ignoring malformed stored parent_chat_id=%r", stored)
                else:
                    if self._has_explicit_allowlist and stored_id not in self._allowed_chat_ids:
                        log.warning(
                            "ignoring stored parent_chat_id=%s: not in "
                            "TELEGRAM_ALLOWED_CHAT_IDS", stored_id,
                        )
                    else:
                        self._parent_chat_id_cache = stored_id
                        self._allowed_chat_ids.add(stored_id)
                        log.info("loaded parent_chat_id=%s from storage", stored_id)
        await self.app.initialize()
        await self.app.start()
        if self.app.updater is not None:
            # drop_pending_updates=False redelivers queued updates (~24h) so media sent during a restart isn't lost.
            await self.app.updater.start_polling(
                drop_pending_updates=False,
                allowed_updates=Update.ALL_TYPES,
            )
        log.info("telegram bot started")
        # Re-pin the persistent Call keyboard, fire-and-forget so a Telegram hiccup can't stall startup.
        t = asyncio.create_task(self._assert_call_keyboard())
        self._bg_tasks.add(t)
        t.add_done_callback(self._bg_tasks.discard)
        # Register the command list so /commands autocomplete in the Telegram UI;
        # fire-and-forget for the same reason. Makes scripts/telegram-setup.sh's
        # setMyCommands optional — the bot keeps its menu correct on every boot.
        t = asyncio.create_task(self._set_my_commands())
        self._bg_tasks.add(t)
        t.add_done_callback(self._bg_tasks.discard)

    async def stop(self) -> None:
        if self.app.updater is not None and self.app.updater.running:
            await self.app.updater.stop()
        if self.app.running:
            await self.app.stop()
        await self.app.shutdown()
        log.info("telegram bot stopped")

    # ---------- helpers ----------

    def _parent_base_url(self) -> str:
        return self.settings.PUBLIC_BASE_URL.rstrip("/")

    def _is_allowed(self, chat_id: int) -> bool:
        """Allowlist gate; TELEGRAM_FIRST_RUN_PAIRING opens a one-time window when no parent is captured yet."""
        if chat_id in self._allowed_chat_ids:
            return True
        if self._has_explicit_allowlist:
            return False
        return (
            self.settings.TELEGRAM_FIRST_RUN_PAIRING
            and self._parent_chat_id_cache is None
        )

    async def _gate(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        chat = update.effective_chat
        if chat is None or not self._is_allowed(chat.id):
            if chat is not None:
                log.warning(
                    "blocked update from non-allowlisted chat_id=%s "
                    "(add it to TELEGRAM_ALLOWED_CHAT_IDS to permit)", chat.id,
                )
            raise ApplicationHandlerStop

    async def _capture_chat(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        chat = update.effective_chat
        if chat is None:
            return
        if not self._is_allowed(chat.id):
            # A stranger must not be able to redirect notifications / kiosk media to their own chat.
            log.warning(
                "ignoring message from non-allowlisted chat_id=%s "
                "(add it to TELEGRAM_ALLOWED_CHAT_IDS to permit)", chat.id,
            )
            return
        if chat.id != self._parent_chat_id_cache:
            if not self._has_explicit_allowlist:
                log.warning(
                    "first-run pairing: adopting chat_id=%s and locking the bot "
                    "to it. Set TELEGRAM_PARENT_CHAT_ID and unset "
                    "TELEGRAM_FIRST_RUN_PAIRING to make this permanent.", chat.id,
                )
            self._parent_chat_id_cache = chat.id
            # Latch the adopted chat into the allowlist, closing the pairing window to later strangers.
            self._allowed_chat_ids.add(chat.id)
            try:
                await self.storage.set_kv(PARENT_CHAT_KEY, str(chat.id))
                log.info("captured parent_chat_id=%s", chat.id)
            except Exception:
                log.exception("failed to persist parent_chat_id=%s", chat.id)

    async def _ingest(
        self,
        src_path: Path,
        media_type: MediaType,
        mime: str,
        caption: Optional[str],
        tg_chat_id: Optional[int] = None,
        tg_message_id: Optional[int] = None,
    ) -> None:
        """Adopt a parent-sent file (already at `src_path`) into the store with a
        single rename, then broadcast. adopt_file enforces MAX_UPLOAD_BYTES on the
        real on-disk size (UploadTooLarge); oversize and empty bodies are dropped.
        On any drop `src_path` is left for the caller's finally to clean up."""
        # Idempotent ingest: Telegram redelivers queued updates (~24h) across
        # restarts (drop_pending_updates=False), so the same (chat, message) can
        # arrive twice. The poll loop is single-threaded, so a pre-check before
        # adopt_file is sufficient to avoid a duplicate row + blob. src_path is
        # left for the caller's finally to clean up.
        if tg_chat_id is not None and tg_message_id is not None:
            existing = await self.storage.get_by_tg_message(tg_chat_id, tg_message_id)
            if existing is not None:
                log.info(
                    "telegram ingest skipped (already ingested): chat=%s msg=%s media=%s",
                    tg_chat_id, tg_message_id, existing.id,
                )
                return
        mime = safe_mime(media_type, mime)
        try:
            media_id, filename, size = await self.storage.adopt_file(
                src_path, mime, self.settings.MAX_UPLOAD_BYTES,
            )
        except UploadTooLarge:
            log.warning(
                "telegram ingest dropped (out of contract): exceeds MAX_UPLOAD_BYTES=%d",
                self.settings.MAX_UPLOAD_BYTES,
            )
            return
        if size == 0:
            log.warning("telegram ingest dropped: empty body")
            return
        row = await self.storage.record(
            media_id, media_type, mime, filename, caption, sender="parent",
            size_bytes=size,
        )
        if tg_chat_id is not None and tg_message_id is not None:
            await self.storage.set_tg_message(media_id, tg_chat_id, tg_message_id)
            row.tg_chat_id = tg_chat_id
            row.tg_message_id = tg_message_id
        await self.hub.emit_media_new(row, self._parent_base_url())

    # ---------- commands ----------

    def _call_keyboard(self) -> ReplyKeyboardMarkup:
        """The always-on bottom keyboard whose single button rings the kiosk."""
        return ReplyKeyboardMarkup(
            [[self._call_label]], resize_keyboard=True, is_persistent=True,
        )

    async def _assert_call_keyboard(self) -> None:
        """Re-pin the persistent Call keyboard on startup. A reply keyboard can only
        be (re)set by sending a message, so we send a silent one each boot to ensure
        it's present even if no other parent interaction occurs."""
        chat_id = self._parent_chat_id_cache
        if chat_id is None:
            return
        try:
            await self.app.bot.send_message(
                chat_id=chat_id,
                text=f"📞 Tap “{self._call_label}” to start a call.",
                reply_markup=self._call_keyboard(),
                disable_notification=True,
            )
        except Exception:
            log.exception("failed to assert call keyboard")

    async def _set_my_commands(self) -> None:
        """Publish the slash-command menu shown in Telegram's UI. Mirrors the
        handlers registered in _register_handlers; fire-and-forget so a Telegram
        hiccup can't stall startup."""
        commands = [
            BotCommand("start", "Show help and the Call button"),
            BotCommand("status", "Show presence and the last media"),
            BotCommand("call", f"Ring {self.settings.KID_NAME}'s kiosk"),
            BotCommand("whoami", "Show this chat's id"),
            BotCommand("pair", "Create a device pairing link"),
        ]
        try:
            await self.app.bot.set_my_commands(commands)
        except Exception:
            log.exception("failed to set bot commands")

    async def on_start(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if update.message is None:
            return
        kb = self._call_keyboard()
        await update.message.reply_text(
            f"LinKid bot ready. Send a photo/video/audio to push it to {self.settings.KID_NAME}'s kiosk.\n"
            f"Tap “{self._call_label}” to ring the kiosk — you'll get a one-tap link to join the call.\n"
            f"/status — show presence.\n"
            f"/whoami — show this chat's id.\n"
            f"\n(Reaction notifications go to the configured / allowlisted chat.)",
            reply_markup=kb,
        )

    async def on_status(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if update.message is None:
            return
        latest = await self.storage.latest()
        last = (
            f"last media: {latest.id} ({latest.media_type.value}) at ts={latest.ts}"
            if latest
            else "no media yet"
        )
        parent_chat = self._parent_chat_id_cache or "<none>"
        await update.message.reply_text(
            f"kiosk online: {self.hub.kiosk_online}\n"
            f"parent online: {self.hub.parent_online}\n"
            f"reaction chat: {parent_chat}\n"
            f"{last}",
            reply_markup=self._call_keyboard(),  # re-pin the Call keyboard on any interaction
        )

    async def on_whoami(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if update.message is None or update.effective_chat is None:
            return
        await update.message.reply_text(
            f"chat id: {update.effective_chat.id}",
            reply_markup=self._call_keyboard(),  # re-pin the Call keyboard on any interaction
        )

    async def on_pair(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if update.message is None or update.effective_chat is None:
            return
        if not self._is_allowed(update.effective_chat.id):
            await update.message.reply_text("Not authorized to pair devices.")
            return
        args = ctx.args or []
        role = args[0].lower() if args else ""
        if role not in ("kiosk", "parent"):
            await update.message.reply_text(
                "Usage:  /pair kiosk [label]   or   /pair parent [label]\n"
                "Returns a single-use link — open it ON the device you're "
                "pairing, then Add to Home Screen."
            )
            return
        label = " ".join(args[1:]).strip() or None
        code = await self.storage.create_pairing_code(role, label)
        url = f"{self._parent_base_url()}/pair?code={code}"
        suffix = f" ({label})" if label else ""
        await update.message.reply_text(
            f"Pairing link for a new {role} device{suffix}:\n{url}\n\n"
            "Open it ON that device within 15 minutes, then Add to Home Screen. "
            "Single-use.",
            disable_web_page_preview=True,
        )

    def _join_link(self) -> str:
        """A fresh one-tap parent call-join link (stateless, short-lived token).
        The token rides the URL fragment (#ct=), never the query, so it stays out of
        link previews, history, Referer, and the access log; app.jsx reads it client-side."""
        token = call_tokens.mint(Role.parent.value, self.settings.CALL_TOKEN_TTL_SECONDS)
        return f"{self._parent_base_url()}/call?role=parent#ct={token}"

    async def on_call(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """Parent dispatches a call: ring the kiosk and reply with a Join button."""
        if update.message is None or update.effective_chat is None:
            return
        if not self._is_allowed(update.effective_chat.id):
            return
        # Open the session and ring the kiosk (video by default); start_ring is idempotent.
        await self.hub.start_ring(Role.parent, "video")
        kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton("Join call ▶", url=self._join_link())]]
        )
        await update.message.reply_text(
            f"Ringing {self.settings.KID_NAME}'s kiosk. Tap to join (opens in your browser):",
            reply_markup=kb,
        )

    async def notify_incoming_call(self, mode: str) -> None:
        """Hub call-notifier: the kiosk started a call and the parent isn't
        connected — send them a Telegram message with a one-tap Join button."""
        chat_id = self._parent_chat_id_cache
        if chat_id is None:
            log.warning("kiosk is calling but no parent chat is known yet")
            return
        kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton(f"🟢 {self.settings.KID_NAME} is calling — Join", url=self._join_link())]]
        )
        try:
            await self.app.bot.send_message(
                chat_id=chat_id,
                text=f"{self.settings.KID_NAME} is calling you.",
                reply_markup=kb,
            )
        except Exception:
            log.exception("failed to send incoming-call notification")

    # ---------- media handlers ----------

    def _msg_ids(self, update: Update) -> tuple[Optional[int], Optional[int]]:
        chat = update.effective_chat
        msg = update.message
        if chat is None or msg is None:
            return (None, None)
        return (chat.id, msg.message_id)

    async def _fetch_and_ingest(
        self, update: Update, media_obj, media_type: MediaType, mime: str,
    ) -> None:
        """Pre-check file_size against MAX_UPLOAD_BYTES, download to a temp path in
        the media dir, then adopt it into the store with a single rename.

        PTB buffers the whole body in RAM and writes it in one shot, so the tmp is
        whole-or-absent. MAX_UPLOAD_BYTES must stay under the container mem_limit,
        since a local Bot API server lifts Telegram's 20 MB getFile cap."""
        limit = self.settings.MAX_UPLOAD_BYTES
        size = getattr(media_obj, "file_size", None)
        if size is not None and size > limit:
            log.warning(
                "telegram ingest rejected pre-download: file_size=%d > %d",
                size, limit,
            )
            if update.message is not None:
                await update.message.reply_text(
                    f"That file is too large (limit {limit // (1024 * 1024)} MB)."
                )
            return
        tg_file = await media_obj.get_file()
        # Download into the media dir (same filesystem as the final blob) under a
        # unique temp name, then adopt that named tmp in place. Don't adopt
        # download_to_drive's return value: with a local Bot API server it's the
        # server's own source file, which must not be renamed away.
        tmp = self.storage.media_dir / f".incoming-{uuid.uuid4().hex}.tmp"
        c, m = self._msg_ids(update)
        caption = update.message.caption if update.message is not None else None
        try:
            await tg_file.download_to_drive(custom_path=tmp)
            await self._ingest(tmp, media_type, mime, caption, c, m)
        finally:
            # On success the tmp was renamed away (ENOENT); on a drop/throw it remains. Clean up either way.
            try:
                tmp.unlink()
            except OSError:
                pass

    async def on_photo(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if update.message is None or not update.message.photo:
            return
        await self._fetch_and_ingest(
            update, update.message.photo[-1], MediaType.photo, "image/jpeg",
        )

    async def on_video(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if update.message is None or update.message.video is None:
            return
        v = update.message.video
        await self._fetch_and_ingest(update, v, MediaType.video, v.mime_type or "video/mp4")

    async def on_video_note(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if update.message is None or update.message.video_note is None:
            return
        await self._fetch_and_ingest(
            update, update.message.video_note, MediaType.video, "video/mp4",
        )

    async def on_audio(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if update.message is None or update.message.audio is None:
            return
        a = update.message.audio
        await self._fetch_and_ingest(update, a, MediaType.audio, a.mime_type or "audio/mpeg")

    async def on_voice(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if update.message is None or update.message.voice is None:
            return
        v = update.message.voice
        await self._fetch_and_ingest(update, v, MediaType.audio, v.mime_type or "audio/ogg")

    async def on_document(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if update.message is None or update.message.document is None:
            return
        doc = update.message.document
        mime = (doc.mime_type or "").lower()
        if mime.startswith("image/"):
            mt = MediaType.photo
        elif mime.startswith("video/"):
            mt = MediaType.video
        elif mime.startswith("audio/"):
            mt = MediaType.audio
        else:
            await update.message.reply_text(f"Unsupported document mime: {mime or 'unknown'}")
            return
        await self._fetch_and_ingest(update, doc, mt, mime)

    # ---------- outbound ----------

    async def send_kiosk_media(self, row: MediaRow) -> None:
        """Forward a persisted kiosk media row to the parent Telegram chat and
        record the message id for later reactions. Reads the blob from disk so
        the upload handler never has to hold it in memory."""
        chat_id = self._parent_chat_id_cache
        if chat_id is None:
            log.info("send_kiosk_media skipped: no parent chat captured")
            return
        path = self.storage.path_for(row.filename)
        if not path.exists():
            log.warning("send_kiosk_media: blob missing for media=%s", row.id)
            return
        sent = None
        # Piggyback a Call-keyboard re-pin on the outgoing media so it self-heals if lost.
        kb = self._call_keyboard()
        # Pass the on-disk Path; PTB streams it for the multipart upload instead of buffering the blob.
        try:
            if row.media_type == MediaType.photo:
                sent = await self.app.bot.send_photo(chat_id=chat_id, photo=path, reply_markup=kb)
            elif row.media_type == MediaType.video:
                sent = await self.app.bot.send_video(chat_id=chat_id, video=path, reply_markup=kb)
            elif row.media_type == MediaType.audio:
                try:
                    sent = await self.app.bot.send_voice(chat_id=chat_id, voice=path, reply_markup=kb)
                except Exception:
                    log.warning("send_voice failed; falling back to send_audio (mime=%s)", row.mime)
                    sent = await self.app.bot.send_audio(chat_id=chat_id, audio=path, reply_markup=kb)
        except Exception:
            log.exception("send_kiosk_media failed type=%s mime=%s",
                          row.media_type.value, row.mime)
            return
        if sent is not None and row.id:
            try:
                await self.storage.set_tg_message(row.id, chat_id, sent.message_id)
            except Exception:
                log.exception("failed to persist tg_message_id for media=%s", row.id)

    async def notify_reaction(self, media_id: str, emoji: str, role: str) -> None:
        """Mirror a kiosk reaction to Telegram (bot reacting represents the kid); parent reactions are skipped."""
        if role != Role.kiosk.value:
            return
        chat_id = self._parent_chat_id_cache
        if chat_id is None:
            log.info(
                "notify_reaction skipped: no parent chat captured "
                "(send any message to the bot first). media=%s emoji=%s",
                media_id, emoji,
            )
            return

        if media_id:
            row = await self.storage.get(media_id)
            if row is not None and row.tg_chat_id and row.tg_message_id:
                # set_message_reaction replaces the bot's whole reaction set, so
                # resend the entire kiosk set (already includes the just-added emoji).
                reactions = await self.storage.list_reactions(media_id)
                # Remap and dedupe (preserving order): two stored emojis can map to one Telegram emoji, which the API rejects.
                remapped: dict[str, None] = {}
                for r in reactions:
                    if r.get("role") == Role.kiosk.value and r.get("emoji"):
                        remapped[REACTION_REMAP.get(r["emoji"], r["emoji"])] = None
                if remapped:
                    try:
                        await self.app.bot.set_message_reaction(
                            chat_id=row.tg_chat_id,
                            message_id=row.tg_message_id,
                            reaction=[ReactionTypeEmoji(emoji=e) for e in remapped],
                        )
                        return
                    except Exception:
                        tg_emoji = REACTION_REMAP.get(emoji, emoji)
                        log.info(
                            "set_message_reaction rejected (emoji=%s mapped=%s set=%s); "
                            "falling back to a chat message",
                            emoji, tg_emoji, list(remapped),
                        )
                        # fall through to the chat-message path
        await self._send_reaction_message(chat_id, emoji, media_id)

    async def on_message_reaction(
        self, update: Update, ctx: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        mr = update.message_reaction
        if mr is None:
            return
        if not self._is_allowed(mr.chat.id):
            log.warning("ignoring reaction from non-allowlisted chat_id=%s", mr.chat.id)
            return

        def _emojis(items) -> set[str]:
            return {
                r.emoji for r in (items or [])
                if isinstance(r, ReactionTypeEmoji) and r.emoji
            }

        new_emojis = _emojis(mr.new_reaction)
        old_emojis = _emojis(mr.old_reaction)
        added = new_emojis - old_emojis
        removed = old_emojis - new_emojis
        if not added and not removed:
            return
        row = await self.storage.get_by_tg_message(mr.chat.id, mr.message_id)
        if row is None:
            return  # not a message we know about
        changed = False
        for e in added:
            if await self.storage.add_reaction_with_role(row.id, e, Role.parent.value):
                changed = True
        for e in removed:
            if await self.storage.remove_reaction(row.id, e, Role.parent.value):
                changed = True
        if changed:
            reactions = await self.storage.list_reactions(row.id)
            await self.hub.emit_reactions_updated(row.id, reactions)

    def _prune_reaction_state(self, now: float) -> None:
        cutoff = now - self._coalesce_window
        stale = [k for k, v in self._reaction_state.items() if v[1] < cutoff]
        for k in stale:
            del self._reaction_state[k]

    async def _send_reaction_message(
        self, chat_id: int, emoji: str, media_id: str,
    ) -> None:
        now = time.time()
        self._prune_reaction_state(now)
        # Key by (chat, media, emoji) so reactions on different media don't coalesce into the same message.
        key = (chat_id, media_id, emoji)
        prev = self._reaction_state.get(key)
        if prev is not None and now - prev[1] < self._coalesce_window:
            msg_id, _, count = prev
            count += 1
            try:
                await self.app.bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=msg_id,
                    text=f"{emoji} {count}x",
                )
                self._reaction_state[key] = (msg_id, now, count)
                return
            except Exception:
                log.exception(
                    "edit_message_text failed; falling back to new send "
                    "(emoji=%s msg_id=%s)", emoji, msg_id,
                )
        try:
            msg = await self.app.bot.send_message(chat_id=chat_id, text=emoji)
            self._reaction_state[key] = (msg.message_id, now, 1)
        except Exception:
            log.exception("notify_reaction send failed media=%s emoji=%s", media_id, emoji)
