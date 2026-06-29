"""Hub signaling tests: ring dispatch, revoked-device drop, call rooms (snapshot
protocol), idle reaper, reactions, heartbeat."""
import pytest
from starlette.websockets import WebSocketState

from app.models import Role
from app.signaling import Hub

from tests._helpers import make_blob


class _FakeWS:
    def __init__(self):
        self.client_state = WebSocketState.CONNECTED
        self.sent = []
        self.closed_code = None

    async def send_json(self, data):
        self.sent.append(data)

    async def close(self, code=1000, reason=""):
        self.closed_code = code
        self.client_state = WebSocketState.DISCONNECTED


class _RecordPush:
    def __init__(self):
        self.calls = []

    async def send(self, role, payload):
        self.calls.append((role, payload))
        return 1


def _hub(store):
    push = _RecordPush()
    hub = Hub(storage=store)
    hub.set_push_sender(push.send)
    return hub, push


def _cleanup(hub):
    room = hub._room
    if room is not None:
        if room.life_task is not None:
            room.life_task.cancel()
        hub._room = None


async def _join(hub, role):
    await hub.handle_envelope(role, {
        "type": "room.join", "from": role.value, "to": "server", "payload": {},
    })


def _last_state(ws):
    """The most recent room.state snapshot payload sent to this socket."""
    states = [m for m in ws.sent if m["type"] == "room.state"]
    return states[-1]["payload"] if states else None


# ---------------- ring dispatch ----------------

async def test_start_ring_pushes_kiosk_and_marks_incoming(store):
    # Parent dispatches via Telegram: the kiosk gets a push (out-of-band wake) and,
    # being connected, a room.state snapshot that marks the call incoming.
    hub, push = _hub(store)
    kiosk_ws = _FakeWS()
    await hub.connect(kiosk_ws, Role.kiosk)
    await hub.start_ring(Role.parent, "video")
    assert [c[0] for c in push.calls] == ["kiosk"]
    assert push.calls[0][1]["tag"] == "linkid-call"
    # Push navigation is token-free — the device reopens via its cookie.
    assert "token=" not in push.calls[0][1]["intent"]["navigate"]
    assert _last_state(kiosk_ws)["incoming"] is True
    _cleanup(hub)


async def test_kiosk_join_with_parent_absent_rings_parent(store):
    # The kid starts a call but the parent has no app open → ring them via the
    # Telegram call-notifier hook.
    hub, _ = _hub(store)
    rung = []

    async def notifier(mode):
        rung.append(mode)

    hub.set_call_notifier(notifier)
    kiosk_ws = _FakeWS()
    await hub.connect(kiosk_ws, Role.kiosk)
    await hub.handle_envelope(Role.kiosk, {
        "type": "room.join", "from": "kiosk", "to": "server", "payload": {"mode": "video"},
    })
    assert rung == ["video"]
    _cleanup(hub)


# ---------------- revoked device drops its live connection ----------------

async def test_close_revoked_connections(store):
    hub = Hub(storage=store)
    device_id, _ = await store.create_device("parent", None)
    ws = _FakeWS()
    await hub.connect(ws, Role.parent, device_id=device_id)
    assert await hub.close_revoked_connections() == 0     # still valid
    await store.revoke_device(device_id)
    assert await hub.close_revoked_connections() == 1     # revoked -> dropped
    assert ws.closed_code == 4401


async def test_connection_without_device_id_not_revoked(store):
    hub = Hub(storage=store)
    ws = _FakeWS()
    await hub.connect(ws, Role.parent, device_id=None)    # no tracked device id
    await store.create_device("kiosk", None)              # unrelated device
    assert await hub.close_revoked_connections() == 0
    assert ws.closed_code is None


# ---------------- call rooms (snapshot protocol) ----------------

async def test_room_join_snapshots_both_sides(store):
    hub, _ = _hub(store)
    kiosk_ws, parent_ws = _FakeWS(), _FakeWS()
    await hub.connect(kiosk_ws, Role.kiosk)
    await hub.connect(parent_ws, Role.parent)
    await _join(hub, Role.kiosk)
    # kiosk active, peer not present yet
    ks = _last_state(kiosk_ws)
    assert ks["youAre"] == "kiosk" and ks["active"] is True and ks["peerPresent"] is False
    await _join(hub, Role.parent)
    # both now see the peer present + connected → clients negotiate
    ks, ps = _last_state(kiosk_ws), _last_state(parent_ws)
    assert ks["peerPresent"] is True and ks["peerConnected"] is True
    assert ps["peerPresent"] is True and ps["peerConnected"] is True
    _cleanup(hub)


