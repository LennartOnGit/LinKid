import asyncio
import logging
import secrets
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional

from fastapi import WebSocket
from starlette.websockets import WebSocketState

from . import call_tokens
from .models import Envelope, Role
from .storage import MAX_REACTION_EMOJI_LEN, MediaRow, MediaStore, media_summary
from .version import ASSET_VERSION

log = logging.getLogger(__name__)

ReactionNotifier = Callable[[str, str, str], Awaitable[None]]
PushSender = Callable[[str, dict], Awaitable[int]]
CallNotifier = Callable[[str], Awaitable[None]]  # (mode) -> ring the parent via Telegram


# Call-session timeouts (seconds).
_ROOM_EMPTY_COLLAPSE_S = 45.0   # all sockets gone → collapse the session
_ROOM_LONE_S = 90.0             # someone waiting (ring unanswered / peer not re-joined) → close
_CALL_TOKEN_TTL_S = 900         # sliding parent-token refresh handed out in room.state
_PARENT_TOKEN_MAX_SLIDES = 12   # cap token refreshes per session
_WS_IDLE_REAP_S = 15.0          # no frame from a socket for this long → reap (clients ping ~5s)

# Calls default to video; an explicit "audio" is the only other accepted mode.
_DEFAULT_MODE = "video"

# WebRTC negotiation messages relayed verbatim between the two room peers.
_RELAY_TYPES = frozenset({"call.offer", "call.answer", "call.ice"})


def _peer_of(role: Role) -> Role:
    """The other party in the 1:1 parent ↔ kiosk relationship."""
    return Role.parent if role == Role.kiosk else Role.kiosk


def _coerce_mode(mode: Optional[str]) -> str:
    return mode if mode in ("audio", "video") else _DEFAULT_MODE


def _empty_room_snapshot(role: Role) -> dict:
    """The 'no call' snapshot. Carries no `mode`: a roomless snapshot has none to adopt."""
    return {"youAre": role.value, "active": False, "incoming": False,
            "peerPresent": False, "peerConnected": False}


@dataclass
class RoomState:
    """The single active call session. `joined` = roles in the room (a socket may
    blip without leaving). `left` = roles that willfully hung up; a leaver is not
    reported as `incoming` until a fresh ring re-summons it. `rung` = roles already
    alerted this session, so we never double-ring. `initiator` started the call and
    is never rung. One `life_task` bounds the session: it closes the room when a ring
    goes unanswered, a blipped peer never returns, or both sockets vanish. `cid` is a
    per-call id echoed in room.state and stamped on relayed offer/answer/ice, so a
    stale tab's leftover signaling from a previous call is dropped (by _relay and by
    the peer's cidOk)."""
    mode: str = _DEFAULT_MODE
    initiator: Optional[Role] = None
    cid: str = field(default_factory=lambda: secrets.token_hex(8))
    joined: set = field(default_factory=set)
    left: set = field(default_factory=set)
    rung: set = field(default_factory=set)
    life_task: Optional[asyncio.Task] = field(default=None, repr=False)
    life_reason: Optional[str] = None
    parent_token_minted_at: Optional[float] = None  # monotonic; throttles token refresh
    parent_token_slides: int = 0  # bounds total refreshes


