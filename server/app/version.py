"""Deploy version stamp — cache-busts assets and drives PWA auto-reload.

Set LINKID_BUILD_VERSION (a git SHA) at build time for a stamp that's stable
across restarts of the same build; otherwise it falls back to a process-start
timestamp (fine for local --reload, wrong for multi-worker).
"""
import os
import time

ASSET_VERSION: str = os.environ.get("LINKID_BUILD_VERSION") or str(int(time.time()))