async def test_room_defaults_to_video_and_coerces_invalid_mode(store):
    # Calls default to video. A join with no mode and a ring with a bogus mode both
    # report mode "video"; a roomless snapshot carries no mode at all.
    hub, _ = _hub(store)
    kiosk_ws = _FakeWS()
    await hub.connect(kiosk_ws, Role.kiosk)
    await _join(hub, Role.kiosk)                          # room.join, empty payload
    assert _last_state(kiosk_ws)["mode"] == "video"
    await hub.handle_envelope(Role.kiosk, {              # kiosk leaves → roomless snapshot
        "type": "room.leave", "from": "kiosk", "to": "server", "payload": {},
    })
    assert "mode" not in _last_state(kiosk_ws)            # no call → no authoritative mode
    await hub.start_ring(Role.parent, "telepathy")        # bogus mode coerced
    assert _last_state(kiosk_ws)["mode"] == "video"
    _cleanup(hub)


async def test_parent_initiated_rings_kiosk_exactly_once(store):
    # Parent taps Call (start_ring → ring #1), then opens the link and joins. The
    # join must NOT re-ring the kiosk: exactly one push.
    hub, push = _hub(store)
    kiosk_ws, parent_ws = _FakeWS(), _FakeWS()
    await hub.connect(kiosk_ws, Role.kiosk)
    await hub.connect(parent_ws, Role.parent)
    await hub.start_ring(Role.parent, "video")        # ring #1
    await _join(hub, Role.parent)                      # parent opens link + joins
    assert [c[0] for c in push.calls] == ["kiosk"]     # still exactly one ring
    _cleanup(hub)


async def test_parent_initiated_kiosk_answer_does_not_ring_parent(store):
    # Parent initiated; the kiosk answering must NOT fire the parent call-notifier
    # (which would be a spurious "kid is calling you" sent back to the initiator).
    hub, _ = _hub(store)
    rung = []

    async def notifier(mode):
        rung.append(mode)

    hub.set_call_notifier(notifier)
    kiosk_ws = _FakeWS()
    await hub.connect(kiosk_ws, Role.kiosk)
    await hub.start_ring(Role.parent, "video")        # parent is the initiator
    await _join(hub, Role.kiosk)                        # kiosk answers (parent still in Telegram)
    assert rung == []                                  # the initiator is never rung
    _cleanup(hub)


async def test_join_clears_rung_and_rebases_wait_timer(store):
    # Answering a Telegram-dispatched ring must (a) move the kiosk out of `rung` so
    # joined/rung stay disjoint, and (b) re-base the no-answer timer to a fresh window
    # from the join — not inherit whatever was left of the start_ring countdown.
    hub, _ = _hub(store)
    kiosk_ws = _FakeWS()
    await hub.connect(kiosk_ws, Role.kiosk)
    await hub.start_ring(Role.parent, "video")
    t_ring = hub._room.life_task
    assert Role.kiosk in hub._room.rung
    await _join(hub, Role.kiosk)                          # kiosk answers
    assert Role.kiosk in hub._room.joined
    assert Role.kiosk not in hub._room.rung               # cleared on join
    assert not (hub._room.joined & hub._room.rung)        # the two sets stay disjoint
    assert hub._room.life_task is not t_ring              # timer re-based (fresh task)
    assert hub._room.life_reason == "no_answer"
    _cleanup(hub)


async def test_incoming_flag_for_unjoined_peer(store):
    # While the kiosk waits in the room, a connected-but-unjoined parent's snapshot
    # marks the call incoming; joining clears it and marks them active.
    hub, _ = _hub(store)
    kiosk_ws = _FakeWS()
    await hub.connect(kiosk_ws, Role.kiosk)
    await _join(hub, Role.kiosk)                        # kid starts the call
    parent_ws = _FakeWS()
    await hub.connect(parent_ws, Role.parent)          # parent opens the page
    ps = _last_state(parent_ws)
    assert ps["incoming"] is True and ps["active"] is False
    await _join(hub, Role.parent)
    ps = _last_state(parent_ws)
    assert ps["incoming"] is False and ps["active"] is True
    _cleanup(hub)


