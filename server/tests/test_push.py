"""Web Push fan-out: concurrent delivery, dead-subscription pruning, APNs headers."""
import pytest
from pywebpush import WebPushException

from app.push import PushSender


class _Resp:
    def __init__(self, status_code):
        self.status_code = status_code


async def _seed_subs(store, endpoints, role="kiosk"):
    for ep in endpoints:
        await store.upsert_push_subscription(role, ep, "p256", "auth", "ua")


async def test_push_fan_out_delivers_all(monkeypatch, settings, store):
    sender = PushSender(settings, store)
    await _seed_subs(store, ["e1", "e2", "e3"])
    calls = []

    def fake_webpush(**kwargs):
        calls.append(kwargs["subscription_info"]["endpoint"])

    monkeypatch.setattr("app.push.webpush", fake_webpush)
    delivered = await sender.send_to_role("kiosk", {"kind": "test"})
    assert delivered == 3
    assert set(calls) == {"e1", "e2", "e3"}


async def test_push_prunes_dead_subscription_and_others_still_deliver(
    monkeypatch, settings, store,
):
    sender = PushSender(settings, store)
    await _seed_subs(store, ["live1", "dead", "live2"])

    def fake_webpush(**kwargs):
        ep = kwargs["subscription_info"]["endpoint"]
        if ep == "dead":
            raise WebPushException("gone", response=_Resp(410))

    monkeypatch.setattr("app.push.webpush", fake_webpush)
    delivered = await sender.send_to_role("kiosk", {"kind": "test"})
    # The dead one fails; a slow/failing endpoint must not block the others.
    assert delivered == 2
    remaining = {s["endpoint"] for s in await store.list_push_subscriptions("kiosk")}
    assert remaining == {"live1", "live2"}


async def test_push_disabled_without_vapid(monkeypatch, settings, store):
    settings = settings.model_copy(update={"VAPID_PRIVATE_KEY": "", "VAPID_PUBLIC_KEY": ""})
    sender = PushSender(settings, store)
    await _seed_subs(store, ["e1"])
    assert await sender.send_to_role("kiosk", {"kind": "test"}) == 0


async def test_kiosk_push_carries_apns_critical_headers(monkeypatch, settings, store):
    # The kiosk's high-priority APNs headers are what pierce Single App Mode's
    # notification suppression — the whole point of push on the locked device.
    sender = PushSender(settings, store)
    await _seed_subs(store, ["e1"], role="kiosk")
    seen = {}

    def fake_webpush(**kwargs):
        seen["headers"] = kwargs.get("headers")

    monkeypatch.setattr("app.push.webpush", fake_webpush)
    await sender.send_to_role("kiosk", {"kind": "test"})
    assert seen["headers"] == {
        "apns-priority": "10",
        "apns-push-type": "alert",
        "Urgency": "high",
    }


async def test_parent_push_has_no_apns_headers(monkeypatch, settings, store):
    # The kiosk-only header branch must not leak onto the parent push.
    sender = PushSender(settings, store)
    await _seed_subs(store, ["p1"], role="parent")
    seen = {}

    def fake_webpush(**kwargs):
        seen["headers"] = kwargs.get("headers")

    monkeypatch.setattr("app.push.webpush", fake_webpush)
    await sender.send_to_role("parent", {"kind": "test"})
    assert seen["headers"] is None


async def test_push_5xx_does_not_prune_subscription(monkeypatch, settings, store):
    # Only 404/410 mean "gone". A transient 5xx must leave the subscription in
    # place — otherwise a brief APNs outage would silently destroy live targets.
    sender = PushSender(settings, store)
    await _seed_subs(store, ["e1"], role="kiosk")

    def fake_webpush(**kwargs):
        raise WebPushException("server error", response=_Resp(500))

    monkeypatch.setattr("app.push.webpush", fake_webpush)
    delivered = await sender.send_to_role("kiosk", {"kind": "test"})
    assert delivered == 0
    remaining = {s["endpoint"] for s in await store.list_push_subscriptions("kiosk")}
    assert remaining == {"e1"}  # NOT pruned
