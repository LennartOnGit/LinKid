#!/usr/bin/env python3
"""Generate populated *.local.mobileconfig files from the templates in
profiles/, drawing the hostname from server/.env and prompting for the kiosk
device token + Wi-Fi credentials. XML escaping is handled by
xml.sax.saxutils.escape (single quotes included).

Usage:
    scripts/gen_profile.py            # prompt for path (a or b) + Wi-Fi
    scripts/gen_profile.py a          # Path A — single profile
    scripts/gen_profile.py b          # Path B — base + App Lock

Output files (all gitignored):
    Path A: profiles/path-a-restrictions.local.mobileconfig
    Path B: profiles/path-b-base.local.mobileconfig
            profiles/path-b-applock.local.mobileconfig
"""
from __future__ import annotations

import getpass
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

REPO_ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = REPO_ROOT / "server" / ".env"
PROFILES_DIR = REPO_ROOT / "profiles"

# A device token is <32-hex id>.<43-char url-safe secret>. Rejects a
# truncated/partial paste before it gets baked into a profile.
_DEVICE_TOKEN_RE = re.compile(r"^[0-9a-f]{32}\.[A-Za-z0-9_-]{43}$")

# Templates carry these placeholders inside <string>...</string>; in the
# on-disk XML the angle brackets are entity-encoded.
PLACEHOLDERS = {
    "host": "&lt;YOUR_LINKID_HOST&gt;",
    "credential": "&lt;YOUR_KIOSK_DEVICE_TOKEN&gt;",
    "ssid": "&lt;YOUR_WIFI_SSID&gt;",
    "password": "&lt;YOUR_WIFI_PASSWORD&gt;",
}
# Escape ' and " too (saxutils skips quotes by default), for attribute values.
_XML_ENTITIES = {'"': "&quot;", "'": "&apos;"}


def die(msg: str) -> None:
    print(f"ERROR: {msg}", file=sys.stderr)
    sys.exit(1)


def read_env(path: Path) -> dict[str, str]:
    if not path.is_file():
        die(f"{path} not found. Copy server/.env.example to server/.env first.")
    env: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        else:
            # Strip an unquoted trailing inline comment (` # ...`). Only for a
            # '#' preceded by whitespace, so a '#' inside the value (e.g. a Wi-Fi
            # password) is kept.
            value = re.split(r"\s+#", value, maxsplit=1)[0].rstrip()
        env[key] = value
    return env


def esc(value: str) -> str:
    return xml_escape(value, _XML_ENTITIES)


def write_secret(out: Path, text: str) -> None:
    """Write `text` to `out` with mode 0600 — the profile embeds the Wi-Fi
    password and kiosk token in plaintext. os.open sets the mode at creation;
    the chmod after covers an `out` that already existed."""
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, text.encode("utf-8"))
    finally:
        os.close(fd)
    os.chmod(out, 0o600)


def substitute(template: Path, out: Path, mapping: dict[str, str]) -> None:
    text = template.read_text(encoding="utf-8")
    for key, placeholder in PLACEHOLDERS.items():
        if key in mapping:
            text = text.replace(placeholder, esc(mapping[key]))
    write_secret(out, text)
    lint(out)
    print(f"Wrote {out}")


def lint(out: Path, also_remove: list[Path] | None = None) -> None:
    if not shutil.which("plutil"):
        return
    try:
        subprocess.run(
            ["plutil", "-lint", str(out)], check=True, stdout=subprocess.DEVNULL
        )
    except subprocess.CalledProcessError:
        # The secret-bearing file(s) were already written. Remove every file
        # written so far (the just-linted one plus any companion in also_remove)
        # so no plaintext secret is left behind, then abort.
        leftover: list[Path] = []
        for path in [out, *(also_remove or [])]:
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                leftover.append(path)
        if leftover:
            die(f"plutil -lint failed for {out}. These plaintext file(s) could "
                f"not be removed and still contain the Wi-Fi password — delete "
                f"them manually: {', '.join(str(p) for p in leftover)}")
        die(f"plutil -lint failed for {out}; the file(s) written this run were "
            f"removed. Check the template for invalid XML and re-run.")


def confirm_overwrite(out: Path) -> None:
    if out.exists():
        resp = input(f"{out} exists. Overwrite? [y/N] ").strip().lower()
        if resp not in ("y", "yes"):
            die("Aborted.")


def resolve_host(env: dict[str, str]) -> str:
    host = env.get("PUBLIC_HOSTNAME", "")
    if host:
        return host
    base = env.get("PUBLIC_BASE_URL", "")
    base = base.removeprefix("https://").removeprefix("http://")
    return base.split("/", 1)[0]