async def test_relay_offer_to_peer(store):
    hub, _ = _hub(store)
    kiosk_ws, parent_ws = _FakeWS(), _FakeWS()
    await hub.connect(kiosk_ws, Role.kiosk)
    await hub.connect(parent_ws, Role.parent)
    # _relay only forwards for a member of the active session (mirrors the client,
    # which sends offer/answer/ice only while inRoom): both peers must join first.
    await _join(hub, Role.kiosk)
    await _join(hub, Role.parent)
    await hub.handle_envelope(Role.kiosk, {
        "type": "call.offer", "from": "kiosk", "to": "parent",
        "callId": "c1", "payload": {"sdp": "x"},
    })
    offers = [m for m in parent_ws.sent if m["type"] == "call.offer"]
    assert offers and offers[-1]["payload"]["sdp"] == "x"
    _cleanup(hub)


async def test_relay_drops_nonmember_and_stale_cid(store):
    # _relay is gated so a stale tab (or a non-member) can't leak a previous call's
    # signaling into the live one: forward only when a room exists, the sender is a
    # member, and the cid matches (a missing cid is allowed). The server re-stamps the
    # authoritative room.cid on the forwarded frame.
    hub, _ = _hub(store)
    kiosk_ws, parent_ws = _FakeWS(), _FakeWS()
    await hub.connect(kiosk_ws, Role.kiosk)
    await hub.connect(parent_ws, Role.parent)
    # (a) sender is NOT a member: parent joins (room exists) but the kiosk does not.
    await _join(hub, Role.parent)
    await hub.handle_envelope(Role.kiosk, {
        "type": "call.offer", "from": "kiosk", "to": "parent",
        "callId": "c1", "payload": {"sdp": "x"},
    })
    assert not any(m["type"] == "call.offer" for m in parent_ws.sent)  # dropped: non-member
    # Both members now → relay is live.
    await _join(hub, Role.kiosk)
    cid = hub._room.cid
    # (b) an offer whose cid mismatches the session is dropped.
    await hub.handle_envelope(Role.kiosk, {
        "type": "call.offer", "from": "kiosk", "to": "parent",
        "callId": "c1", "payload": {"sdp": "stale", "cid": cid + "-stale"},
    })
    assert not any(m["type"] == "call.offer" for m in parent_ws.sent)  # dropped: stale cid
    # A matching cid is forwarded.
    await hub.handle_envelope(Role.kiosk, {
        "type": "call.offer", "from": "kiosk", "to": "parent",
        "callId": "c1", "payload": {"sdp": "match", "cid": cid},
    })
    # An absent cid is also forwarded (mirrors the client's cidOk).
    await hub.handle_envelope(Role.kiosk, {
        "type": "call.offer", "from": "kiosk", "to": "parent",
        "callId": "c1", "payload": {"sdp": "nocid"},
    })
    offers = [m for m in parent_ws.sent if m["type"] == "call.offer"]
    assert [o["payload"]["sdp"] for o in offers] == ["match", "nocid"]
    # (c) every forwarded frame carries the authoritative re-stamped cid.
    assert all(o["payload"]["cid"] == cid for o in offers)
    _cleanup(hub)


async def test_parent_leave_closes_room(store):
    # The parent owns the call: a willful parent hang-up ends the room and the
    # kiosk is told room.closed (reason "ended"). The kiosk thus goes idle and
    # NEVER observes a "waiting" snapshot (only the parent's UI has that state).
    hub, _ = _hub(store)
    kiosk_ws, parent_ws = _FakeWS(), _FakeWS()
    await hub.connect(kiosk_ws, Role.kiosk)
    await hub.connect(parent_ws, Role.parent)
    await _join(hub, Role.kiosk)
    await _join(hub, Role.parent)
    await hub.handle_envelope(Role.parent, {
        "type": "room.leave", "from": "parent", "to": "server", "payload": {},
    })
    closed = [m for m in kiosk_ws.sent if m["type"] == "room.closed"]
    assert closed and closed[-1]["payload"]["reason"] == "ended"
    assert hub._room is None
    _cleanup(hub)


