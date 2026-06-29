"""Lifespan / app-wiring smoke test for create_app().

Drives the real lifespan end to end — single-process lock, persisted call-token
secret, orphan sweep, background loops — with the Telegram poller stubbed out
(no network). The route-level `app` fixture builds the app without the lifespan.
"""
import pytest


async def test_lifespan_wires_call_tokens_and_releases_lock(settings, monkeypatch):
    from app import main as main_module
    from app import call_tokens
    from app.telegram_bot import TelegramService
    from app.single_instance import (
        acquire_single_process_lock,
        release_single_process_lock,
    )

    # Make create_app() read the temp test settings, and keep the Telegram poller
    # offline (its start/stop are the only network-touching steps in the lifespan).
    monkeypatch.setattr(main_module, "get_settings", lambda: settings)

    async def _noop(self):
        return None

    monkeypatch.setattr(TelegramService, "start", _noop)
    monkeypatch.setattr(TelegramService, "stop", _noop)

    app = main_module.create_app()
    async with app.router.lifespan_context(app):
        storage = app.state.storage
        # The signing key was generated and persisted in kv...
        assert await storage.get_kv("call_token_secret")
        # ...and call_tokens was configured from it, so a fresh token round-trips.
        token = call_tokens.mint("parent", 60)
        assert call_tokens.verify(token) == "parent"

    # Clean shutdown released the single-process lock: re-acquiring now succeeds.
    fh = acquire_single_process_lock(settings.DB_PATH)
    release_single_process_lock(fh)