def prompt_kiosk_credential() -> str:
    """Prompt for the per-device token (?dt=) the kiosk Web Clip carries. Mint it
    with `bin/linkid-admin mkdevice kiosk "Kid iPad"`. Required — a locked kiosk
    with a bad/missing one just 401s."""
    print("\nKiosk device token for this profile's Web Clip.")
    print('  Mint one with:  bin/linkid-admin mkdevice kiosk "Kid iPad"')
    tok = input("Kiosk device token: ").strip()
    if not tok:
        die("A kiosk device token is required. Mint one with "
            "`bin/linkid-admin mkdevice kiosk` and paste it here.")
    # Catch a truncated/partial paste now, before it's baked into a profile the
    # kiosk can never authenticate with.
    if not _DEVICE_TOKEN_RE.match(tok):
        die(
            f"that doesn't look like a complete device token (got "
            f"{len(tok)} chars). Re-copy the FULL token from "
            f"`bin/linkid-admin mkdevice kiosk` — format is <32 hex>.<43 chars>."
        )
    return tok


def main(argv: list[str]) -> None:
    env = read_env(ENV_FILE)
    host = resolve_host(env)
    if not host:
        die(f"Neither PUBLIC_HOSTNAME nor PUBLIC_BASE_URL is set in {ENV_FILE}.")

    choice = argv[1].lower() if len(argv) > 1 else ""
    if not choice:
        print("\nWhich kiosk lockdown path?")
        print("  a) Restrictions only — notifications work, kid taps icon (Path A)")
        print("  b) Single App Mode  — auto-launch, notifications suppressed (Path B)\n")
        choice = input("Enter a or b: ").strip().lower()
    if choice not in ("a", "b"):
        die(f"invalid path choice '{choice}' (want a or b).")

    ssid = input("Wi-Fi SSID: ").strip()
    if not ssid:
        die("SSID cannot be empty.")
    password = getpass.getpass("Wi-Fi password: ")
    if not password:
        die("password cannot be empty.")

    credential = prompt_kiosk_credential()
    mapping = {"host": host, "credential": credential, "ssid": ssid, "password": password}

    if choice == "a":
        out_a = PROFILES_DIR / "path-a-restrictions.local.mobileconfig"
        confirm_overwrite(out_a)
        substitute(PROFILES_DIR / "path-a-restrictions.mobileconfig", out_a, mapping)
        steps = [
            "Next steps:",
            "  1. Tether the supervised iPhone to your Mac (Apple Configurator).",
            f"  2. Drag {out_a} onto the device tile.",
            "  3. Open LinKid and tap the 🔔 bell to subscribe to push.",
        ]
        written = [out_a]
    else:
        out_base = PROFILES_DIR / "path-b-base.local.mobileconfig"
        out_lock = PROFILES_DIR / "path-b-applock.local.mobileconfig"
        confirm_overwrite(out_base)
        confirm_overwrite(out_lock)
        substitute(PROFILES_DIR / "path-b-base.mobileconfig", out_base, mapping)
        # The App Lock template has no placeholders — copy it under the same
        # .local.mobileconfig naming as the populated base.
        shutil.copyfile(PROFILES_DIR / "path-b-applock.mobileconfig", out_lock)
        # No secret, but keep it owner-only so the generated set is uniform 0600.
        os.chmod(out_lock, 0o600)
        # On lint failure, also remove the secret-bearing base so no plaintext
        # Wi-Fi password is left behind.
        lint(out_lock, also_remove=[out_base])
        print(f"Wrote {out_lock}")
        steps = [
            "Next steps — Path B requires TWO profiles installed in order:",
            "  1. Tether the supervised iPhone to your Mac (Apple Configurator).",
            f"  2. Drag {out_base} onto the device. Wait for the Web Clip (~5s).",
            f"  3. Drag {out_lock} onto the device. iOS engages Single App Mode.",
            "  4. Open LinKid (auto-launches) and tap the 🔔 bell to subscribe.",
            "",
            "Order matters: App Lock targets com.apple.webapp; installing it",
            "before the Web Clip is registered leaves the locked app with no",
            "URL → black screen.",
        ]
        written = [out_base, out_lock]

    print()
    print("\n".join(steps))
    print()
    print("⚠️  SECURITY: the Wi-Fi password is written in PLAINTEXT into:")
    for w in written:
        print(f"      {w}")
    print("    These files are gitignored and created mode 0600 (owner-only),")
    print("    so other local users cannot read them — but any process running")
    print("    as you still can. Delete them once installed.")
    print()
    print("See docs/KIOSK_SETUP.md for the full kiosk supervision walkthrough.")


if __name__ == "__main__":
    main(sys.argv)