async def test_kiosk_leave_keeps_room_and_parent_sees_peer_absent(store):
    # The kid leaving keeps the room so the parent can wait: the parent's snapshot
    # flips peerPresent → False (UI shows "waiting"); the room stays active.
    hub, _ = _hub(store)
    kiosk_ws, parent_ws = _FakeWS(), _FakeWS()
    await hub.connect(kiosk_ws, Role.kiosk)
    await hub.connect(parent_ws, Role.parent)
    await _join(hub, Role.kiosk)
    await _join(hub, Role.parent)
    await hub.handle_envelope(Role.kiosk, {
        "type": "room.leave", "from": "kiosk", "to": "server", "payload": {},
    })
    assert _last_state(parent_ws)["peerPresent"] is False
    assert not any(m["type"] == "room.closed" for m in parent_ws.sent)
    assert hub._room is not None and Role.parent in hub._room.joined
    _cleanup(hub)


async def test_kiosk_leave_clears_own_incoming_flag(store):
    # A kiosk hang-up must NOT re-ring the kiosk: the room is kept for the waiting
    # parent (peer joined), but the kiosk is marked a willful leaver (room.left), so
    # its own snapshot reports incoming=False — never re-summoning the kiosk's answer
    # screen while the peer keeps the call alive (pre-literate invariant: no self-ring).
    hub, _ = _hub(store)
    kiosk_ws, parent_ws = _FakeWS(), _FakeWS()
    await hub.connect(kiosk_ws, Role.kiosk)
    await hub.connect(parent_ws, Role.parent)
    await _join(hub, Role.kiosk)
    await _join(hub, Role.parent)
    await hub.handle_envelope(Role.kiosk, {
        "type": "room.leave", "from": "kiosk", "to": "server", "payload": {},
    })
    ks = _last_state(kiosk_ws)
    assert ks["incoming"] is False and ks["active"] is False   # leaver: no self re-ring
    assert hub._room is not None and Role.parent in hub._room.joined  # room kept for peer
    _cleanup(hub)


async def test_kiosk_decline_closes_room_immediately(store):
    # An explicit decline ends the room NOW (no ~90s wait): the waiting parent gets
    # room.closed reason=declined and the room is cleared.
    hub, _ = _hub(store)
    kiosk_ws, parent_ws = _FakeWS(), _FakeWS()
    await hub.connect(kiosk_ws, Role.kiosk)
    await hub.connect(parent_ws, Role.parent)
    await _join(hub, Role.parent)                    # parent waits in the room
    await hub.handle_envelope(Role.kiosk, {          # kiosk refuses instead of joining
        "type": "room.decline", "from": "kiosk", "to": "server", "payload": {},
    })
    closed = [m for m in parent_ws.sent if m["type"] == "room.closed"]
    assert closed and closed[-1]["payload"]["reason"] == "declined"
    assert hub._room is None
    _cleanup(hub)


# ---------------- close: one message per role + bystander reset ----------------

async def test_close_sends_exactly_one_message_per_role(store):
    # On close each connected role gets EXACTLY ONE message — not a room.closed AND
    # a trailing room.state. Parent hang-up, both joined: the
    # kiosk (participant) gets one room.closed; the parent (leaver) gets one reset.
    hub, _ = _hub(store)
    kiosk_ws, parent_ws = _FakeWS(), _FakeWS()
    await hub.connect(kiosk_ws, Role.kiosk)
    await hub.connect(parent_ws, Role.parent)
    await _join(hub, Role.kiosk)
    await _join(hub, Role.parent)
    kiosk_ws.sent.clear(); parent_ws.sent.clear()
    await hub.handle_envelope(Role.parent, {
        "type": "room.leave", "from": "parent", "to": "server", "payload": {},
    })
    assert len(kiosk_ws.sent) == 1
    assert kiosk_ws.sent[0]["type"] == "room.closed" and kiosk_ws.sent[0]["payload"]["reason"] == "ended"
    assert len(parent_ws.sent) == 1
    assert parent_ws.sent[0]["type"] == "room.state" and parent_ws.sent[0]["payload"]["active"] is False
    _cleanup(hub)


