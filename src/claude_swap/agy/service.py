"""List, add, switch and remove agy logins. The rules that keep a login from being lost (as Codex):

* A switch is refused while any agy program runs (its daemon too), or when that cannot be told: a running agy
  writes its refreshed login back and would undo the switch.
* A switch is refused while the live login is not stored, or when it cannot be told which slot it is.
* Before a switch the live login is saved back into ITS slot (tokens renew while agy runs), read back and compared.
* The chosen slot is written to the live place, read back and compared; on any failure the old live value is put back.
Slots have a fixed id (never reused); numbers are only their order.
"""

from __future__ import annotations

import json
import os
import secrets as _rand
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from claude_swap import paths
from claude_swap.agy import identity, secret
from claude_swap.fsutil import atomic_write_text


class AgyError(Exception):
    """One line for the user. Never holds a secret."""


@dataclass(frozen=True)
class Row:
    number: int
    slot_id: str
    label: str
    active: bool | None   # None = could not tell


def _meta_file(folder: Path | None) -> Path:
    return (folder or paths.get_backup_root() / "agy") / "slots.json"


def _load(folder: Path | None) -> list[dict]:
    try:
        data = json.loads(_meta_file(folder).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    out = []
    for s in data.get("slots", []) if isinstance(data, dict) else []:
        if isinstance(s, dict) and isinstance(s.get("id"), str) and isinstance(s.get("who"), str):
            out.append({"id": s["id"], "who": s["who"], "label": str(s.get("label") or ""), "added_at": float(s.get("added_at") or 0)})
    return sorted(out, key=lambda s: (s["added_at"], s["id"]))


def _save(slots: list[dict], folder: Path | None) -> None:
    f = _meta_file(folder)
    f.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(f, json.dumps({"slots": slots}, indent=2) + "\n")


def running_agy(*, run=subprocess.run, me: int | None = None) -> list[int] | None:
    """Process ids of running agy programs; None = the process list could not be read (treated as running)."""
    me = os.getpid() if me is None else me
    cmd = ["tasklist", "/FO", "CSV", "/NH"] if sys.platform == "win32" else ["ps", "-A", "-o", "pid=,comm="]
    try:
        done = run(cmd, capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    pids = []
    for line in (done.stdout or "").splitlines():
        if sys.platform == "win32":
            parts = [p.strip('"') for p in line.strip().split('","')]
            pid, name = (parts[1], parts[0]) if len(parts) >= 2 else ("", "")
        else:
            pid, _, name = line.strip().partition(" ")
        prog = os.path.basename(name.strip().replace("\\", "/")).lower()
        if pid.isdigit() and prog in ("agy", "agy.exe") and int(pid) != me:
            pids.append(int(pid))
    return sorted(pids)


def _live(st) -> bytes | None:
    return st.get(secret.LIVE_SERVICE, secret.LIVE_ACCOUNT)


def _match(slots: list[dict], who) -> dict | None:
    """The ONE slot this identity is; None when none or several (never guess)."""
    if who is None:
        return None
    hits = [s for s in slots if s["who"] == who.key]
    return hits[0] if len(hits) == 1 else None


def rows(*, st=None, folder: Path | None = None) -> list[Row]:
    st = st or secret.store()
    slots = _load(folder)
    try:
        who = identity.who(_live(st))
    except secret.SecretError:
        who = False
    out = []
    for i, s in enumerate(slots, start=1):
        active = None if who is False else (who is not None and s["who"] == who.key)
        out.append(Row(i, s["id"], s["label"], active))
    return out


def add_current(*, st=None, folder: Path | None = None) -> Row:
    st = st or secret.store()
    blob = _live(st)
    who = identity.who(blob)
    if blob is None:
        raise AgyError("No agy login on this computer. Log in with agy first.")
    if who is None:
        raise AgyError("This agy login cannot be told apart from others, so it is not stored.")
    slots = _load(folder)
    hit = _match(slots, who)
    if hit is None:
        if any(s["who"] == who.key for s in slots):
            raise AgyError("This login matches more than one stored slot; remove the extra one first.")
        hit = {"id": _rand.token_hex(6), "who": who.key, "label": who.email, "added_at": time.time()}
        slots.append(hit)
    elif who.email and not hit["label"]:
        hit["label"] = who.email
    _put_checked(st, secret.SLOT_SERVICE, hit["id"], blob)
    _save(slots, folder)
    n = next(i for i, s in enumerate(_load(folder), start=1) if s["id"] == hit["id"])
    return Row(n, hit["id"], hit["label"], True)


def _put_checked(st, service: str, account: str, blob: bytes) -> None:
    st.put(service, account, blob)
    if st.get(service, account) != blob:
        raise AgyError("The stored copy did not read back the same; nothing was switched.")


def resolve(target: str, listed: list[Row]) -> Row:
    t = target.strip()
    for r in listed:
        if r.slot_id == t or (t.isdigit() and r.number == int(t)) or (r.label and r.label.lower() == t.lower()):
            return r
    raise AgyError(f"No stored agy account matches '{t}'.")


def switch(target: str, *, st=None, folder: Path | None = None, running=running_agy) -> Row:
    st = st or secret.store()
    procs = running()
    if procs is None:
        raise AgyError("Could not tell whether agy is running, so nothing was switched.")
    if procs:
        raise AgyError("agy is running (process " + ", ".join(map(str, procs[:3])) + "). Close every agy and its remote-control daemon first.")
    slots = _load(folder)
    chosen = resolve(target, rows(st=st, folder=folder))
    old = _live(st)
    who = identity.who(old)
    if old is not None:
        mine = _match(slots, who)
        if mine is None:
            raise AgyError("The live agy login is not stored (or cannot be told which one it is), so a switch would lose it. Run `cswaps agy add` first.")
        if mine["id"] == chosen.slot_id:
            return Row(chosen.number, chosen.slot_id, chosen.label, True)
        _put_checked(st, secret.SLOT_SERVICE, mine["id"], old)      # save the live login back into its own slot
    new = st.get(secret.SLOT_SERVICE, chosen.slot_id)
    if not new:
        raise AgyError("The stored copy of that account is missing; nothing was switched.")
    try:
        st.put(secret.LIVE_SERVICE, secret.LIVE_ACCOUNT, new)
        if st.get(secret.LIVE_SERVICE, secret.LIVE_ACCOUNT) != new:
            raise AgyError("The live agy login did not read back the same.")
    except (secret.SecretError, AgyError):
        if old is not None:
            try:
                st.put(secret.LIVE_SERVICE, secret.LIVE_ACCOUNT, old)
            except secret.SecretError:
                raise AgyError("The switch failed and the old login could not be put back; it is still kept in its slot — switch to it again.") from None
        raise AgyError("The switch failed; the previous agy login was put back.") from None
    return Row(chosen.number, chosen.slot_id, chosen.label, True)


def remove(target: str, *, st=None, folder: Path | None = None) -> Row:
    """Forget a stored slot. The live login is left alone."""
    st = st or secret.store()
    chosen = resolve(target, rows(st=st, folder=folder))
    st.delete(secret.SLOT_SERVICE, chosen.slot_id)
    _save([s for s in _load(folder) if s["id"] != chosen.slot_id], folder)
    return chosen
