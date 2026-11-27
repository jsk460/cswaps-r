"""``cswaps agy ...``: several Antigravity CLI logins.

    cswaps agy list [--json]     stored agy accounts (number, slot id, label, active)
    cswaps agy add               store the agy login that is live now
    cswaps agy switch N|ID       make a stored account the live one (refused while agy runs)
    cswaps agy remove N|ID       forget a stored account (the live login is left alone)
"""

from __future__ import annotations

import json

from claude_swap.agy import secret, service
from claude_swap.printer import error

HELP = __doc__


def run(argv: list[str]) -> int:
    command = argv[0] if argv else "list"
    rest = argv[1:]
    try:
        if command in ("list", "ls", "status"):
            listed = service.rows()
            if "--json" in rest:
                print(json.dumps([{"number": r.number, "slot_id": r.slot_id, "label": r.label, "active": r.active} for r in listed], indent=2))
                return 0
            if not listed:
                print("No agy account is stored yet. Log in with agy, then: cswaps agy add")
            for r in listed:
                mark = "* active" if r.active else ("? unknown" if r.active is None else "")
                print(f" {r.number}  {r.label or 'agy ' + str(r.number)}  [{r.slot_id}]  {mark}".rstrip())
            return 0
        if command == "add":
            r = service.add_current()
            print(json.dumps({"number": r.number, "slot_id": r.slot_id, "label": r.label}) if "--json" in rest else f"Stored agy account {r.number}.")
            return 0
        if command == "switch":
            names = [a for a in rest if not a.startswith("--")]
            if not names:
                error("Say which account: cswaps agy switch <number|slot id>")
                return 2
            r = service.switch(names[0])
            print(json.dumps({"number": r.number, "slot_id": r.slot_id, "label": r.label}) if "--json" in rest else f"agy is now account {r.number}. Start agy again to use it.")
            return 0
        if command in ("remove", "rm"):
            names = [a for a in rest if not a.startswith("--")]
            if not names:
                error("Say which account: cswaps agy remove <number|slot id>")
                return 2
            r = service.remove(names[0])
            print(f"Removed agy account {r.number}.")
            return 0
        if command in ("help", "-h", "--help"):
            print(HELP)
            return 0
        error(f"Unknown agy command: {command}")
        return 2
    except (service.AgyError, secret.SecretError) as exc:
        error(str(exc))
        return 1