async def test_close_resets_incoming_bystander_without_room_closed(store):
    # The load-bearing bystander case: the parent rings (start_ring), the kiosk
    # answers, the parent opens the page WITHOUT joining — it shows "incoming" via
    # the peer being joined, yet was never itself rung. When the kiosk leaves and
    # empties the room, the bystander parent gets a quiet reset (room.state
    # active=False), never a room.closed.
    hub, _ = _hub(store)
    kiosk_ws, parent_ws = _FakeWS(), _FakeWS()
    await hub.connect(kiosk_ws, Role.kiosk)
    await hub.start_ring(Role.parent, "video")            # parent initiator; rung={kiosk}
    await _join(hub, Role.kiosk)                            # kiosk answers → joined={kiosk}
    await hub.connect(parent_ws, Role.parent)              # parent opens page (bystander)
    ps = _last_state(parent_ws)
    assert ps["incoming"] is True and ps["active"] is False  # incoming, but not joined/rung
    parent_ws.sent.clear()
    await hub.handle_envelope(Role.kiosk, {               # kiosk leaves → room empties
        "type": "room.leave", "from": "kiosk", "to": "server", "payload": {},
    })
    assert hub._room is None
    assert _last_state(parent_ws) is not None and _last_state(parent_ws)["active"] is False
    assert not any(m["type"] == "room.closed" for m in parent_ws.sent)
    _cleanup(hub)


async def test_parent_token_minting_is_throttled(store):
    # The parent's sliding call-token refreshes at most once per ~TTL/3, not on
    # every broadcast.
    from app import call_tokens
    call_tokens.configure("sig-test-secret")               # else mint() no-ops
    hub, _ = _hub(store)
    kiosk_ws, parent_ws = _FakeWS(), _FakeWS()
    await hub.connect(kiosk_ws, Role.kiosk)
    await hub.connect(parent_ws, Role.parent)
    await _join(hub, Role.parent)                          # room exists, parent in it
    assert "token" in _last_state(parent_ws)               # first populated broadcast minted
    parent_ws.sent.clear()
    await hub._broadcast_room_state()                      # immediate re-broadcast
    assert "token" not in _last_state(parent_ws)           # throttled — no new token
    hub._room.parent_token_minted_at -= hub._call_token_ttl  # advance past the window
    parent_ws.sent.clear()
    await hub._broadcast_room_state()
    assert "token" in _last_state(parent_ws)               # mints again
    _cleanup(hub)


async def test_disconnect_keeps_room_and_marks_peer_disconnected(store):
    # A network drop (not a willful leave) keeps the room; the peer's snapshot shows
    # peerConnected=False (a blip) while peerPresent stays True — no hangup.
    hub, _ = _hub(store)
    kiosk_ws, parent_ws = _FakeWS(), _FakeWS()
    await hub.connect(kiosk_ws, Role.kiosk)
    await hub.connect(parent_ws, Role.parent)
    await _join(hub, Role.kiosk)
    await _join(hub, Role.parent)
    await hub.disconnect(parent_ws, Role.parent)
    ks = _last_state(kiosk_ws)
    assert ks["peerPresent"] is True and ks["peerConnected"] is False
    assert hub._room is not None and Role.parent in hub._room.joined
    _cleanup(hub)


async def test_reconnect_resumes_room(store):
    # WS drops then reconnects within the room → resume: a fresh room.state to the
    # rejoiner shows the peer present + connected again (drives the ICE restart).
    hub, _ = _hub(store)
    kiosk_ws, parent_ws = _FakeWS(), _FakeWS()
    await hub.connect(kiosk_ws, Role.kiosk)
    await hub.connect(parent_ws, Role.parent)
    await _join(hub, Role.kiosk)
    await _join(hub, Role.parent)
    await hub.disconnect(parent_ws, Role.parent)
    parent_ws2 = _FakeWS()
    await hub.connect(parent_ws2, Role.parent)        # reconnect (still a member)
    ps = _last_state(parent_ws2)
    assert ps["active"] is True and ps["peerPresent"] is True and ps["peerConnected"] is True
    assert _last_state(kiosk_ws)["peerConnected"] is True  # kiosk sees parent reachable again
    _cleanup(hub)


async def test_both_joined_cancels_timer(store):
    # Both members joined and connected → no life timer armed.
    hub, _ = _hub(store)
    kiosk_ws, parent_ws = _FakeWS(), _FakeWS()
    await hub.connect(kiosk_ws, Role.kiosk)
    await hub.connect(parent_ws, Role.parent)
    await _join(hub, Role.kiosk)
    await _join(hub, Role.parent)
    assert hub._room is not None and hub._room.life_task is None
    _cleanup(hub)


