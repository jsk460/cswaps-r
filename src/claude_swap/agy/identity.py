"""Who a login belongs to, read inside this process only (never printed).

Order: the id_token's (iss, sub) when the blob carries one; else the refresh_token. Each becomes a digest; the e-mail
(display only) comes from the id_token. None = cannot tell — callers then refuse to overwrite any slot.
"""

from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import dataclass

_PREFIX = b"go-keyring-base64:"


@dataclass(frozen=True)
class Who:
    keys: tuple       # ("sub:<digest>", "rt:<digest>") — whichever the login carries; a slot matches on ANY of them
    email: str

    @property
    def key(self) -> str:
        return self.keys[0]


def _decode(blob: bytes):
    raw = blob
    if raw.startswith(_PREFIX):
        try:
            raw = base64.b64decode(raw[len(_PREFIX):], validate=False)
        except ValueError:
            return None
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None


def _find(obj, name: str, depth: int = 0):
    if depth > 6:
        return None
    if isinstance(obj, dict):
        v = obj.get(name)
        if isinstance(v, str) and v:
            return v
        for x in obj.values():
            hit = _find(x, name, depth + 1)
            if hit:
                return hit
    elif isinstance(obj, list):
        for x in obj[:20]:
            hit = _find(x, name, depth + 1)
            if hit:
                return hit
    return None


def _claims(jwt: str) -> dict:
    try:
        body = jwt.split(".")[1]
        body += "=" * (-len(body) % 4)
        d = json.loads(base64.urlsafe_b64decode(body))
    except (IndexError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def _digest(*parts: str) -> str:
    return hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()[:24]


def who(blob: bytes | None) -> Who | None:
    if not blob:
        return None
    data = _decode(blob)
    if data is None:
        return None
    keys, email = [], ""
    idt = _find(data, "id_token")
    if idt:
        c = _claims(idt)
        iss, sub = c.get("iss"), c.get("sub")
        if isinstance(iss, str) and isinstance(sub, str) and iss and sub:
            keys.append("sub:" + _digest(iss, sub))
            email = c.get("email") if isinstance(c.get("email"), str) else ""
    rt = _find(data, "refresh_token")
    if rt:
        keys.append("rt:" + _digest(rt))
    if not email:
        e = data.get("id_token_email") if isinstance(data, dict) else None      # agy's own token file keeps the e-mail beside the token
        email = e if isinstance(e, str) else ""
    return Who(tuple(keys), email) if keys else None
