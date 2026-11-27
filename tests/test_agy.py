import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from claude_swap.agy import identity, secret, service  # noqa: E402
import base64  # noqa: E402


def jwt(claims):
    b = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    return f"{b({'alg': 'none'})}.{b(claims)}.sig"


def login(sub, email, rt, access="a"):
    return json.dumps({"token": {"access_token": access, "refresh_token": rt, "id_token": jwt({"iss": "https://accounts.google.com", "sub": sub, "email": email})}}).encode()


class FakeStore:
    def __init__(self, live=None):
        self.d = {}
        if live is not None:
            self.d[(secret.LIVE_SERVICE, secret.LIVE_ACCOUNT)] = live
        self.fail_put = set()

    def get(self, s, a):
        return self.d.get((s, a))

    def put(self, s, a, v):
        if (s, a) in self.fail_put:
            raise secret.SecretError("refused")
        self.d[(s, a)] = bytes(v)

    def delete(self, s, a):
        self.d.pop((s, a), None)

    @property
    def live(self):
        return self.d.get((secret.LIVE_SERVICE, secret.LIVE_ACCOUNT))


A1 = login("111", "a@example.com", "rtA")
A2 = login("111", "a@example.com", "rtA", access="renewed")   # same account, tokens renewed
B1 = login("222", "b@example.com", "rtB")
idle = lambda: []


class AgyServiceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_add_two_and_switch_back_and_forth(self):
        st = FakeStore(A1)
        a = service.add_current(st=st, folder=self.folder)
        st.d[(secret.LIVE_SERVICE, secret.LIVE_ACCOUNT)] = B1      # the owner logs in to B with agy
        b = service.add_current(st=st, folder=self.folder)
        self.assertNotEqual(a.slot_id, b.slot_id)
        rows = service.rows(st=st, folder=self.folder)
        self.assertEqual([(r.number, r.label, r.active) for r in rows], [(1, "a@example.com", False), (2, "b@example.com", True)])
        st.d[(secret.LIVE_SERVICE, secret.LIVE_ACCOUNT)] = login("222", "b@example.com", "rtB", access="renewed")
        service.switch("1", st=st, folder=self.folder, running=idle)
        self.assertEqual(st.live, A1)
        # B's renewed login was saved back into B's slot before the switch
        self.assertIn(b"renewed", st.get(secret.SLOT_SERVICE, b.slot_id))
        service.switch(b.slot_id, st=st, folder=self.folder, running=idle)
        self.assertIn(b"renewed", st.live)

    def test_renewed_live_saves_back_into_its_slot(self):
        st = FakeStore(A1)
        a = service.add_current(st=st, folder=self.folder)
        st.d[(secret.LIVE_SERVICE, secret.LIVE_ACCOUNT)] = B1
        service.add_current(st=st, folder=self.folder)
        service.switch("1", st=st, folder=self.folder, running=idle)
        st.d[(secret.LIVE_SERVICE, secret.LIVE_ACCOUNT)] = A2
        service.switch("2", st=st, folder=self.folder, running=idle)
        self.assertEqual(st.get(secret.SLOT_SERVICE, a.slot_id), A2)

    def test_unstored_live_is_never_lost(self):
        st = FakeStore(A1)
        service.add_current(st=st, folder=self.folder)
        st.d[(secret.LIVE_SERVICE, secret.LIVE_ACCOUNT)] = B1          # B logged in, not stored
        with self.assertRaises(service.AgyError):
            service.switch("1", st=st, folder=self.folder, running=idle)
        self.assertEqual(st.live, B1)

    def test_unknown_identity_refused(self):
        st = FakeStore(b"not json at all")
        with self.assertRaises(service.AgyError):
            service.add_current(st=st, folder=self.folder)

    def test_refused_while_agy_runs_or_unknown(self):
        st = FakeStore(A1)
        service.add_current(st=st, folder=self.folder)
        st.d[(secret.LIVE_SERVICE, secret.LIVE_ACCOUNT)] = B1
        service.add_current(st=st, folder=self.folder)
        for running in (lambda: [123], lambda: None):
            with self.assertRaises(service.AgyError):
                service.switch("1", st=st, folder=self.folder, running=running)
            self.assertEqual(st.live, B1)

    def test_failed_live_write_puts_the_old_back(self):
        st = FakeStore(A1)
        service.add_current(st=st, folder=self.folder)
        st.d[(secret.LIVE_SERVICE, secret.LIVE_ACCOUNT)] = B1
        service.add_current(st=st, folder=self.folder)

        class Flaky(FakeStore):
            pass
        orig_put = st.put
        calls = {"n": 0}

        def put(s, a, v):
            if (s, a) == (secret.LIVE_SERVICE, secret.LIVE_ACCOUNT):
                calls["n"] += 1
                if calls["n"] == 1:
                    st.d[(s, a)] = b"half"          # a write that lands wrong
                    return
            orig_put(s, a, v)
        st.put = put
        with self.assertRaises(service.AgyError):
            service.switch("1", st=st, folder=self.folder, running=idle)
        self.assertEqual(st.live, B1)

    def test_remove_keeps_live_and_ids_are_stable(self):
        st = FakeStore(A1)
        a = service.add_current(st=st, folder=self.folder)
        st.d[(secret.LIVE_SERVICE, secret.LIVE_ACCOUNT)] = B1
        b = service.add_current(st=st, folder=self.folder)
        service.remove(a.slot_id, st=st, folder=self.folder)
        rows = service.rows(st=st, folder=self.folder)
        self.assertEqual([(r.number, r.slot_id) for r in rows], [(1, b.slot_id)])
        self.assertEqual(st.live, B1)
        self.assertIsNone(st.get(secret.SLOT_SERVICE, a.slot_id))

    def test_slot_file_has_no_secret(self):
        st = FakeStore(A1)
        service.add_current(st=st, folder=self.folder)
        text = (self.folder / "slots.json").read_text(encoding="utf-8")
        for s in ("rtA", "access_token", "111"):
            self.assertNotIn(s, text)

    def test_identity_prefers_sub_and_survives_renewal(self):
        self.assertEqual(identity.who(A1).key, identity.who(A2).key)
        self.assertNotEqual(identity.who(A1).key, identity.who(B1).key)
        enc = b"go-keyring-base64:" + base64.b64encode(A1)
        self.assertEqual(identity.who(enc).key, identity.who(A1).key)
        rt_only = json.dumps({"refresh_token": "zz"}).encode()
        self.assertTrue(identity.who(rt_only).key.startswith("rt:"))

    def test_damaged_slot_list_is_never_overwritten(self):
        st = FakeStore(A1)
        service.add_current(st=st, folder=self.folder)
        (self.folder / "slots.json").write_text("{broken", encoding="utf-8")
        with self.assertRaises(service.AgyError):
            service.add_current(st=st, folder=self.folder)
        self.assertEqual((self.folder / "slots.json").read_text(encoding="utf-8"), "{broken")

    def test_entry_without_id_is_an_error_not_dropped(self):
        st = FakeStore(A1)
        service.add_current(st=st, folder=self.folder)
        (self.folder / "slots.json").write_text('{"slots": [{"who": ["x"]}]}', encoding="utf-8")
        with self.assertRaises(service.AgyError):
            service.add_current(st=st, folder=self.folder)

    def test_relogin_keys_follow_on_save_back(self):
        st = FakeStore(A1)
        a = service.add_current(st=st, folder=self.folder)
        st.d[(secret.LIVE_SERVICE, secret.LIVE_ACCOUNT)] = B1
        service.add_current(st=st, folder=self.folder)
        service.switch("1", st=st, folder=self.folder, running=idle)
        st.d[(secret.LIVE_SERVICE, secret.LIVE_ACCOUNT)] = login("111", "a@example.com", "rtA2")   # A logs in again: new token
        service.switch("2", st=st, folder=self.folder, running=idle)
        st.d[(secret.LIVE_SERVICE, secret.LIVE_ACCOUNT)] = json.dumps({"token": {"refresh_token": "rtA2"}}).encode()
        rows = service.rows(st=st, folder=self.folder)
        self.assertEqual([r.slot_id for r in rows if r.active], [a.slot_id])

    def test_many_relogins_keep_the_account_key(self):
        st = FakeStore(A1)
        a = service.add_current(st=st, folder=self.folder)
        st.d[(secret.LIVE_SERVICE, secret.LIVE_ACCOUNT)] = B1
        service.add_current(st=st, folder=self.folder)
        for i in range(8):                                          # A logs in again and again, switching each time
            service.switch("1", st=st, folder=self.folder, running=idle)
            st.d[(secret.LIVE_SERVICE, secret.LIVE_ACCOUNT)] = login("111", "a@example.com", f"rtA{i}")
            service.switch("2", st=st, folder=self.folder, running=idle)
        st.d[(secret.LIVE_SERVICE, secret.LIVE_ACCOUNT)] = login("111", "a@example.com", "fresh")
        self.assertEqual([r.slot_id for r in service.rows(st=st, folder=self.folder) if r.active], [a.slot_id])
        who = json.loads((self.folder / "slots.json").read_text(encoding="utf-8"))["slots"][0]["who"]
        self.assertTrue(any(k.startswith("sub:") for k in who) and len(who) <= 5)

    def test_no_live_login_refused(self):
        st = FakeStore(A1)
        service.add_current(st=st, folder=self.folder)
        st.d.pop((secret.LIVE_SERVICE, secret.LIVE_ACCOUNT))
        with self.assertRaises(service.AgyError):
            service.switch("1", st=st, folder=self.folder, running=idle)
        self.assertIsNone(st.live)

    def test_restore_failure_says_so(self):
        st = FakeStore(A1)
        service.add_current(st=st, folder=self.folder)
        st.d[(secret.LIVE_SERVICE, secret.LIVE_ACCOUNT)] = B1
        service.add_current(st=st, folder=self.folder)
        st.fail_put.add((secret.LIVE_SERVICE, secret.LIVE_ACCOUNT))
        with self.assertRaises(service.AgyError) as cm:
            service.switch("1", st=st, folder=self.folder, running=idle)
        self.assertIn("NOT be restored", str(cm.exception))

    def test_renewed_without_id_token_still_matches(self):
        st = FakeStore(A1)
        a = service.add_current(st=st, folder=self.folder)
        st.d[(secret.LIVE_SERVICE, secret.LIVE_ACCOUNT)] = json.dumps({"token": {"access_token": "n", "refresh_token": "rtA"}}).encode()
        rows = service.rows(st=st, folder=self.folder)
        self.assertEqual([(r.slot_id, r.active) for r in rows], [(a.slot_id, True)])

    def test_running_agy_parse(self):
        class R:
            returncode = 0
            stdout = "  10 /Users/x/.local/bin/agy\n  11 /bin/zsh\n  12 agy\n"
        with mock.patch.object(service.sys, "platform", "darwin"):
            self.assertEqual(service.running_agy(run=lambda *a, **k: R(), me=12), [10])
        class F:
            returncode = 1
            stdout = ""
        self.assertIsNone(service.running_agy(run=lambda *a, **k: F()))