async def test_kiosk_connecting_into_waiting_room_is_marked_incoming(store):
    # Parent dispatched while the kiosk was asleep; when the kiosk connects it must
    # see the call as incoming (it was rung), so it shows the answer screen.
    hub, _ = _hub(store)
    await hub.start_ring(Role.parent, "video")        # parent rings, kiosk offline
    kiosk_ws = _FakeWS()
    await hub.connect(kiosk_ws, Role.kiosk)            # kiosk wakes + connects
    assert _last_state(kiosk_ws)["incoming"] is True
    _cleanup(hub)


async def test_unanswered_ring_times_out_and_stops_kiosk(store):
    # Bounds the kiosk ring: nobody answers within the window → the room closes and
    # the rung kiosk is told (room.closed no_answer) so it stops ringing.
    import asyncio
    hub = Hub(storage=store, room_lone_s=0.02, room_empty_collapse_s=0.02)
    push = _RecordPush(); hub.set_push_sender(push.send)
    kiosk_ws = _FakeWS()
    await hub.connect(kiosk_ws, Role.kiosk)
    await hub.start_ring(Role.parent, "video")        # kiosk rung, nobody joins
    assert hub._room is not None
    await asyncio.sleep(0.1)
    assert hub._room is None
    closed = [m for m in kiosk_ws.sent if m["type"] == "room.closed"]
    assert closed and closed[-1]["payload"]["reason"] == "no_answer"


async def test_unanswered_ring_pushes_call_cancel_to_kiosk(store):
    # A rung kiosk that never answers (here it's offline — the asleep case) gets a
    # 'call.cancel' push when the room times out, so its SW clears the lingering ring
    # notification. The connected kiosk also clears it client-side on room.closed.
    import asyncio
    hub = Hub(storage=store, room_lone_s=0.02, room_empty_collapse_s=0.02)
    push = _RecordPush(); hub.set_push_sender(push.send)
    await hub.start_ring(Role.parent, "video")        # kiosk rung (offline), nobody joins
    await asyncio.sleep(0.1)
    assert hub._room is None
    kinds = [p.get("kind") for _, p in push.calls]
    assert "call" in kinds and "call.cancel" in kinds  # the ring, then its cancellation


async def test_lone_room_times_out(store):
    import asyncio
    hub = Hub(storage=store, room_lone_s=0.02, room_empty_collapse_s=0.02)
    kiosk_ws = _FakeWS()
    await hub.connect(kiosk_ws, Role.kiosk)
    await _join(hub, Role.kiosk)                      # alone, no peer joins
    assert hub._room is not None
    await asyncio.sleep(0.1)
    assert hub._room is None                          # no-answer timer closed it
    assert any(m["type"] == "room.closed" and m["payload"]["reason"] == "no_answer"
               for m in kiosk_ws.sent)


async def test_both_disconnect_collapses_room(store):
    import asyncio
    hub = Hub(storage=store, room_empty_collapse_s=0.02, room_lone_s=5.0)
    kiosk_ws, parent_ws = _FakeWS(), _FakeWS()
    await hub.connect(kiosk_ws, Role.kiosk)
    await hub.connect(parent_ws, Role.parent)
    await _join(hub, Role.kiosk)
    await _join(hub, Role.parent)
    await hub.disconnect(kiosk_ws, Role.kiosk)
    await hub.disconnect(parent_ws, Role.parent)      # nobody connected now
    await asyncio.sleep(0.1)
    assert hub._room is None                          # collapsed


async def test_duplicate_media_reaction_notifies_once(store):
    # A re-tap of the same emoji on the same media is a storage no-op and must
    # NOT re-fire the Telegram notifier or re-broadcast.
    from app.models import MediaType
    hub = Hub(storage=store)
    notified = []

    async def notifier(media_id, emoji, role):
        notified.append((media_id, emoji, role))

    hub.set_reaction_notifier(notifier)
    mid, fn = await make_blob(store,b"x", "image/jpeg")
    await store.record(mid, MediaType.photo, "image/jpeg", fn, caption=None)
    env = {"type": "reaction", "from": "kiosk", "to": "server",
           "payload": {"emoji": "❤️", "mediaId": mid}}
    await hub.handle_envelope(Role.kiosk, dict(env))
    await hub.handle_envelope(Role.kiosk, dict(env))  # duplicate tap
    assert notified == [(mid, "❤️", "kiosk")]                  # notified exactly once
    assert await store.list_reactions(mid) == [{"emoji": "❤️", "role": "kiosk"}]


