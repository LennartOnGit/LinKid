"""Web Push helper — sends notifications to subscribed PWAs via pywebpush
(APNs / Mozilla / FCM, per the subscription endpoint)."""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Optional

from pywebpush import WebPushException, webpush

from .config import Settings
from .storage import MediaStore

log = logging.getLogger(__name__)


class PushSender:
    def __init__(self, settings: Settings, storage: MediaStore) -> None:
        self.settings = settings
        self.storage = storage
        self._validate_vapid_subject()

    def _validate_vapid_subject(self) -> None:
        """Fail loud at startup on a misconfigured VAPID_SUBJECT.

        py_vapid raises VapidException (not WebPushException) for a `sub` that isn't
        a mailto:/https: value, which _send_one would not catch, so every push would
        silently fail. Validating here (at create_app) surfaces the mistake at boot."""
        if not self.enabled:
            return
        sub = self.settings.VAPID_SUBJECT or ""
        if not sub.startswith(("mailto:", "https://")):
            raise ValueError(
                "VAPID_SUBJECT must start with 'mailto:' or 'https://' when VAPID "
                f"keys are configured; got {sub!r}. Set it to your admin contact, "
                "e.g. mailto:admin@example.com."
            )

    @property
    def enabled(self) -> bool:
        return bool(self.settings.VAPID_PRIVATE_KEY) and bool(self.settings.VAPID_PUBLIC_KEY)

    async def send_to_role(self, role: str, payload: dict) -> int:
        """Push the JSON payload to every subscription belonging to `role`.
        Returns the count of pushes successfully delivered."""
        if not self.enabled:
            log.info("push.send skipped: VAPID keys not configured")
            return 0
        subs = await self.storage.list_push_subscriptions(role=role)
        if not subs:
            log.info("push.send: no %s subscriptions registered", role)
            return 0
        body = json.dumps(payload)
        # Kiosk pushes need high-priority APNs + the CriticalAlertEnabled grant
        # to pierce Single App Mode's notification suppression on iOS.
        headers: dict[str, str] = {}
        if role == "kiosk":
            headers = {
                "apns-priority": "10",
                "apns-push-type": "alert",
                "Urgency": "high",
            }
        # Fan out concurrently so one slow/hung endpoint can't delay the rest.
        results = await asyncio.gather(
            *(self._send_one(s, body, headers or None) for s in subs),
            return_exceptions=True,
        )
        delivered = 0
        for s, res in zip(subs, results):
            if res is True:
                delivered += 1
            elif isinstance(res, BaseException):
                log.error(
                    "push: unexpected error for endpoint=%s",
                    s["endpoint"][:64], exc_info=res,
                )
        log.info("push: delivered %d/%d to role=%s", delivered, len(subs), role)
        return delivered

    async def _send_one(self, s: dict, body: str, headers: Optional[dict]) -> bool:
        """Deliver to one subscription; prune it on 404/410. True on success."""
        try:
            # pywebpush is blocking; run it off the event loop. The explicit timeout
            # is required: webpush() defaults to timeout=None (requests blocks
            # forever), which would hang this to_thread worker and the shared pool.
            await asyncio.to_thread(
                webpush,
                subscription_info={
                    "endpoint": s["endpoint"],
                    "keys": {"p256dh": s["p256dh"], "auth": s["auth"]},
                },
                data=body,
                vapid_private_key=self.settings.VAPID_PRIVATE_KEY,
                vapid_claims={"sub": self.settings.VAPID_SUBJECT},
                headers=headers,
                timeout=10,
            )
            return True
        except WebPushException as e:
            status = e.response.status_code if e.response is not None else None
            if status in (404, 410):
                log.info("push: pruning dead subscription %s (status=%s)", s["endpoint"][:64], status)
                await self.storage.delete_push_subscription(s["endpoint"])
            elif e.response is None:
                # No response means pywebpush rejected the subscription before any
                # HTTP request (e.g. a truncated p256dh/auth) — the row is
                # structurally dead, so prune it rather than retry forever.
                log.warning(
                    "push: pruning malformed subscription %s: %s",
                    s["endpoint"][:64], e,
                )
                await self.storage.delete_push_subscription(s["endpoint"])
            else:
                log.warning(
                    "push: webpush failed status=%s endpoint=%s: %s",
                    status, s["endpoint"][:64], e,
                )
            return False
