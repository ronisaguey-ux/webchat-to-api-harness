#!/usr/bin/env python3
"""Gemini web RPC sidecar.

Why this exists: on 2026-11-15 the signed-in Gemini web app on the Acer stopped
accepting synthetic submits driven over CDP. The composer takes the text and the
send button is enabled, but Enter, an in-page click, a trusted mouse click on the
button and a `?q=` prefill all leave the prompt sitting in the composer, with no
chat RPC attempted and nothing thrown. The page's own batchexecute RPC answers
fine with the same cookies — so the lane talks to that RPC instead of the DOM.

    POST /generate {"prompt": str, "timeout_s": number} -> {"text": str}
    GET  /health                                        -> {"ok": bool, ...}

Cookies live in ~/.config/gemini-rpc/cookies.json as a list of Chrome cookie
objects (name/value/...). Rotated cookies are written back after every call so a
refreshed __Secure-1PSIDTS is not lost on restart.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from gemini_webapi import GeminiClient
from gemini_webapi.constants import Model
from gemini_webapi.types import AvailableModel

COOKIE_FILE = os.path.expanduser(
    os.environ.get("GEMINI_RPC_COOKIES", "~/.config/gemini-rpc/cookies.json")
)
PORT = int(os.environ.get("GEMINI_RPC_PORT", "8801"))
MAX_BODY = 4 * 1024 * 1024

# 2026-11-15 (owner): "switch the model to gemini flash lite, ur destroying my
# usage with the test prompts". Default to the free Lite model and only move to a
# paid model (GEMINI_RPC_MODEL=basic-pro / plus-pro) once the lane is proven.
MODEL_BY_NAME = {
    "unspecified": Model.UNSPECIFIED,
    "basic-lite": Model.BASIC_LITE,
    "basic-flash": Model.BASIC_FLASH,
    "basic-pro": Model.BASIC_PRO,
    "plus-lite": Model.PLUS_LITE,
    "plus-flash": Model.PLUS_FLASH,
    "plus-pro": Model.PLUS_PRO,
}
MODEL_NAME = os.environ.get("GEMINI_RPC_MODEL", "basic-lite").strip().lower()
# 2026-11-15 (owner): "dont ever use gemini pro". A Pro tier burns paid quota, so it
# is refused outright unless GEMINI_RPC_ALLOW_PRO=1 is set on purpose; an unknown or
# pro name degrades to Lite instead of quietly spending the owner's usage.
if "pro" in MODEL_NAME and os.environ.get("GEMINI_RPC_ALLOW_PRO") != "1":
    print(f"refusing model '{MODEL_NAME}' — Gemini Pro is disabled, using basic-lite", flush=True)
    MODEL_NAME = "basic-lite"
MODEL = MODEL_BY_NAME.get(MODEL_NAME, Model.BASIC_LITE)

# 2026-11-15 (owner): "switch the model picker to gemini 4 argon medium". The web UI
# offers it (Code & analysis -> 4 Argon -> Thinking level Medium) but the library's
# enum predates it, so Argon is built from the Pro entry with Argon's own model id.
# The id was recovered from the page's model payload: the four ids it lists are
# lite/hydrogen/pro plus e051ce1aa80aa576, which is the only one without a known
# name and the only one the menu shows besides them.
ARGON_MODEL_ID = "e051ce1aa80aa576"


def resolve_model(client):
    """The model object to send in the request header."""
    if MODEL_NAME in ("argon", "4-argon", "argon-medium"):
        base = client.resolve_model("gemini-pro").model_dump()
        return AvailableModel(**{
            **base,
            "model_id": ARGON_MODEL_ID,
            "model_name": "gemini-4-argon",
            "display_name": "Code & analysis",
            "description": "4 Argon",
            "aliases": ["argon", "4 argon", "argon medium", "code & analysis", "gemini-4-argon"],
            # 2026-11-15: model_number is the field the page itself sends. Copying Pro's
            # number (3) made every "Argon" request arrive as 3.1 Pro — the tab's history
            # labelled it Pro. Argon's own catalogue entry is ["",8,false,"argon",...], and
            # Carbon, which the API resolves to number 8, has the identical shape, so the
            # first int is the number. Use 8, not Pro's 3.
            "model_number": 8,
        })
    return MODEL


def log(msg: str) -> None:
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def load_cookies() -> dict[str, str]:
    with open(COOKIE_FILE, "r", encoding="utf-8") as fh:
        raw = json.load(fh)
    if isinstance(raw, dict):
        return {str(k): str(v) for k, v in raw.items()}
    return {c["name"]: c["value"] for c in raw if "name" in c}


def save_cookies(cookies: dict[str, str]) -> None:
    keep = {k: v for k, v in cookies.items() if "PSID" in k or k.startswith("__Secure")}
    tmp = COOKIE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(keep, fh, indent=1)
    os.replace(tmp, COOKIE_FILE)


class Rpc:
    """One client, one lock: Gemini throttles parallel turns on one account."""

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.client: GeminiClient | None = None
        self.chat = None
        self.authenticated: bool | None = None
        self.last_error: str | None = None

    async def connect(self) -> GeminiClient:
        if self.client is not None:
            return self.client
        cookies = load_cookies()
        psid = cookies.get("__Secure-1PSID")
        psidts = cookies.get("__Secure-1PSIDTS")
        if not psid:
            raise RuntimeError(f"no __Secure-1PSID in {COOKIE_FILE}")
        client = GeminiClient(psid, psidts, proxy=None)
        await client.init(timeout=90, auto_close=False, auto_refresh=True, verbose=False)
        self.client = client
        save_cookies(dict(client.cookies))
        log(f"client initialised (model {MODEL_NAME})")
        return client

    def reset(self) -> None:
        """Start the next turn on a fresh conversation."""
        self.chat = None
        log("thread reset — next turn opens a new conversation")

    async def generate(self, prompt: str, timeout_s: float) -> str:
        # A chat session, not a bare generate_content call: the gateway's tool loop
        # sends round after round WITHOUT replaying history (the tab used to supply
        # it), so continuity has to live here or every round restarts the task.
        async with self.lock:
            for attempt in (1, 2):
                client = await self.connect()
                try:
                    if self.chat is None:
                        self.chat = client.start_chat(model=resolve_model(client))
                        log(f"new conversation started on {MODEL_NAME}")
                    resp = await asyncio.wait_for(self.chat.send_message(prompt), timeout_s)
                    text = (resp.text or "").strip()
                    if not text:
                        raise RuntimeError("empty reply from gemini")
                    save_cookies(dict(client.cookies))
                    return text
                except Exception as exc:  # noqa: BLE001 - the reason belongs in the reply
                    self.last_error = f"{type(exc).__name__}: {exc}"
                    log(f"attempt {attempt} failed: {self.last_error}")
                    # A dead session or a rotated cookie is fixed by one reconnect.
                    self.client = None
                    self.chat = None
                    if attempt == 2:
                        raise
            raise RuntimeError("unreachable")


RPC = Rpc()

# One loop, one thread: every request submits a coroutine into it. asyncio.run() per
# request created a new loop each time, and the cached client's connections belong to
# the first loop — "Event loop is closed" / "attached to a different loop" on send #2.
LOOP = asyncio.new_event_loop()
threading.Thread(target=LOOP.run_forever, name="gemini-rpc-loop", daemon=True).start()


def run_sync(coro, timeout_s: float):
    return asyncio.run_coroutine_threadsafe(coro, LOOP).result(timeout + 30 if False else timeout_s + 30)


def clean_text(text: str) -> str:
    """Drop the UI-only markup the web client appends to a reply.

    Argon mode ends answers with an <ElicitationsGroup ...> block of follow-up chips.
    That is page furniture, not part of the answer — and it derails a caller that
    parses the reply as JSON (the harness tool contract).
    """
    text = re.sub(r"<ElicitationsGroup[\s\S]*?</ElicitationsGroup>", "", text)
    text = re.sub(r"<Elicitation\b[^>]*/>", "", text)
    return text.strip()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        if self.path == "/reset":
            RPC.reset()
            self._json(200, {"ok": True, "reset": True})
            return
        if self.path == "/health":
            self._json(200, {"ok": True, "model": MODEL_NAME, "connected": RPC.client is not None,
                             "last_error": RPC.last_error, "cookies": COOKIE_FILE})
            return
        self._json(404, {"error": "only /health and /generate exist"})

    def do_POST(self) -> None:  # noqa: N802 - http.server API
        if self.path == "/reset":
            RPC.reset()
            self._json(200, {"ok": True, "reset": True})
            return
        if self.path != "/generate":
            self._json(404, {"error": "only /health, /generate and /reset exist"})
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_BODY:
            self._json(400, {"error": f"bad Content-Length {length}"})
            return
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError as exc:
            self._json(400, {"error": f"invalid JSON: {exc}"})
            return
        prompt = (payload.get("prompt") or "").strip()
        if not prompt:
            self._json(400, {"error": "prompt is required"})
            return
        timeout_s = float(payload.get("timeout_s") or 600)
        started = time.monotonic()
        try:
            text = run_sync(RPC.generate(prompt, timeout_s), timeout_s)
        except Exception as exc:  # noqa: BLE001 - surface the cause to the caller
            log("generate failed:\n" + traceback.format_exc(limit=3))
            self._json(502, {"error": f"{type(exc).__name__}: {exc}",
                             "last_error": RPC.last_error})
            return
        text = clean_text(text)
        self._json(200, {"text": text, "ms": int((time.monotonic() - started) * 1000),
                         "chars": len(text)})

    def log_message(self, fmt: str, *args) -> None:  # keep the journal quiet
        del fmt, args


def main() -> int:
    # Warm the client up front so the first caller does not pay the handshake.
    try:
        run_sync(RPC.connect(), 120)
    except Exception as exc:  # noqa: BLE001 - serve anyway, the caller gets the reason
        RPC.last_error = f"{type(exc).__name__}: {exc}"
        log(f"warm-up failed (will retry on demand): {RPC.last_error}")
    log(f"listening on 127.0.0.1:{PORT}")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