class Hub:
    """Presence registry + signaling relay for the parent ↔ kiosk WS protocol."""

    def __init__(
        self,
        storage: Optional[MediaStore] = None,
        room_empty_collapse_s: float = _ROOM_EMPTY_COLLAPSE_S,
        room_lone_s: float = _ROOM_LONE_S,
        call_token_ttl: int = _CALL_TOKEN_TTL_S,
        ws_idle_reap_s: float = _WS_IDLE_REAP_S,
    ) -> None:
        self.connections: dict[Role, WebSocket] = {}
        self._conn_device: dict[Role, Optional[str]] = {}
        self._last_seen: dict[Role, float] = {}  # role -> monotonic ts of last frame (reaper)
        self._lock = asyncio.Lock()
        self._storage = storage
        self._reaction_notifier: Optional[ReactionNotifier] = None
        self._push_sender: Optional[PushSender] = None
        self._call_notifier: Optional[CallNotifier] = None
        self._room: Optional[RoomState] = None
        self._room_empty_collapse_s = room_empty_collapse_s
        self._room_lone_s = room_lone_s
        self._call_token_ttl = call_token_ttl
        self._ws_idle_reap_s = ws_idle_reap_s

    def set_reaction_notifier(self, notifier: ReactionNotifier) -> None:
        self._reaction_notifier = notifier

    def set_push_sender(self, sender: PushSender) -> None:
        self._push_sender = sender

    def set_call_notifier(self, notifier: CallNotifier) -> None:
        self._call_notifier = notifier

    @property
    def kiosk_online(self) -> bool:
        return Role.kiosk in self.connections

    @property
    def parent_online(self) -> bool:
        return Role.parent in self.connections

    def presence_payload(self) -> dict:
        return {
            "kioskOnline": self.kiosk_online,
            "parentOnline": self.parent_online,
        }

    async def connect(self, ws: WebSocket, role: Role, device_id: Optional[str] = None) -> None:
        async with self._lock:
            existing = self.connections.get(role)
            self.connections[role] = ws
            self._conn_device[role] = device_id
            self._last_seen[role] = time.monotonic()
        if existing is not None and existing.client_state == WebSocketState.CONNECTED:
            try:
                await existing.close(code=4000, reason="replaced")
            except Exception:
                log.exception("error closing replaced %s socket", role.value)
        await self._send(ws, {
            "type": "welcome",
            "from": Role.server.value,
            "to": role.value,
            "callId": None,
            "payload": {
                **self.presence_payload(),
                "version": ASSET_VERSION,
            },
        })
        await self._broadcast_presence()
        log.info("connect role=%s online=%s", role.value, self.presence_payload())
        # A (re)connect can move the room out of collapse/lone; the client drives
        # (re)negotiation off the room.state snapshot broadcast below.
        if self._room is not None:
            self._reassess_room_timers()
        await self._broadcast_room_state()

    async def disconnect(self, ws: WebSocket, role: Role) -> None:
        removed = False
        async with self._lock:
            current = self.connections.get(role)
            if current is ws:
                self.connections.pop(role, None)
                self._conn_device.pop(role, None)
                self._last_seen.pop(role, None)
                removed = True
        if removed and self._room is not None and role in self._room.joined:
            # Socket dropped but the role hasn't *left* — a blip. Keep its membership
            # so a quick reconnect resumes; the peer sees peerConnected=false and a
            # timer bounds the wait.
            self._reassess_room_timers()
        await self._broadcast_room_state()
        await self._broadcast_presence()
        log.info("disconnect role=%s online=%s", role.value, self.presence_payload())

    async def close_revoked_connections(self) -> int:
        if self._storage is None:
            return 0
        async with self._lock:
            items = [(r, ws, self._conn_device.get(r)) for r, ws in self.connections.items()]
        closed = 0
        for role, ws, device_id in items:
            if device_id is None:
                continue
            if not await self._storage.device_exists(device_id):
                log.info("closing revoked-device connection role=%s", role.value)
                try:
                    await ws.close(code=4401, reason="revoked")
                except Exception:
                    log.exception("error closing revoked %s socket", role.value)
                closed += 1
        return closed

    async def _broadcast_presence(self) -> None:
        payload = self.presence_payload()
        envelope = {
            "type": "presence",
            "from": Role.server.value,
            "to": Role.server.value,
            "callId": None,
            "payload": payload,
        }
        # Snapshot under lock so concurrent connect/disconnect can't race the iteration.
        async with self._lock:
            targets = list(self.connections.items())
        for role, ws in targets:
            envelope_for = {**envelope, "to": role.value}
            await self._send(ws, envelope_for)

    async def emit_reactions_updated(self, media_id: str, reactions: list[dict]) -> None:
        for role in (Role.kiosk, Role.parent):
            ws = self.connections.get(role)
            if ws is None:
                continue
            await self._send(ws, {
                "type": "media.reactions",
                "from": Role.server.value,
                "to": role.value,
                "callId": None,
                "payload": {"mediaId": media_id, "reactions": reactions},
            })

    async def apply_reaction(self, media_id: str, emoji: str, role: str) -> bool:
        """Persist a reaction and broadcast the updated set to both clients. Returns
        True iff newly added, so callers can suppress duplicate-tap side effects. A
        blank media_id (floating-only reaction) persists nothing and counts as new."""
        if self._storage is None or not media_id:
            return True
        added = await self._storage.add_reaction_with_role(media_id, emoji, role)
        if added:
            reactions = await self._storage.list_reactions(media_id)
            await self.emit_reactions_updated(media_id, reactions)
        return added

    async def emit_media_seen(self, media_id: str, role: str) -> None:
        try:
            r = Role(role)
        except ValueError:
            return
        ws = self.connections.get(r)
        if ws is None:
            return
        await self._send(ws, {
            "type": "media.seen",
            "from": Role.server.value,
            "to": r.value,
            "callId": None,
            "payload": {"mediaId": media_id, "role": role},
        })

    async def emit_media_new(self, row: MediaRow, base_url: str, push_kiosk: bool = True) -> None:
        seen = await self._storage.seen_roles(row.id) if self._storage else set()
        reactions = await self._storage.list_reactions(row.id) if self._storage else []
        payload = media_summary(row, base_url, seen, reactions)
        sent_to: list[str] = []
        for role in (Role.kiosk, Role.parent):
            target = self.connections.get(role)
            if target is None:
                continue
            envelope = {
                "type": "media.new",
                "from": Role.server.value,
                "to": role.value,
                "callId": None,
                "payload": payload,
            }
            await self._send(target, envelope)
            sent_to.append(role.value)
        if sent_to:
            log.info("media.new id=%s type=%s -> %s", row.id, row.media_type.value, ",".join(sent_to))
        else:
            log.info("media.new dropped: no clients online (id=%s)", row.id)
        if push_kiosk and self._push_sender is not None:
            type_title = {
                "photo": "🏞️",
                "video": "🖥️",
                "audio": "🗣️",
            }.get(row.media_type.value, "📨")
            try:
                await self._push_sender("kiosk", {
                    "kind": "media.new",
                    "title": type_title,
                    "tag": f"linkid-media-{row.id}",
                    "requireInteraction": True,
                    "intent": {
                        "openMedia": row.id,
                        "navigate": f"/call?role=kiosk&open={row.id}",
                    },
                })
            except Exception:
                log.exception("push to kiosk for media.new failed")

    async def handle_envelope(self, sender_role: Role, raw: dict) -> None:
        self._last_seen[sender_role] = time.monotonic()  # any frame proves liveness (reaper)
        try:
            envelope = Envelope.model_validate(raw)
        except Exception:
            log.warning("invalid envelope from %s: %s", sender_role.value, raw)
            return

        # Server stamps `from` to prevent spoofing.
        envelope.from_ = sender_role
        msg_type = envelope.type

        if msg_type == "hello":
            sender = self.connections.get(sender_role)
            if sender is not None:
                await self._send(sender, {
                    "type": "welcome",
                    "from": Role.server.value,
                    "to": sender_role.value,
                    "callId": envelope.callId,
                    "payload": {
                        **self.presence_payload(),
                        "version": ASSET_VERSION,
                    },
                })
            return

        if msg_type == "ping":
            # Application-level heartbeat: the client pings an idle socket and treats a
            # missing pong as a half-open connection, reconnecting promptly.
            sender = self.connections.get(sender_role)
            if sender is not None:
                await self._send(sender, {
                    "type": "pong",
                    "from": Role.server.value,
                    "to": sender_role.value,
                    "callId": None,
                    "payload": {},
                })
            return

        if msg_type == "reaction":
            payload = envelope.payload or {}
            emoji = payload.get("emoji")
            if not isinstance(emoji, str) or not emoji or len(emoji) > MAX_REACTION_EMOJI_LEN:
                log.warning("reaction missing/invalid emoji from %s", sender_role.value)
                return
            media_id = payload.get("mediaId") or ""
            # `added` is False on a duplicate tap, suppressing the Telegram re-notify.
            added = await self.apply_reaction(media_id, emoji, sender_role.value)
            other_role = _peer_of(sender_role)
            peer = self.connections.get(other_role)
            if peer is not None:
                await self._send(peer, {
                    "type": "reaction",
                    "from": sender_role.value,
                    "to": other_role.value,
                    "callId": None,
                    "payload": {"emoji": emoji, "mediaId": media_id, "ts": payload.get("ts")},
                })
            if added and self._reaction_notifier is not None:
                await self._reaction_notifier(media_id, emoji, sender_role.value)
            return

        if msg_type == "media.new":
            log.warning("client-originated media.new dropped from %s", sender_role.value)
            return

        if msg_type in ("room.join", "room.leave", "room.decline") or msg_type in _RELAY_TYPES:
            # Re-validate the device so a revoked one can't keep a call alive. Call-token
            # (device-less) parents carry no device_id and are bounded by token expiry.
            device_id = self._conn_device.get(sender_role)
            if (
                device_id is not None
                and self._storage is not None
                and not await self._storage.device_exists(device_id)
            ):
                sock = self.connections.get(sender_role)
                if sock is not None:
                    try:
                        await sock.close(code=4401, reason="revoked")
                    except Exception:
                        pass
                return
            if msg_type == "room.join":
                await self._room_join(sender_role, (envelope.payload or {}).get("mode"))
            elif msg_type == "room.decline":
                await self._room_decline(sender_role)
            elif msg_type == "room.leave":
                await self._room_leave(sender_role)
            else:  # call.offer / call.answer / call.ice
                await self._relay(envelope, sender_role)
            return

        log.warning("unknown envelope type=%s from=%s", msg_type, sender_role.value)

    # ---------------- call rooms ----------------
    #
    # The server keeps ONE room.state snapshot per recipient as the single source of
    # truth; the client diffs successive snapshots to drive its UI and WebRTC
    # negotiation. Terminal closure is a room.closed with a reason. offer/answer/ice
    # are relayed verbatim. The kiosk (impolite) always drives the offer; the parent
    # (polite) yields — see backend.jsx.

    def _connected(self, role: Role) -> bool:
        return role in self.connections

    def _room_msg(self, mtype: str, to_role: Role, payload: dict) -> dict:
        return {
            "type": mtype,
            "from": Role.server.value,
            "to": to_role.value,
            "callId": None,
            "payload": payload,
        }

    def _room_snapshot_for(self, role: Role) -> dict:
        """Per-recipient room snapshot. `active` = I'm a member; `incoming` = I'm
        being called and haven't joined or left; `peerPresent` = the peer is a member
        (survives a blip); `peerConnected` = the peer's socket is live (false during a
        blip). The client tells a willful leave (peerPresent→false) from a blip
        (peerConnected→false) by which flag changed."""
        room = self._room
        if room is None:
            return _empty_room_snapshot(role)
        peer = _peer_of(role)
        return {
            "youAre": role.value,
            "active": role in room.joined,
            "incoming": (role not in room.joined and role not in room.left
                         and (role in room.rung or peer in room.joined)),
            "peerPresent": peer in room.joined,
            "peerConnected": self._connected(peer),
            "mode": room.mode,
            "cid": room.cid,
        }

    async def _broadcast_room_state(self) -> None:
        for role in (Role.kiosk, Role.parent):
            sock = self.connections.get(role)
            if sock is None:
                continue
            snap = self._room_snapshot_for(role)
            if role == Role.parent and self._room is not None:
                token = self._maybe_mint_parent_token(self._room)
                if token is not None:
                    snap = {**snap, "token": token}
            await self._send(sock, self._room_msg("room.state", role, snap))

    def _maybe_mint_parent_token(self, room: RoomState) -> Optional[str]:
        """Sliding refresh of the parent's call-join token so an active call can
        reconnect past the original link's TTL. Throttled to once per ~TTL/3; only a
        *joined* parent slides, and the slide count is capped per session, so a
        device-less credential can't be renewed forever. (Known limit: a >TTL call
        with no membership/presence events won't refresh; a reconnect still works
        because reconnecting itself broadcasts.)"""
        if Role.parent not in room.joined:
            return None
        if room.parent_token_slides >= _PARENT_TOKEN_MAX_SLIDES:
            return None
        now = time.monotonic()
        if (room.parent_token_minted_at is not None
                and now - room.parent_token_minted_at <= self._call_token_ttl / 3):
            return None
        try:
            token = call_tokens.mint(Role.parent.value, self._call_token_ttl)
        except Exception:
            return None
        room.parent_token_minted_at = now
        room.parent_token_slides += 1
        return token

    async def _alert(self, role: Role, mode: str) -> None:
        """Out-of-band 'a call wants you' nudge to a role not yet in the call: a push
        to wake the (possibly backgrounded) kiosk, or a Telegram Join link to a
        disconnected parent. A connected peer also learns via its room.state."""
        if role == Role.kiosk:
            if self._push_sender is not None:
                try:
                    await self._push_sender(Role.kiosk.value, {
                        "kind": "call",
                        "title": "🗣️🗣️",
                        "tag": "linkid-call",
                        "requireInteraction": True,
                        "intent": {"navigate": "/call?role=kiosk"},
                    })
                except Exception:
                    log.exception("ring push to kiosk failed")
        elif not self._connected(Role.parent):
            if self._call_notifier is not None:
                try:
                    await self._call_notifier(mode)
                except Exception:
                    log.exception("call notifier (ring parent) failed")

    async def _alert_peer_once(self, room: RoomState, of_role: Role) -> None:
        """Ring the *other* side once per session. The initiator is never rung, and a
        side already joined or already rung is skipped — the single choke point that
        prevents double-rings."""
        peer = _peer_of(of_role)
        if peer == room.initiator or peer in room.joined or peer in room.rung:
            return
        room.rung.add(peer)
        room.left.discard(peer)  # a fresh ring re-summons a prior leaver
        await self._alert(peer, room.mode)

    async def start_ring(self, initiator: Role, mode: str = "video") -> None:
        """Begin a call the initiator dispatched out-of-band (parent via Telegram):
        create the session if absent and ring the other side once. Idempotent — a
        repeat tap while the session is live re-rings nobody."""
        mode = _coerce_mode(mode)
        room = self._room
        if room is None:
            room = self._room = RoomState(mode=mode, initiator=initiator)
        await self._alert_peer_once(room, initiator)
        self._reassess_room_timers()
        await self._broadcast_room_state()
        log.info("start_ring initiator=%s mode=%s", initiator.value, room.mode)

    async def _room_join(self, role: Role, mode: Optional[str]) -> None:
        room = self._room
        if room is None:
            # First mover (kiosk tapping Call, or a parent joining with no prior
            # ring): this role is the initiator of the session.
            room = self._room = RoomState(
                mode=_coerce_mode(mode),
                initiator=role,
            )
        room.joined.add(role)
        room.rung.discard(role)
        room.left.discard(role)  # re-joining clears a prior willful-leave mark
        await self._alert_peer_once(room, role)
        # Re-base the wait window on join so an answerer gets a fresh window rather than
        # whatever time was left on the ring timer.
        self._cancel_life_task()
        self._reassess_room_timers()
        await self._broadcast_room_state()
        log.info("room.join role=%s joined=%s", role.value, [r.value for r in room.joined])

    async def _room_leave(self, role: Role) -> None:
        room = self._room
        if room is None:
            return
        room.joined.discard(role)
        room.rung.discard(role)
        # Mark a willful leaver so its own snapshot stops reporting incoming=true while
        # the room is kept for the peer. Cleared if it re-joins or is freshly re-rung.
        room.left.add(role)
        # Asymmetric: the parent owns the call. A parent hang-up (or an emptied room)
        # ends it for everyone; a kiosk hang-up keeps the room so the parent can wait
        # for the kid to wander back. Network blips never reach here — see disconnect().
        if role == Role.parent or not room.joined:
            self._room = None
            await self._close_and_notify(room, "ended")
            log.info("room ended by %s", role.value)
            return
        self._reassess_room_timers()
        await self._broadcast_room_state()

    async def _room_decline(self, role: Role) -> None:
        """An explicit refusal: end the room now so the caller resolves immediately
        instead of waiting out the no-answer timer."""
        room = self._room
        if room is None:
            return
        room.joined.discard(role)
        room.rung.discard(role)
        self._room = None
        await self._close_and_notify(room, "declined")
        log.info("room declined by %s", role.value)

    async def _relay(self, envelope: Envelope, sender_role: Role) -> None:
        """Forward a WebRTC negotiation message to the peer if connected; if the peer
        is momentarily gone, drop it — they renegotiate on rejoin. Forwards only when
        a room exists, the sender is a member, and the frame's cid matches the session
        (a missing cid is allowed), then stamps the authoritative room.cid on the
        outgoing frame so a stale tab can't leak a previous call's signaling."""
        room = self._room
        if room is None or sender_role not in room.joined:
            return
        cid = (envelope.payload or {}).get("cid")
        if cid is not None and cid != room.cid:
            return
        target_role = _peer_of(sender_role)
        target = self.connections.get(target_role)
        if target is None:
            return
        envelope.to = target_role
        envelope.payload = {**(envelope.payload or {}), "cid": room.cid}
        await self._send(target, envelope.model_dump(by_alias=True))

    # ----- room lifetime (one timer) -----

    def _cancel_life_task(self) -> None:
        room = self._room
        if room is None:
            return
        if room.life_task is not None and not room.life_task.done():
            room.life_task.cancel()
        room.life_task = None
        room.life_reason = None

    def _arm_life_task(self, reason: str, delay: float) -> None:
        room = self._room
        if room is None:
            return
        if room.life_task is not None and not room.life_task.done() and room.life_reason == reason:
            return  # already counting down for this reason — don't restart it
        if room.life_task is not None and not room.life_task.done():
            room.life_task.cancel()
        room.life_reason = reason
        room.life_task = asyncio.create_task(self._room_timeout(room, reason, delay))

    def _reassess_room_timers(self) -> None:
        """One timer bounds every not-fully-active state: everybody joined and
        connected → no timer; both joined but all sockets gone → collapse window;
        anything else (a ring unanswered, a blipped peer) → the no-answer/rejoin
        window."""
        room = self._room
        if room is None:
            return
        members = room.joined
        connected = [r for r in members if self._connected(r)]
        if members and len(members) >= 2 and len(connected) == len(members):
            self._cancel_life_task()
        elif members and not connected:
            self._arm_life_task("collapsed", self._room_empty_collapse_s)
        else:
            self._arm_life_task("no_answer", self._room_lone_s)

    async def _room_timeout(self, room: RoomState, reason: str, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        if self._room is not room:  # superseded
            return
        self._room = None
        await self._close_and_notify(room, reason)
        log.info("room closed reason=%s", reason)

    async def _close_and_notify(self, room: RoomState, reason: str) -> None:
        """Terminal close. Each connected role gets EXACTLY ONE message: a room.closed
        (with the reason) if it was a participant or was rung, else a plain empty
        room.state — a quiet reset for a connected bystander."""
        if room.life_task is not None and not room.life_task.done():
            room.life_task.cancel()
        for role in (Role.kiosk, Role.parent):
            sock = self.connections.get(role)
            if sock is None:
                continue
            if role in room.joined or role in room.rung:
                await self._send(sock, self._room_msg("room.closed", role, {"reason": reason}))
            else:
                await self._send(sock, self._room_msg("room.state", role, _empty_room_snapshot(role)))
        # Kiosk rung but never joined → its ring push may still be on screen (it could
        # be asleep and never saw the room.closed). Clear it so no sticky notification.
        if Role.kiosk in room.rung and Role.kiosk not in room.joined:
            await self._cancel_kiosk_ring()

    async def _cancel_kiosk_ring(self) -> None:
        """Push the kiosk a 'call.cancel' so its service worker closes the lingering
        'linkid-call' ring notification. Covers the asleep-kiosk case (a connected
        kiosk clears it client-side on room.closed)."""
        if self._push_sender is None:
            return
        try:
            await self._push_sender(Role.kiosk.value, {"kind": "call.cancel", "tag": "linkid-call"})
        except Exception:
            log.exception("call.cancel push to kiosk failed")

    async def sweep_idle(self) -> int:
        """Reap half-open sockets: one we haven't heard a frame from in
        _ws_idle_reap_s is presumed dead. The client's ~5s heartbeat keeps every live
        socket fresh, so this only fires when the owner is actually gone. Closing it
        runs the normal disconnect path, so presence self-corrects.

        The staleness sample and the close are NOT atomic (we can't hold the lock
        across the close), so re-check liveness just before closing: a socket that
        sent a frame in the gap is spared.
        """
        async with self._lock:
            now = time.monotonic()
            stale = [
                (r, ws) for r, ws in self.connections.items()
                if now - self._last_seen.get(r, now) > self._ws_idle_reap_s
            ]
        reaped = 0
        for role, ws in stale:
            async with self._lock:
                # Revived (or replaced) since we sampled? Leave it be.
                if self.connections.get(role) is not ws:
                    continue
                last = self._last_seen.get(role)
                if last is None or time.monotonic() - last <= self._ws_idle_reap_s:
                    continue
            log.info("reaping idle socket role=%s", role.value)
            reaped += 1
            try:
                await ws.close(code=4408, reason="idle")
            except Exception:
                log.exception("error closing idle %s socket", role.value)
        return reaped

    async def _send(self, ws: WebSocket, data: dict) -> None:
        if ws.client_state != WebSocketState.CONNECTED:
            return
        try:
            await ws.send_json(data)
        except Exception:
            log.exception("send failed type=%s", data.get("type"))
