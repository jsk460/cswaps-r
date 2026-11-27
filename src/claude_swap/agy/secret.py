"""The OS secret stores agy uses, as byte blobs. Values are never printed, logged or put in argv.

macOS: /usr/bin/security only (the same tool agy's keyring library uses, so reads stay silent), writes through
`security -i` stdin. A value that does not fit that line is refused, never passed in argv: agy itself writes
through the same stdin line, so every item it made fits.
Windows: advapi32 CredReadW / CredWriteW (Generic), the bytes copied as they are (<= 2560 bytes).
"""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from claude_swap import spawn
from claude_swap.fsutil import replace_with_retry

LIVE_SERVICE, LIVE_ACCOUNT = "gemini", "antigravity"
SLOT_SERVICE = "cswaps-agy"
_SECURITY = "/usr/bin/security"
_NOT_FOUND = 44
_TIMEOUT = 8.0
_LINE = 4096 - 64
WIN_BLOB_MAX = 2560
_PLAIN = re.compile(rb"[A-Za-z0-9+/=:._-]{1,4000}")


class SecretError(Exception):
    """The store could not be used (locked, denied, timed out, too big). The text never holds a secret."""


class MacStore:
    def __init__(self, run=None):
        self._run = run or spawn.run

    def get(self, service: str, account: str) -> bytes | None:
        try:
            r = self._run([_SECURITY, "find-generic-password", "-a", account, "-s", service, "-w"],
                          capture_output=True, timeout=_TIMEOUT)
        except (subprocess.TimeoutExpired, OSError):
            raise SecretError("keychain did not answer") from None
        if r.returncode == _NOT_FOUND:
            return None
        if r.returncode != 0:
            raise SecretError(f"keychain refused (rc={r.returncode})")
        out = r.stdout if isinstance(r.stdout, bytes) else str(r.stdout).encode("utf-8")
        out = out[:-1] if out.endswith(b"\n") else out
        # `-w` prints non-printable data as hex: copying that text back would change the login, so refuse it
        if len(out) >= 32 and len(out) % 2 == 0 and all(c in b"0123456789abcdef" for c in out):
            try:
                raw = bytes.fromhex(out.decode("ascii"))
            except ValueError:
                raw = b""
            if raw and not all(32 <= b < 127 or b in (9, 10, 13) for b in raw):
                raise SecretError("keychain value is not plain text; not copied")
        return out

    def put(self, service: str, account: str, value: bytes) -> None:
        q = lambda s: '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'
        # agy's keyring library writes "go-keyring-base64:<base64>" through `-w` on this same stdin line, so a value of
        # those characters goes the same way (no growth); anything else goes as hex (-X). Never argv.
        if _PLAIN.fullmatch(value):
            line = f"add-generic-password -U -a {q(account)} -s {q(service)} -w {q(value.decode('ascii'))}\n"
        else:
            line = f"add-generic-password -U -a {q(account)} -s {q(service)} -X {value.hex()}\n"
        if len(line.encode("utf-8")) > _LINE:
            raise SecretError("login too long for the keychain line")
        try:
            r = self._run([_SECURITY, "-i"], input=line.encode("utf-8"), capture_output=True, timeout=_TIMEOUT)
        except (subprocess.TimeoutExpired, OSError):
            raise SecretError("keychain did not answer") from None
        if r.returncode != 0:
            raise SecretError(f"keychain write refused (rc={r.returncode})")

    def delete(self, service: str, account: str) -> None:
        try:
            r = self._run([_SECURITY, "delete-generic-password", "-a", account, "-s", service],
                          capture_output=True, timeout=_TIMEOUT)
        except (subprocess.TimeoutExpired, OSError):
            raise SecretError("keychain did not answer") from None
        if r.returncode not in (0, _NOT_FOUND):
            raise SecretError(f"keychain delete refused (rc={r.returncode})")