def filelogin(email, rt, access="a"):
    """agy's own token file: no id_token, the e-mail beside the token."""
    return json.dumps({"auth_method": "oauth", "id_token_email": email, "token": {"access_token": access, "token_type": "Bearer", "refresh_token": rt, "expiry": "x", "expires_in": 3599}}).encode()


class LiveFileTest(unittest.TestCase):
    """The live agy login in agy's own file (no keychain item): save, A -> B -> A, and the file's shape and mode."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.path = self.dir / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
        self.path.parent.mkdir(parents=True)
        self.inner = FakeStore()                       # the OS store: no live item
        self.st = secret.LiveFileFallback(self.inner, self.path)
        self.folder = self.dir / "slots"

    def tearDown(self):
        self.tmp.cleanup()

    def test_save_and_round_trip_with_the_file(self):
        fa, fb = filelogin("a@example.com", "rtA"), filelogin("b@example.com", "rtB")
        self.path.write_bytes(fa)
        a = service.add_current(st=self.st, folder=self.folder)
        self.assertEqual(a.label, "a@example.com")      # the file's own e-mail field
        self.path.write_bytes(fb)
        b = service.add_current(st=self.st, folder=self.folder)
        self.assertEqual((a.number, b.number), (1, 2))
        self.assertTrue(service.rows(st=self.st, folder=self.folder)[1].active)
        service.switch("1", st=self.st, folder=self.folder, running=idle)
        self.assertEqual(self.path.read_bytes(), fa)
        service.switch("2", st=self.st, folder=self.folder, running=idle)
        self.assertEqual(self.path.read_bytes(), fb)
        service.switch("1", st=self.st, folder=self.folder, running=idle)
        self.assertEqual(self.path.read_bytes(), fa)
        self.assertNotIn((secret.LIVE_SERVICE, secret.LIVE_ACCOUNT), self.inner.d)      # the store never got a live item
        if os.name == "posix":
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual([p.name for p in self.path.parent.iterdir()], [self.path.name])   # no temp file left

    def test_both_forms_cross_between_store_and_file(self):
        # review r1 P0: a login saved from the keychain's go-keyring form must land in the file as plain JSON, and back
        fa = filelogin("a@example.com", "rtA")
        keyring_form = b"go-keyring-base64:" + base64.b64encode(fa)
        self.assertEqual(secret.canonical(keyring_form), fa)
        self.st.put(secret.LIVE_SERVICE, secret.LIVE_ACCOUNT, keyring_form)            # no store item: goes to the file
        self.assertEqual(self.path.read_bytes(), fa)
        self.assertEqual(self.st.get(secret.LIVE_SERVICE, secret.LIVE_ACCOUNT), fa)
        self.inner.d[(secret.LIVE_SERVICE, secret.LIVE_ACCOUNT)] = keyring_form        # a store item in agy's form: written in that form
        self.st.put(secret.LIVE_SERVICE, secret.LIVE_ACCOUNT, fa)
        self.assertEqual(self.inner.live, keyring_form)
        self.inner.d[(secret.LIVE_SERVICE, secret.LIVE_ACCOUNT)] = fa                  # a store item holding the bytes as they are (Windows): stays so
        self.st.put(secret.LIVE_SERVICE, secret.LIVE_ACCOUNT, filelogin("c@example.com", "rtC"))
        self.assertEqual(self.inner.live, filelogin("c@example.com", "rtC"))
        self.st.put("cswaps-agy", "slot", fa)                                           # slots: raw bytes with a non-macOS store (Windows)
        self.assertEqual(self.inner.d[("cswaps-agy", "slot")], fa)
        self.assertEqual(self.st.get("cswaps-agy", "slot"), fa)

        class FakeMac(secret.MacStore):
            def __init__(self):
                self.d = {}

            def get(self, s, a):
                return self.d.get((s, a))

            def put(self, s, a, v):
                self.d[(s, a)] = v
        m = FakeMac()
        secret.LiveFileFallback(m, self.path).put("cswaps-agy", "slot", fa)             # macOS: the plain-character form
        self.assertEqual(m.d[("cswaps-agy", "slot")], keyring_form)

    def test_switch_from_a_store_saved_slot_into_the_file(self):
        fa, fb = filelogin("a@example.com", "rtA"), filelogin("b@example.com", "rtB")
        self.inner.d[("cswaps-agy", "old")] = b"go-keyring-base64:" + base64.b64encode(fa)      # a slot made when the login lived in the store
        self.folder.mkdir()
        (self.folder / "slots.json").write_text(json.dumps({"slots": [{"id": "old", "who": [identity.who(fa).keys[0]], "label": "a@example.com", "added_at": 1}]}), encoding="utf-8")
        self.path.write_bytes(fb)
        service.add_current(st=self.st, folder=self.folder)
        service.switch("1", st=self.st, folder=self.folder, running=idle)
        self.assertEqual(json.loads(self.path.read_text())["id_token_email"], "a@example.com")       # valid JSON, not the keyring form

    def test_a_failed_replace_leaves_no_temp_file(self):
        self.path.write_bytes(filelogin("a@example.com", "rtA"))
        with mock.patch("claude_swap.agy.secret.replace_with_retry", side_effect=OSError("locked")):
            with self.assertRaises(secret.SecretError):
                self.st.put(secret.LIVE_SERVICE, secret.LIVE_ACCOUNT, filelogin("b@example.com", "rtB"))
        self.assertEqual([p.name for p in self.path.parent.iterdir()], [self.path.name])

    def test_a_large_login_still_fits_the_store_line(self):
        big = json.dumps({"token": {"refresh_token": "r" * 1500, "access_token": "a" * 800}}).encode()      # ~2.3 KB
        seen = []

        class R:
            returncode = 0
            stdout = b""
        secret.MacStore(run=lambda argv, **kw: (seen.append(kw.get("input")), R())[1]).put("s", "a", secret._as_store_form(big))
        self.assertIn(b' -w "go-keyring-base64:', seen[0])                               # plain characters, no hex doubling

    def test_a_store_item_wins_and_is_written_in_place(self):
        self.path.write_bytes(filelogin("f@example.com", "rtF"))
        self.inner.d[(secret.LIVE_SERVICE, secret.LIVE_ACCOUNT)] = A1
        self.assertEqual(self.st.get(secret.LIVE_SERVICE, secret.LIVE_ACCOUNT), A1)
        self.st.put(secret.LIVE_SERVICE, secret.LIVE_ACCOUNT, B1)
        self.assertEqual(secret.canonical(self.inner.live), B1)
        self.assertEqual(self.path.read_bytes(), filelogin("f@example.com", "rtF"))      # the file was not touched

    def test_no_item_and_no_file_is_no_login(self):
        self.assertIsNone(self.st.get(secret.LIVE_SERVICE, secret.LIVE_ACCOUNT))
        with self.assertRaises(service.AgyError):
            service.add_current(st=self.st, folder=self.folder)
        self.st.put("cswaps-agy", "x", b"v")             # stored copies always go to the store
        self.assertEqual(self.inner.d[("cswaps-agy", "x")], b"v")
        self.assertFalse(self.path.exists())

    def test_unwritable_file_fails_clean_and_old_login_stays(self):
        fa, fb = filelogin("a@example.com", "rtA"), filelogin("b@example.com", "rtB")
        self.path.write_bytes(fa)
        service.add_current(st=self.st, folder=self.folder)
        self.path.write_bytes(fb)
        service.add_current(st=self.st, folder=self.folder)
        with mock.patch("claude_swap.agy.secret.replace_with_retry", side_effect=OSError("denied")):
            with self.assertRaises(service.AgyError):
                service.switch("1", st=self.st, folder=self.folder, running=idle)
        self.assertEqual(self.path.read_bytes(), fb)


class MacStoreTest(unittest.TestCase):
    def test_write_goes_through_stdin_never_argv(self):
        seen = []

        class R:
            returncode = 0
            stdout = b""

        def run(argv, **kw):
            seen.append((argv, kw.get("input")))
            return R()
        secret.MacStore(run=run).put("cswaps-agy", "abc", b'{"SECRET": 1}')
        argv, inp = seen[0]
        self.assertEqual(argv, ["/usr/bin/security", "-i"])
        self.assertNotIn("SECRET", " ".join(argv))
        self.assertIn(b'{"SECRET": 1}'.hex().encode(), inp)

    def test_plain_value_goes_as_w_on_stdin(self):
        seen = []

        class R:
            returncode = 0
            stdout = b""
        secret.MacStore(run=lambda argv, **kw: (seen.append((argv, kw.get("input"))), R())[1]).put("s", "a", b"go-keyring-base64:" + b"QUJD" * 700)
        argv, inp = seen[0]
        self.assertEqual(argv, ["/usr/bin/security", "-i"])
        self.assertIn(b' -w "go-keyring-base64:QUJD', inp)

    def test_too_long_is_refused_not_put_in_argv(self):
        called = []
        with self.assertRaises(secret.SecretError):
            secret.MacStore(run=lambda *a, **k: called.append(a)).put("s", "a", b"!" * 3000)
        self.assertEqual(called, [])

    def test_hex_output_of_binary_is_refused(self):
        class R:
            returncode = 0
            stdout = (bytes(range(0, 40)).hex() + "\n").encode()
        with self.assertRaises(secret.SecretError):
            secret.MacStore(run=lambda *a, **k: R()).get("s", "a")


if __name__ == "__main__":
    unittest.main()
