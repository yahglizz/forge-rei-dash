"""grok_routine_ping.py — push one lead event to the owner's Grok bots (their HTTPS "routine webhook").

Why: paid AI is off on this box (FORGE_PAID_AI=0) and the old Solomon AI lanes no longer run. The
Grok bots, hosted elsewhere, own lead follow-up now, but nothing here told them about a lead. This
module is the box's one-way nudge: POST JSON with "Authorization: Bearer <key>".

The Grok bots never text a family; they only post Slack approval cards for the owner's tap. This
module makes no paid AI call and sends nothing to families.

Inert by default: returns False with no network unless FORGE_GROK_PING=1 AND the URL and key env
vars (names passed in) are both set AND the URL starts with https://. Never raises. Logs carry the
event name, the env var name and the error type / HTTP code only: never the key, the URL or any
payload value.

Stdlib only.
"""
from __future__ import annotations

import json
import logging
import os
import urllib.request
from datetime import datetime, timezone

_log = logging.getLogger("grok_routine_ping")
SOURCE = "forge-reios"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib forwards the Authorization header on a redirect. Refuse every redirect so the bearer
    key only ever goes to the exact URL the owner configured (a 3xx surfaces as an HTTPError)."""

    def redirect_request(self, *args, **kwargs):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _env(name):
    return (os.environ.get(name) or "").strip()


def enabled(url_env, key_env) -> bool:
    """True only when the master switch is on and the URL (https) + key are both set."""
    return (_env("FORGE_GROK_PING") == "1" and _env(url_env).startswith("https://")
            and bool(_env(key_env)))


def post(event: str, payload: dict, *, url_env: str, key_env: str, timeout=10) -> bool:
    """POST {"event", "source", "sent_at", **payload} to the routine webhook. True on a 2xx.
    False when inert (switch off / env missing / not https) or on any failure. Never raises."""
    try:
        if not enabled(url_env, key_env):
            return False
        body = {"event": event, "source": SOURCE,
                "sent_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                **(payload or {})}
        req = urllib.request.Request(
            _env(url_env), data=json.dumps(body).encode("utf-8"), method="POST",
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + _env(key_env),
                     "User-Agent": SOURCE})
        with _OPENER.open(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
        if 200 <= status < 300:
            return True
        _log.warning("grok ping %s (%s) failed: HTTP %s", event, url_env, status)
        return False
    except Exception as e:  # noqa: BLE001 — type + HTTP code only; never the key, URL or body
        code = getattr(e, "code", None)
        _log.warning("grok ping %s (%s) failed: %s%s", event, url_env, type(e).__name__,
                     f" {code}" if code else "")
        return False
