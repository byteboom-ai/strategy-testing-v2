"""Delivers one message to the Discord webhook. The only place of this program that talks to the network, and it only talks to Discord.

What matters here is to know whether a message MAY have arrived. Connecting and sending are therefore separate steps:

  SENT      Discord answered with the message it made
  LATER     it certainly did not arrive (no connection, not all of it was sent, "too many requests", server not available): try again later
  UNSURE    all of it was sent and no clear answer came back: it may have arrived, so it is not sent again by itself
  REFUSED   Discord does not accept this content: sending it again would change nothing
  CLOSED    the webhook does not exist any more or its token is wrong: nothing may be sent to it until a person changes the setting
"""
from __future__ import annotations

import http.client
import json
import ssl
import uuid
from dataclasses import dataclass

from .config import Webhook

SENT, LATER, UNSURE, REFUSED, CLOSED = "sent", "later", "unsure", "refused", "closed"
NOT_TAKEN = (500, 502, 503, 521, 522, 523)               # the server says that it did not process the request
AGENT = "DiscordBot (https://discord.com, 1.0)"           # the form Discord asks for; says nothing about this project
CONNECT_S, ANSWER_S = 10.0, 30.0


@dataclass(frozen=True)
class Outcome:
    state: str
    why: str = ""
    wait_s: float | None = None                           # LATER: Discord said how long to wait
    message_id: str | None = None


def _connection(host: str) -> http.client.HTTPSConnection:
    return http.client.HTTPSConnection(host, timeout=CONNECT_S, context=ssl.create_default_context())


def _body(message: dict, file: tuple[str, str] | None) -> tuple[bytes, str]:
    if file is None:
        return json.dumps(message).encode(), "application/json"
    name, text = file
    message = dict(message, attachments=[dict(id=0, filename=name)])
    edge = "trade-monitor-" + uuid.uuid4().hex
    parts = [f'--{edge}\r\nContent-Disposition: form-data; name="payload_json"\r\nContent-Type: application/json\r\n\r\n{json.dumps(message)}\r\n',
             f'--{edge}\r\nContent-Disposition: form-data; name="files[0]"; filename="{name}"\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n{text}\r\n',
             f"--{edge}--\r\n"]
    return "".join(parts).encode(), f"multipart/form-data; boundary={edge}"


def _wait(headers, body: dict) -> float:
    for v in (body.get("retry_after"), headers.get("Retry-After")):
        try:
            return min(max(float(v), 1.0), 86_400.0)
        except (TypeError, ValueError):
            continue
    return 60.0


def _json(raw: bytes) -> dict:
    try:
        d = json.loads(raw)
        return d if isinstance(d, dict) else {}
    except ValueError:
        return {}


def send(hook: Webhook, message: dict, file: tuple[str, str] | None = None, *, connection=_connection) -> Outcome:
    """Never raises for anything the network or Discord does. The reason never contains the webhook's address."""
    body, kind = _body(message, file)
    conn = connection(hook.host)
    try:
        try:
            conn.connect()
            conn.request("POST", hook.path + "?wait=true", body=body, headers={"Content-Type": kind, "User-Agent": AGENT})
        except (OSError, http.client.HTTPException) as e:
            return Outcome(LATER, f"no connection to Discord ({type(e).__name__})")
        try:
            if getattr(conn, "sock", None) is not None:
                conn.sock.settimeout(ANSWER_S)
            answer = conn.getresponse()
            status, headers = answer.status, answer.headers
        except (OSError, http.client.HTTPException) as e:
            return Outcome(UNSURE, f"sent, but Discord's answer did not arrive ({type(e).__name__})")
        try:
            said = _json(answer.read(65_536))
        except (OSError, http.client.HTTPException):                     # the status is known, and that decides
            said = {}
    finally:
        conn.close()
    if 200 <= status < 300:
        return Outcome(SENT, message_id=str(said["id"]) if said.get("id") else None)
    if status == 429:
        return Outcome(LATER, "Discord asks to slow down", _wait(headers, said))
    if status in (401, 404):
        return Outcome(CLOSED, f"the webhook does not exist or its token is wrong (HTTP {status})")
    if status == 403:
        return Outcome(LATER, "Discord does not allow this now (HTTP 403)", 3600.0)
    if status in NOT_TAKEN:
        return Outcome(LATER, f"Discord is not available (HTTP {status})")
    if status >= 500:
        return Outcome(UNSURE, f"sent, but no clear answer came back (HTTP {status})")
    return Outcome(REFUSED, f"Discord does not accept the message (HTTP {status}, code {said.get('code', '?')})")


def check(hook: Webhook, *, connection=_connection) -> str:
    """Ask Discord whether the webhook exists. Sends no message. -> "" when it is fine, else what is wrong."""
    conn = connection(hook.host)
    try:
        conn.connect()
        conn.request("GET", hook.path, headers={"User-Agent": AGENT})
        status = conn.getresponse().status
    except (OSError, http.client.HTTPException) as e:
        return f"no connection to Discord ({type(e).__name__})"
    finally:
        conn.close()
    return "" if status == 200 else f"Discord answered HTTP {status}" + (": the webhook does not exist or its token is wrong" if status in (401, 404) else "")