class WinStore:
    """Generic credentials, target "<service>:<account>" (agy's own naming)."""

    def __init__(self):
        import ctypes
        from ctypes import wintypes
        self._c, self._w = ctypes, wintypes

        class FILETIME(ctypes.Structure):
            _fields_ = [("lo", wintypes.DWORD), ("hi", wintypes.DWORD)]

        class CREDENTIALW(ctypes.Structure):
            _fields_ = [("Flags", wintypes.DWORD), ("Type", wintypes.DWORD), ("TargetName", wintypes.LPWSTR),
                        ("Comment", wintypes.LPWSTR), ("LastWritten", FILETIME), ("CredentialBlobSize", wintypes.DWORD),
                        ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)), ("Persist", wintypes.DWORD),
                        ("AttributeCount", wintypes.DWORD), ("Attributes", ctypes.c_void_p),
                        ("TargetAlias", wintypes.LPWSTR), ("UserName", wintypes.LPWSTR)]

        self._CRED = CREDENTIALW
        adv = ctypes.WinDLL("advapi32", use_last_error=True)
        self._read, self._write, self._del, self._free = adv.CredReadW, adv.CredWriteW, adv.CredDeleteW, adv.CredFree
        self._read.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.POINTER(CREDENTIALW))]
        self._write.argtypes = [ctypes.POINTER(CREDENTIALW), wintypes.DWORD]
        self._del.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]

    def _target(self, service, account):
        return f"{service}:{account}"

    def get(self, service: str, account: str) -> bytes | None:
        c = self._c
        p = c.POINTER(self._CRED)()
        if not self._read(self._target(service, account), 1, 0, c.byref(p)):
            if c.get_last_error() == 1168:   # ERROR_NOT_FOUND
                return None
            raise SecretError(f"credential manager refused ({c.get_last_error()})")
        try:
            cr = p.contents
            return bytes(c.string_at(cr.CredentialBlob, cr.CredentialBlobSize))
        finally:
            self._free(p)

    def user_of(self, service: str, account: str) -> tuple[str | None, int]:
        c = self._c
        p = c.POINTER(self._CRED)()
        if not self._read(self._target(service, account), 1, 0, c.byref(p)):
            return None, 2
        try:
            return p.contents.UserName, p.contents.Persist
        finally:
            self._free(p)

    def put(self, service: str, account: str, value: bytes) -> None:
        if len(value) > WIN_BLOB_MAX:
            raise SecretError("login too big for the credential manager")
        c = self._c
        user, persist = self.user_of(service, account)
        buf = (c.c_ubyte * len(value)).from_buffer_copy(value) if value else None
        cr = self._CRED()
        cr.Type, cr.TargetName, cr.Persist = 1, self._target(service, account), persist or 2
        cr.UserName = user if user is not None else account
        cr.CredentialBlobSize = len(value)
        cr.CredentialBlob = c.cast(buf, c.POINTER(c.c_ubyte)) if buf is not None else None
        if not self._write(c.byref(cr), 0):
            raise SecretError(f"credential manager write refused ({c.get_last_error()})")

    def delete(self, service: str, account: str) -> None:
        c = self._c
        if not self._del(self._target(service, account), 1, 0) and c.get_last_error() != 1168:
            raise SecretError(f"credential manager delete refused ({c.get_last_error()})")


def live_file() -> Path:
    """Where agy keeps its login when the OS store does not take it (its own fallback: a write to the keychain failed,
    or it is a headless host). Same place on every system."""
    return Path.home() / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"


_B64 = b"go-keyring-base64:"


def canonical(value: bytes | None) -> bytes | None:
    """A login as plain JSON bytes. The OS store holds agy's \"go-keyring-base64:<base64>\" form, agy's token file holds the
    JSON itself; every caller above this layer sees (and compares) the JSON. Anything that is not that form is left alone."""
    if value and value.startswith(_B64):
        try:
            return base64.b64decode(value[len(_B64):], validate=True)
        except ValueError:
            return value
    return value


def _as_store_form(value: bytes) -> bytes:
    """JSON -> agy's keyring form (plain characters: goes through `security -w` with no hex growth); other bytes unchanged."""
    try:
        ok = isinstance(json.loads(value.decode("utf-8")), dict)
    except (UnicodeDecodeError, ValueError):
        ok = False
    return _B64 + base64.b64encode(value) if ok else value


class LiveFileFallback:
    """The live agy login is the OS-store item when there is one, else agy's own token file. Everything else (the stored
    copies) stays in the OS store. Read: store first, file second (agy's own order). Write: where the live login is now
    (a store item stays in the store, no item means the file) — never both, so agy keeps reading the same place.
    The file is replaced whole (a fresh owner-only temp file next to it, then renamed, retried past Windows sharing
    locks); values are never printed. Callers see the login as plain JSON in both places (see canonical())."""

    def __init__(self, inner, path: Path | None = None):
        self._in = inner
        self._path = path or live_file()

    def _is_live(self, service: str, account: str) -> bool:
        return (service, account) == (LIVE_SERVICE, LIVE_ACCOUNT)

    def get(self, service: str, account: str) -> bytes | None:
        value = self._in.get(service, account)
        if value is not None or not self._is_live(service, account):
            return canonical(value)
        try:
            data = self._path.read_bytes()
        except FileNotFoundError:
            return None
        except OSError:
            raise SecretError("agy's token file could not be read") from None
        return canonical(data) if data else None

    def put(self, service: str, account: str, value: bytes) -> None:
        value = canonical(value)
        current = self._in.get(service, account)
        if not self._is_live(service, account) or current is not None:
            # a live item keeps the form it has now (agy reads it back its own way); stored copies use the plain-character
            # form on macOS only (`security -w`, no hex growth) — Windows keeps the bytes as they are (2560-byte limit)
            wrap = current.startswith(_B64) if (current is not None and self._is_live(service, account)) else isinstance(self._in, MacStore)
            return self._in.put(service, account, _as_store_form(value) if wrap else value)
        tmp = None
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=self._path.name + ".", suffix=".cswaps-tmp", dir=self._path.parent)   # owner-only
            with os.fdopen(fd, "wb") as f:
                f.write(value)
                f.flush()
                os.fsync(f.fileno())
            replace_with_retry(tmp, self._path)
            tmp = None
        except OSError:
            raise SecretError("agy's token file could not be written") from None
        finally:
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    def delete(self, service: str, account: str) -> None:
        return self._in.delete(service, account)     # the live login is never deleted by cswaps; only stored copies


def store():
    if sys.platform == "darwin":
        return LiveFileFallback(MacStore())
    if sys.platform == "win32":
        return LiveFileFallback(WinStore())
    raise SecretError("agy accounts are not supported on this system yet")