async def test_reaction_role_comes_from_sender_not_payload(store):
    # The reaction is attributed to the socket's authenticated role, never any
    # client-supplied value: a kiosk socket's reaction records as 'kiosk'.
    from app.models import MediaType
    hub = Hub(storage=store)
    mid, fn = await make_blob(store, b"x", "image/jpeg")
    await store.record(mid, MediaType.photo, "image/jpeg", fn, caption=None)
    await hub.handle_envelope(Role.kiosk, {
        "type": "reaction", "from": "kiosk", "to": "server",
        "payload": {"emoji": "❤️", "mediaId": mid, "role": "parent"},  # spoof attempt
    })
    assert await store.list_reactions(mid) == [{"emoji": "❤️", "role": "kiosk"}]


async def test_reaction_rejects_overlong_emoji(store):
    # An emoji over the cap is dropped: nothing persists.
    from app.models import MediaType
    hub = Hub(storage=store)
    mid, fn = await make_blob(store, b"x", "image/jpeg")
    await store.record(mid, MediaType.photo, "image/jpeg", fn, caption=None)
    await hub.handle_envelope(Role.kiosk, {
        "type": "reaction", "from": "kiosk", "to": "server",
        "payload": {"emoji": "x" * 100, "mediaId": mid},
    })
    assert await store.list_reactions(mid) == []


async def test_room_join_from_revoked_device_is_dropped(store):
    hub, _ = _hub(store)
    device_id, _tok = await store.create_device("kiosk", None)
    ws = _FakeWS()
    await hub.connect(ws, Role.kiosk, device_id=device_id)
    await store.revoke_device(device_id)
    await hub.handle_envelope(Role.kiosk, {
        "type": "room.join", "from": "kiosk", "to": "server", "payload": {},
    })
    assert ws.closed_code == 4401      # socket dropped
    assert hub._room is None           # join not processed
    _cleanup(hub)


# ---------------- call merge + reconnect ----------------

async def test_parent_joins_kiosk_room_merges(store):
    # Kid calls first (creates the room, waits). The parent opening the page sees
    # the call incoming, and joining MERGES into the kid's room — not a second one.
    hub, _ = _hub(store)
    kiosk_ws, parent_ws = _FakeWS(), _FakeWS()
    await hub.connect(kiosk_ws, Role.kiosk)
    await _join(hub, Role.kiosk)                       # kid waits in the room
    room_before = hub._room
    await hub.connect(parent_ws, Role.parent)          # parent opens the page
    assert _last_state(parent_ws)["incoming"] is True
    await _join(hub, Role.parent)                       # parent answers
    assert hub._room is room_before                     # same room object — merged
    assert hub._room.joined == {Role.kiosk, Role.parent}
    assert _last_state(kiosk_ws)["peerPresent"] is True
    _cleanup(hub)


async def test_room_state_carries_cid_and_new_call_gets_new_cid(store):
    # room.state hands both peers a per-call id; a fresh call after one ends gets a
    # DIFFERENT id, so stale offer/ice from the previous call is dropped client-side.
    hub, _ = _hub(store)
    kiosk_ws, parent_ws = _FakeWS(), _FakeWS()
    await hub.connect(kiosk_ws, Role.kiosk)
    await hub.connect(parent_ws, Role.parent)
    await _join(hub, Role.kiosk)
    cid1 = _last_state(kiosk_ws)["cid"]
    assert isinstance(cid1, str) and cid1
    await _join(hub, Role.parent)
    await hub.handle_envelope(Role.parent, {           # parent hangs up → room closes
        "type": "room.leave", "from": "parent", "to": "server", "payload": {},
    })
    assert hub._room is None
    await _join(hub, Role.kiosk)                        # a new call → new room
    cid2 = _last_state(kiosk_ws)["cid"]
    assert cid2 and cid2 != cid1                        # distinct per call
    _cleanup(hub)


async def test_reconnect_after_room_gone_reports_inactive(store):
    # After a call ends, a role reconnecting (e.g. the kiosk after a blip during
    # which the parent hung up) is told it's neither active nor incoming — the
    # signal the client uses to unwedge a frozen call screen.
    hub, _ = _hub(store)
    kiosk_ws, parent_ws = _FakeWS(), _FakeWS()
    await hub.connect(kiosk_ws, Role.kiosk)
    await hub.connect(parent_ws, Role.parent)
    await _join(hub, Role.kiosk)
    await _join(hub, Role.parent)
    await hub.handle_envelope(Role.parent, {           # parent hangs up while kiosk "blips"
        "type": "room.leave", "from": "parent", "to": "server", "payload": {},
    })
    assert hub._room is None
    kiosk_ws2 = _FakeWS()
    await hub.connect(kiosk_ws2, Role.kiosk)            # kiosk reconnects into the gone room
    ks = _last_state(kiosk_ws2)
    assert ks["active"] is False and ks["incoming"] is False
    _cleanup(hub)


# ---------------- idle reaper ----------------

async def test_sweep_idle_reaps_stale_socket(store):
    # A socket we haven't heard from beyond the idle threshold is force-closed, so a
    # half-open connection can't keep reading as online.
    import time
    hub = Hub(storage=store, ws_idle_reap_s=10.0)
    ws = _FakeWS()
    await hub.connect(ws, Role.kiosk)
    hub._last_seen[Role.kiosk] = time.monotonic() - 60.0   # backdate beyond threshold
    assert await hub.sweep_idle() == 1
    assert ws.closed_code == 4408


async def test_recent_frame_is_not_reaped(store):
    hub = Hub(storage=store, ws_idle_reap_s=60.0)
    ws = _FakeWS()
    await hub.connect(ws, Role.kiosk)
    await hub.handle_envelope(Role.kiosk, {
        "type": "ping", "from": "kiosk", "to": "server", "payload": {},
    })
    assert await hub.sweep_idle() == 0
    assert ws.closed_code is None


async def test_sweep_idle_spares_socket_revived_after_sample(store):
    # Staleness is sampled, then re-checked under the lock just before each
    # close — a socket that proves liveness after the sample but before its own close
    # is spared (and sweep_idle returns the count actually reaped, not sampled).
    # Simulate the gap: closing the first stale socket bumps the second's last-seen,
    # as if a frame landed during the close await.
    import time as _t
    hub = Hub(storage=store, ws_idle_reap_s=10.0)
    a, b = _FakeWS(), _FakeWS()
    await hub.connect(a, Role.kiosk)                       # sampled first (insertion order)
    await hub.connect(b, Role.parent)
    hub._last_seen[Role.kiosk] = _t.monotonic() - 60.0     # both stale at sample
    hub._last_seen[Role.parent] = _t.monotonic() - 60.0
    orig_close = a.close

    async def close_and_revive_b(code=1000, reason=""):
        hub._last_seen[Role.parent] = _t.monotonic()       # B revives during A's close
        await orig_close(code=code, reason=reason)

    a.close = close_and_revive_b
    assert await hub.sweep_idle() == 1                     # only A reaped
    assert a.closed_code == 4408
    assert b.closed_code is None                           # B spared by the re-check


def test_ws_idle_reap_floor_rejects_below_two_pings(tmp_path):
    # The reaper floor is ≥12s (≥2 missed 5s pings) so a single lost heartbeat
    # can't false-reap a live socket.
    from pydantic import ValidationError
    from app.config import Settings
    base = dict(
        _env_file=None, TELEGRAM_BOT_TOKEN="123:abc", TELEGRAM_PARENT_CHAT_ID=4242,
        COTURN_STATIC_AUTH_SECRET="secret", COTURN_HOST="turn.test",
        MEDIA_DIR=tmp_path / "media", DB_PATH=tmp_path / "linkid.sqlite",
        VAPID_PUBLIC_KEY="pub", VAPID_PRIVATE_KEY="priv",
        PUBLIC_BASE_URL="https://test.example",
    )
    assert Settings(**base, WS_IDLE_REAP_SECONDS=12).WS_IDLE_REAP_SECONDS == 12  # floor allowed
    with pytest.raises(ValidationError):
        Settings(**base, WS_IDLE_REAP_SECONDS=8)           # below floor → rejected


# ---------------- heartbeat ----------------

async def test_ping_is_answered_with_pong(store):
    # Application-level heartbeat: a ping is answered with a pong on the same
    # socket, letting the client detect a half-open connection (a network switch
    # the browser never surfaced as a close) and reconnect promptly.
    hub, _ = _hub(store)
    ws = _FakeWS()
    await hub.connect(ws, Role.kiosk)
    await hub.handle_envelope(Role.kiosk, {
        "type": "ping", "from": "kiosk", "to": "server", "payload": {},
    })
    assert any(m["type"] == "pong" for m in ws.sent)
