"""Tests for the opt-in agent (`desktop serve` and `--via-agent`).

Each security property has a test that fails when the check is removed; the
README records how that was proven. Sockets here are real AF_UNIX sockets in a
private directory (the server runs in a thread with a fake runner), and the
checks that depend on other users or other operating systems use fakes."""

import contextlib
import io
import json
import os
import signal
import pathlib
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from atlas_desktop import agent  # noqa: E402

POSIX = not agent.IS_WINDOWS
SECRET = "SECRET-TYPED-TEXT-91f3"
agent.ACCEPT_POLL = 0.05  # wake fast so each test stops its server quickly


def fake_stat(mode, uid):
    return types.SimpleNamespace(st_mode=mode, st_uid=uid)


class StatProblemTests(unittest.TestCase):
    def test_owner_only_directory_is_fine(self):
        self.assertIsNone(agent.stat_problem(fake_stat(stat.S_IFDIR | 0o700, 501), 501))

    def test_symlink_is_refused(self):
        self.assertIn("symlink", agent.stat_problem(fake_stat(stat.S_IFLNK | 0o777, 501), 501))

    def test_foreign_owner_is_refused(self):
        self.assertIn("uid 0", agent.stat_problem(fake_stat(stat.S_IFDIR | 0o700, 0), 501))

    def test_group_or_other_bits_are_refused(self):
        for bits in (0o750, 0o705, 0o770, 0o755, 0o777, 0o701):
            msg = agent.stat_problem(fake_stat(stat.S_IFDIR | bits, 501), 501)
            self.assertIn("loose permissions", msg, oct(bits))

    def test_not_a_directory(self):
        self.assertIn("not a directory", agent.stat_problem(fake_stat(stat.S_IFREG | 0o600, 501), 501))


@unittest.skipUnless(POSIX, "POSIX permission checks")
class PosixDirTests(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="ad-", dir="/tmp")
        self.addCleanup(shutil.rmtree, self.base, True)

    def test_creates_the_directory_0700(self):
        d = os.path.join(self.base, "agent")
        agent.prepare_dir_posix(d)
        self.assertEqual(stat.S_IMODE(os.lstat(d).st_mode), 0o700)

    def test_refuses_a_loose_existing_directory(self):
        d = os.path.join(self.base, "agent")
        os.mkdir(d)
        os.chmod(d, 0o755)
        with self.assertRaises(agent.AgentError) as cm:
            agent.prepare_dir_posix(d)
        self.assertEqual(cm.exception.reason, "unsafe_dir")
        self.assertIn("loose", cm.exception.message)

    def test_refuses_a_symlinked_directory(self):
        real = os.path.join(self.base, "real")
        os.mkdir(real, 0o700)
        link = os.path.join(self.base, "agent")
        os.symlink(real, link)
        with self.assertRaises(agent.AgentError) as cm:
            agent.prepare_dir_posix(link)
        self.assertIn("symlink", cm.exception.message)

    def test_refuses_a_directory_owned_by_someone_else(self):
        d = os.path.join(self.base, "agent")
        os.mkdir(d, 0o700)
        with self.assertRaises(agent.AgentError) as cm:
            agent.prepare_dir_posix(d, uid=os.getuid() + 1)
        self.assertIn("not you", cm.exception.message)

    def test_client_check_refuses_a_loose_directory_too(self):
        d = os.path.join(self.base, "agent")
        os.mkdir(d)
        os.chmod(d, 0o777)
        with self.assertRaises(agent.AgentError) as cm:
            agent.check_dir_posix(d)
        self.assertEqual(cm.exception.reason, "unsafe_dir")

    def test_agent_start_refuses_before_creating_anything_in_a_loose_dir(self):
        d = os.path.join(self.base, "agent")
        os.mkdir(d)
        os.chmod(d, 0o770)
        a = agent.Agent(d, lambda argv: (0, "", ""))
        with self.assertRaises(agent.AgentError):
            a.start()
        self.assertEqual(os.listdir(d), [])


class SddlTests(unittest.TestCase):
    SID = "S-1-5-21-1-2-3-1001"

    def test_owner_only_protected_acl_passes(self):
        self.assertEqual([], agent.acl_violations("D:PAI(A;OICI;FA;;;%s)" % self.SID, self.SID))

    def test_inherited_acl_is_refused(self):
        bad = agent.acl_violations("D:AI(A;OICI;FA;;;%s)" % self.SID, self.SID)
        self.assertTrue(any("inherits" in b for b in bad))

    def test_extra_principal_is_refused(self):
        sddl = "D:PAI(A;OICI;FA;;;%s)(A;OICI;FA;;;BA)(A;OICI;FRFX;;;WD)" % self.SID
        bad = agent.acl_violations(sddl, self.SID)
        self.assertTrue(any("BA" in b for b in bad))
        self.assertTrue(any("WD" in b for b in bad))

    def test_someone_elses_only_entry_is_refused(self):
        self.assertTrue(agent.acl_violations("D:PAI(A;OICI;FA;;;S-1-5-21-9-9-9-500)", self.SID))

    def test_deny_entry_is_refused(self):
        sddl = "D:PAI(D;OICI;FA;;;WD)(A;OICI;FA;;;%s)" % self.SID
        self.assertTrue(any("non-allow" in b for b in agent.acl_violations(sddl, self.SID)))

    def test_missing_or_empty_dacl_is_refused(self):
        self.assertTrue(agent.acl_violations("", self.SID))
        self.assertTrue(agent.acl_violations("D:P", self.SID))

    def test_owner_and_group_sections_do_not_confuse_the_parser(self):
        sddl = "O:%sG:DUD:PAI(A;OICI;FA;;;%s)S:AI" % (self.SID, self.SID)
        self.assertEqual([], agent.acl_violations(sddl, self.SID))


class WindowsAclCommandTests(unittest.TestCase):
    def test_lock_uses_an_argv_list_with_inheritance_removed_and_the_sid(self):
        calls = []

        def run(argv, **kw):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        agent.lock_dir_windows("C:\\x\\agent", "S-1-5-21-1", run)
        argv = calls[0]
        self.assertIsInstance(argv, list)
        self.assertTrue(argv[0].lower().endswith("system32\\icacls.exe"), argv[0])
        self.assertIn("/inheritance:r", argv)
        self.assertIn("*S-1-5-21-1:(OI)(CI)F", argv)

    def test_every_windows_helper_is_an_absolute_system32_path(self):
        import ntpath
        calls = []

        def run(argv, **kw):
            calls.append(argv)
            if "whoami.exe" in argv[0].lower():
                return subprocess.CompletedProcess(argv, 0, stdout='"h\\u","S-1-5-21-1"\n', stderr="")
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        with mock.patch.dict(os.environ, {"SystemRoot": "D:\\Win"}):
            agent.current_sid(run)
            agent.lock_dir_windows("C:\\x", "S-1-5-21-1", run)
            try:
                agent.read_dir_sddl("C:\\x", run)
            except Exception:
                pass  # no file written by the fake; only the argv matters
        self.assertEqual(3, len(calls))
        for argv in calls:
            self.assertTrue(ntpath.isabs(argv[0]), argv[0])
            self.assertTrue(argv[0].startswith("D:\\Win\\System32\\"), argv[0])
        self.assertEqual(["whoami.exe", "icacls.exe", "icacls.exe"], [ntpath.basename(a[0]) for a in calls])

    def test_system32_falls_back_to_c_windows(self):
        self.assertEqual("C:\\Windows\\System32\\icacls.exe", agent.system32_exe("icacls.exe", {}))

    def test_lock_failure_is_an_error(self):
        run = lambda argv, **kw: subprocess.CompletedProcess(argv, 5, stdout="denied", stderr="")
        with self.assertRaises(agent.AgentError):
            agent.lock_dir_windows("C:\\x", "S-1-5-21-1", run)

    def test_sid_parse(self):
        run = lambda argv, **kw: subprocess.CompletedProcess(
            argv, 0, stdout='"host\\\\user","S-1-5-21-5-6-7-1001"\n', stderr="")
        self.assertEqual(agent.current_sid(run), "S-1-5-21-5-6-7-1001")

    def test_verify_refuses_a_loose_acl_using_the_saved_sddl(self):
        with mock.patch.object(agent, "read_dir_sddl", return_value="D:AI(A;OICI;FA;;;WD)"), \
                mock.patch.object(agent, "_is_reparse", return_value=False):
            with self.assertRaises(agent.AgentError) as cm:
                agent.verify_dir_windows("C:\\x", sid="S-1-5-21-1", owner_fn=lambda p: "S-1-5-21-1")
        self.assertEqual(cm.exception.reason, "unsafe_dir")
        self.assertIn("ACL", cm.exception.message)

    def test_verify_refuses_a_junction(self):
        with mock.patch.object(agent, "_is_reparse", return_value=True):
            with self.assertRaises(agent.AgentError) as cm:
                agent.verify_dir_windows("C:\\x", sid="S-1-5-21-1")
        self.assertIn("junction", cm.exception.message)


class WindowsOwnerTests(unittest.TestCase):
    ME = "S-1-5-21-1-2-3-1001"
    GOOD_SDDL = "D:PAI(A;OICI;FA;;;S-1-5-21-1-2-3-1001)"

    def verify(self, owner, admin=False):
        with mock.patch.object(agent, "read_dir_sddl", return_value=self.GOOD_SDDL), \
                mock.patch.object(agent, "_is_reparse", return_value=False):
            agent.verify_dir_windows("C:\\x", sid=self.ME, owner_fn=lambda p: owner,
                                     admin_fn=lambda: admin)

    def test_directory_owned_by_me_with_a_clean_acl_passes(self):
        self.verify(self.ME)

    def test_directory_owned_by_another_user_is_refused_even_with_a_clean_acl(self):
        with self.assertRaises(agent.AgentError) as cm:
            self.verify("S-1-5-21-1-2-3-1002")
        self.assertEqual(cm.exception.reason, "unsafe_dir")
        self.assertIn("S-1-5-21-1-2-3-1002", cm.exception.message)

    def test_administrators_owner_is_refused_for_a_non_admin_token(self):
        with self.assertRaises(agent.AgentError):
            self.verify(agent.ADMINS_SID, admin=False)

    def test_administrators_owner_is_accepted_for_an_admin_token(self):
        self.verify(agent.ADMINS_SID, admin=True)

    def test_admin_token_does_not_excuse_some_other_owner(self):
        with self.assertRaises(agent.AgentError):
            self.verify("S-1-5-18", admin=True)  # SYSTEM

    def test_owner_problem_is_strict_about_who_the_admin_token_excuses(self):
        me = self.ME
        self.assertIsNone(agent.owner_problem(me, me, False))
        self.assertIsNone(agent.owner_problem(agent.ADMINS_SID, me, True))
        self.assertIsNotNone(agent.owner_problem(agent.ADMINS_SID, me, False))
        self.assertIsNotNone(agent.owner_problem("S-1-5-18", me, True))
        self.assertIsNotNone(agent.owner_problem("S-1-5-21-9", me, True))

    def test_admin_check_is_only_consulted_for_the_administrators_owner(self):
        def never():
            raise AssertionError("must not be asked")
        with mock.patch.object(agent, "read_dir_sddl", return_value=self.GOOD_SDDL), \
                mock.patch.object(agent, "_is_reparse", return_value=False):
            agent.verify_dir_windows("C:\\x", sid=self.ME, owner_fn=lambda p: self.ME, admin_fn=never)

    def test_owner_is_checked_before_the_acl(self):
        with mock.patch.object(agent, "read_dir_sddl", side_effect=AssertionError("acl read first")), \
                mock.patch.object(agent, "_is_reparse", return_value=False):
            with self.assertRaises(agent.AgentError):
                agent.verify_dir_windows("C:\\x", sid=self.ME, owner_fn=lambda p: "S-1-5-21-9", admin_fn=lambda: False)

    def test_check_dir_enforces_the_owner_for_the_client_too(self):
        with mock.patch.object(agent, "IS_WINDOWS", True), \
                mock.patch.object(agent.os.path, "lexists", return_value=True), \
                mock.patch.object(agent, "current_sid", return_value=self.ME), \
                mock.patch.object(agent, "owner_sid", return_value="S-1-5-21-9"), \
                mock.patch.object(agent, "_is_reparse", return_value=False), \
                mock.patch.object(agent, "read_dir_sddl", return_value=self.GOOD_SDDL):
            with self.assertRaises(agent.AgentError) as cm:
                agent.check_dir("C:\\x")
        self.assertEqual(cm.exception.reason, "unsafe_dir")

    def test_prepare_dir_enforces_the_owner_for_the_server(self):
        with mock.patch.object(agent, "IS_WINDOWS", True), \
                mock.patch.object(agent.os.path, "lexists", return_value=True), \
                mock.patch.object(agent, "current_sid", return_value=self.ME), \
                mock.patch.object(agent, "owner_sid", return_value="S-1-5-21-9"), \
                mock.patch.object(agent, "_is_reparse", return_value=False), \
                mock.patch.object(agent, "read_dir_sddl", return_value=self.GOOD_SDDL):
            with self.assertRaises(agent.AgentError):
                agent.prepare_dir("C:\\x")

    def test_token_file_owner_is_enforced_on_windows(self):
        d = tempfile.mkdtemp(prefix="ad-")
        self.addCleanup(shutil.rmtree, d, True)
        with open(agent.token_path(d), "wb") as f:
            f.write(b"a" * 64)
        with mock.patch.object(agent, "IS_WINDOWS", True), \
                mock.patch.object(agent, "current_sid", return_value=self.ME), \
                mock.patch.object(agent, "owner_sid", return_value="S-1-5-21-9"):
            with self.assertRaises(agent.AgentError) as cm:
                agent.read_token(d)
        self.assertEqual(cm.exception.reason, "unsafe_dir")
        with mock.patch.object(agent, "IS_WINDOWS", True), \
                mock.patch.object(agent, "current_sid", return_value=self.ME), \
                mock.patch.object(agent, "owner_sid", return_value=self.ME), \
                mock.patch.object(agent.os, "getuid", create=True, return_value=os.getuid() if POSIX else 0):
            self.assertEqual(agent.read_token(d), "a" * 64)


@unittest.skipUnless(POSIX, "peer credentials are POSIX only")
class PeerCredTests(unittest.TestCase):
    def test_kernel_reports_my_own_uid_on_a_socketpair_connection(self):
        base = tempfile.mkdtemp(prefix="ad-", dir="/tmp")
        self.addCleanup(shutil.rmtree, base, True)
        path = os.path.join(base, "s")
        srv = agent.unix_socket()
        agent.unix_bind(srv, path)
        srv.listen(1)
        cli = agent.unix_socket()
        agent.unix_connect(cli, path)
        conn = agent.unix_accept(srv)
        self.addCleanup(lambda: [s.close() for s in (srv, cli, conn)])
        self.assertEqual(agent.peer_uid(conn), os.getuid())
        self.assertEqual(agent.peer_uid(cli), os.getuid())


class Harness(object):
    """A live agent in a thread, with a fake runner that records its argv."""

    def __init__(self, test, runner=None, idle=60, peer_uid_fn=None, clock=None):
        self.base = tempfile.mkdtemp(prefix="ad-")
        test.addCleanup(shutil.rmtree, self.base, True)
        self.dir = os.path.join(self.base, "agent")
        self.calls = []

        def default_runner(argv):
            self.calls.append(argv)
            return 0, json.dumps({"ran": argv[0]}) + "\n", ""
        kw = {}
        if clock:
            kw["clock"] = clock
        self.agent = agent.Agent(self.dir, runner or default_runner, idle=idle,
                                 peer_uid_fn=peer_uid_fn, **kw)
        if peer_uid_fn is None and not POSIX:
            self.agent.peer_uid_fn = None
        self.agent.start()
        self.token = agent.read_token(self.dir)
        self.thread = threading.Thread(target=self.agent.serve_forever, daemon=True)
        self.thread.start()
        test.addCleanup(self.close)

    def close(self):
        self.agent.stop_event.set()
        self.thread.join(5)

    def raw(self, payload, read=True, timeout=5):
        s = agent.unix_socket()
        agent.unix_connect(s, agent.sock_path(self.dir))
        s.settimeout(timeout)
        try:
            if payload:
                try:
                    s.sendall(payload)
                except (BrokenPipeError, ConnectionResetError):
                    pass  # the server refused and hung up while we were still sending
            if not read:
                return None
            buf = b""
            while b"\n" not in buf:
                try:
                    chunk = s.recv(65536)
                except ConnectionResetError:
                    break
                if not chunk:
                    break
                buf += chunk
            return json.loads(buf.decode()) if buf else None
        finally:
            s.close()
            time.sleep(0.05)  # the server logs just after it replies

    def req(self, obj, token="__real__"):
        o = dict(obj)
        if token == "__real__":
            o["token"] = self.token
        elif token is not None:
            o["token"] = token
        return self.raw((json.dumps(o) + "\n").encode())


class ServerTests(unittest.TestCase):
    def test_runs_an_allowed_command_with_argv_as_a_list(self):
        h = Harness(self)
        r = h.req({"op": "run", "argv": ["type", "--text", "a b; $(x) `y`"]})
        self.assertTrue(r["ok"])
        self.assertEqual(r["exit"], 0)
        self.assertEqual(h.calls, [["type", "--text", "a b; $(x) `y`"]])
        self.assertIsInstance(h.calls[0], list)

    def test_exit_code_and_both_streams_are_returned(self):
        h = Harness(self, runner=lambda argv: (3, "out\n", "err\n"))
        r = h.req({"argv": ["windows"]})
        self.assertEqual((r["exit"], r["stdout"], r["stderr"]), (3, "out\n", "err\n"))

    def test_wrong_token_is_refused_and_nothing_runs(self):
        h = Harness(self)
        r = h.req({"argv": ["list-apps"]}, token="0" * 64)
        self.assertFalse(r["ok"])
        self.assertEqual(r["reason"], "bad_token")
        self.assertEqual(h.calls, [])

    def test_missing_or_non_string_token_is_refused(self):
        h = Harness(self)
        for tok in (None, 12345, ["x"], ""):
            r = h.raw((json.dumps({"argv": ["list-apps"], "token": tok}) + "\n").encode()) if tok is not None \
                else h.req({"argv": ["list-apps"]}, token=None)
            self.assertEqual(r["reason"], "bad_token", tok)
        self.assertEqual(h.calls, [])

    def test_token_is_compared_with_hmac_compare_digest(self):
        h = Harness(self)
        with mock.patch.object(agent.hmac, "compare_digest", wraps=agent.hmac.compare_digest) as cd:
            h.req({"argv": ["list-apps"]})
        self.assertTrue(cd.called)

    def test_lone_surrogate_token_is_refused_and_the_agent_keeps_serving(self):
        h = Harness(self)
        r = h.raw(b'{"token":"\\ud800","op":"ping"}\n')
        self.assertEqual(r["reason"], "bad_token")
        self.assertTrue(h.thread.is_alive())
        self.assertTrue(h.req({"op": "ping"})["ok"])

    def test_deeply_nested_json_is_refused_and_the_agent_keeps_serving(self):
        h = Harness(self)
        r = h.raw(b"[" * 60000 + b"\n")
        self.assertEqual(r["reason"], "bad_request")
        self.assertTrue(h.thread.is_alive())
        self.assertTrue(h.req({"op": "ping"})["ok"])

    def test_non_ascii_or_wrong_length_tokens_are_refused(self):
        for bad in ("\u00e9" * 64, "a" * 63, "a" * 65, "", "\ud800" * 64):
            self.assertFalse(agent.token_matches(bad, "a" * 64))
        self.assertTrue(agent.token_matches("a" * 64, "a" * 64))

    def test_an_unexpected_handler_exception_does_not_end_the_agent(self):
        h = Harness(self)
        real = h.agent._authenticate
        calls = []

        def boom(conn):
            if not calls:
                calls.append(1)
                raise RuntimeError("synthetic")
            return real(conn)
        h.agent._authenticate = boom
        h.raw(b"x\n", read=False)
        time.sleep(0.3)
        self.assertTrue(h.thread.is_alive())
        self.assertTrue(h.req({"op": "ping"})["ok"])
        self.assertIn("handler_error error=RuntimeError", pathlib.Path(agent.log_path(h.dir)).read_text())

    def test_a_token_that_is_only_a_prefix_of_the_real_one_is_refused(self):
        h = Harness(self)
        self.assertEqual(h.req({"argv": ["list-apps"]}, token=h.token[:-1])["reason"], "bad_token")
        self.assertEqual(h.req({"argv": ["list-apps"]}, token=h.token + "0")["reason"], "bad_token")

    def test_commands_off_the_allowlist_are_refused_after_auth(self):
        h = Harness(self)
        for argv in (["serve"], ["setup", "--apply"], ["rm", "-rf", "/"], ["--via-agent", "list-apps"],
                     ["list-apps ; id"], [""], ["LIST-APPS"]):
            r = h.req({"argv": argv})
            self.assertEqual(r["reason"], "not_allowed", argv)
        self.assertEqual(h.calls, [])

    def test_allowlist_does_not_leak_to_unauthenticated_callers(self):
        h = Harness(self)
        r = h.req({"argv": ["serve"]}, token="1" * 64)
        self.assertEqual(r["reason"], "bad_token")

    def test_malformed_argv_is_refused(self):
        h = Harness(self)
        for argv in ("list-apps", [], [1], ["list-apps", None], ["type", "a\x00b"], ["find"] * 65, None):
            r = h.req({"argv": argv})
            self.assertEqual(r["reason"], "bad_request", argv)
        self.assertEqual(h.calls, [])

    def test_unknown_op_and_non_object_requests(self):
        h = Harness(self)
        self.assertEqual(h.req({"op": "exec", "argv": ["list-apps"]})["reason"], "bad_request")
        self.assertEqual(h.raw(b'["list-apps"]\n')["reason"], "bad_token")
        self.assertEqual(h.raw(b"not json\n")["reason"], "bad_request")

    def test_oversized_request_is_refused(self):
        h = Harness(self)
        big = json.dumps({"token": h.token, "argv": ["type", "--text", "A" * (agent.MAX_REQUEST + 10)]})
        r = h.raw((big + "\n").encode())
        self.assertEqual(r["reason"], "request_too_large")
        self.assertEqual(h.calls, [])

    def test_oversized_request_without_a_newline_is_refused(self):
        h = Harness(self)
        r = h.raw(b"A" * (agent.MAX_REQUEST * 2))
        if r is not None:  # a reset can eat the reply; the log line is the ground truth
            self.assertEqual(r["reason"], "request_too_large")
        time.sleep(0.3)
        self.assertIn("reason=request_too_large", pathlib.Path(agent.log_path(h.dir)).read_text())
        self.assertEqual(h.calls, [])

    def test_request_just_under_the_cap_is_accepted(self):
        h = Harness(self)
        room = agent.MAX_REQUEST - len(json.dumps({"token": h.token, "argv": ["type", "--text", ""]})) - 8
        r = h.req({"argv": ["type", "--text", "A" * room]})
        self.assertTrue(r["ok"])

    def test_a_silent_client_times_out_and_the_server_keeps_serving(self):
        h = Harness(self)
        with mock.patch.object(agent, "READ_TIMEOUT", 0.4):
            t0 = time.time()
            r = h.raw(b"", timeout=5)
            self.assertLess(time.time() - t0, 3)
        self.assertEqual(r["reason"], "read_timeout")
        self.assertTrue(h.req({"argv": ["list-apps"]})["ok"])

    def test_a_trickling_client_cannot_extend_the_deadline(self):
        h = Harness(self)
        s = agent.unix_socket()
        s.settimeout(5)
        with mock.patch.object(agent, "READ_TIMEOUT", 0.6):
            agent.unix_connect(s, agent.sock_path(h.dir))
            t0 = time.time()
            try:
                for _ in range(20):
                    s.sendall(b" ")
                    time.sleep(0.15)
            except OSError:
                pass
            try:
                buf = s.recv(4096)
            except ConnectionResetError:  # the server hung up on us: Windows reports a reset
                buf = b""
        s.close()
        self.assertLess(time.time() - t0, 3)
        for _ in range(40):  # the connection thread logs just after it replies
            text = pathlib.Path(agent.log_path(h.dir)).read_text() if os.path.exists(agent.log_path(h.dir)) else ""
            if "reason=read_timeout" in text:
                break
            time.sleep(0.1)
        self.assertIn("reason=read_timeout", text)

    def test_runner_crash_is_reported_without_a_traceback(self):
        def boom(argv):
            raise RuntimeError("secret detail at /home/x")
        h = Harness(self, runner=boom)
        r = h.req({"argv": ["list-apps"]})
        self.assertEqual(r["reason"], "command_failed")
        self.assertNotIn("secret detail", json.dumps(r))
        self.assertTrue(h.req({"op": "ping"})["ok"])

    def test_listens_on_af_unix_only(self):
        h = Harness(self)
        self.assertEqual(h.agent.srv.family, agent.AF_UNIX)
        self.assertEqual(h.agent.srv.type, socket.SOCK_STREAM)
        source = pathlib.Path(agent.__file__).read_text()
        self.assertNotIn("AF_INET", source)

    def test_stop_op_stops_and_removes_the_files(self):
        h = Harness(self)
        self.assertTrue(h.req({"op": "stop"})["stopping"])
        h.thread.join(5)
        self.assertFalse(h.thread.is_alive())
        self.assertFalse(os.path.lexists(agent.sock_path(h.dir)))
        self.assertFalse(os.path.lexists(agent.token_path(h.dir)))

    def test_stop_needs_the_token(self):
        h = Harness(self)
        self.assertEqual(h.req({"op": "stop"}, token="0" * 64)["reason"], "bad_token")
        self.assertTrue(h.thread.is_alive())

    def test_idle_timeout_exits_and_cleans_up(self):
        now = [0.0]
        h = Harness(self, idle=60, clock=lambda: now[0])
        self.assertTrue(h.thread.is_alive())
        now[0] = 61.0
        h.thread.join(5)
        self.assertFalse(h.thread.is_alive())
        self.assertFalse(os.path.lexists(agent.sock_path(h.dir)))
        self.assertFalse(os.path.lexists(agent.token_path(h.dir)))
        self.assertIn("idle_exit", pathlib.Path(agent.log_path(h.dir)).read_text())

    def test_activity_resets_the_idle_clock(self):
        now = [0.0]
        h = Harness(self, idle=60, clock=lambda: now[0])
        now[0] = 50.0
        h.req({"op": "ping"})
        now[0] = 100.0  # 50s after the ping: still inside the window
        time.sleep(0.8)
        self.assertTrue(h.thread.is_alive())


class LogTests(unittest.TestCase):
    def test_log_has_one_line_per_request_and_never_the_typed_text(self):
        h = Harness(self)
        h.req({"argv": ["type", "--text", SECRET, "--enter"]})
        h.req({"argv": ["macro", json.dumps([{"action": "type", "text": SECRET}])]})
        h.req({"argv": ["type", "--text", SECRET]}, token="0" * 64)
        h.req({"argv": ["rm", SECRET]})
        text = pathlib.Path(agent.log_path(h.dir)).read_text()
        self.assertNotIn(SECRET, text)
        self.assertNotIn("--text", text)
        lines = [l for l in text.splitlines() if "req=run" in l or "req=refused" in l]
        self.assertEqual(len(lines), 4)
        self.assertIn("cmd=type argc=4 result=exit=0", lines[0])
        self.assertIn("reason=bad_token", lines[2])

    def test_a_refused_unknown_command_name_is_not_logged(self):
        h = Harness(self)
        h.req({"argv": ["evil-" + SECRET]})
        self.assertNotIn(SECRET, pathlib.Path(agent.log_path(h.dir)).read_text())

    def test_log_file_is_created_owner_only(self):
        if not POSIX:
            self.skipTest("POSIX mode bits")
        h = Harness(self)
        h.req({"op": "ping"})
        for _ in range(50):  # the log line is written just after the reply
            if os.path.exists(agent.log_path(h.dir)):
                break
            time.sleep(0.05)
        self.assertEqual(stat.S_IMODE(os.lstat(agent.log_path(h.dir)).st_mode), 0o600)


@unittest.skipUnless(POSIX, "peer credentials are POSIX only")
class PeerRefusalTests(unittest.TestCase):
    def test_a_connection_from_another_uid_is_refused_before_anything_is_read(self):
        h = Harness(self, peer_uid_fn=lambda conn: os.getuid() + 1)
        r = h.req({"argv": ["list-apps"]})
        self.assertEqual(r["reason"], "wrong_user")
        self.assertEqual(h.calls, [])

    def test_root_is_not_trusted_either(self):
        h = Harness(self, peer_uid_fn=lambda conn: 0)
        self.assertEqual(h.req({"argv": ["list-apps"]})["reason"], "wrong_user")

    def test_a_peer_uid_that_cannot_be_read_is_refused(self):
        def unreadable(conn):
            raise agent.AgentError("peer_unverifiable", "no")
        h = Harness(self, peer_uid_fn=unreadable)
        self.assertEqual(h.req({"argv": ["list-apps"]})["reason"], "peer_unverifiable")
        self.assertEqual(h.calls, [])

    def test_same_uid_is_accepted(self):
        h = Harness(self, peer_uid_fn=lambda conn: os.getuid())
        self.assertTrue(h.req({"argv": ["list-apps"]})["ok"])


class FilesTests(unittest.TestCase):
    def test_token_is_256_bits_of_hex_and_fresh_each_run(self):
        a = Harness(self)
        b = Harness(self)
        self.assertRegex(a.token, r"^[0-9a-f]{64}$")
        self.assertNotEqual(a.token, b.token)

    @unittest.skipUnless(POSIX, "POSIX mode bits")
    def test_token_and_socket_are_owner_only(self):
        h = Harness(self)
        self.assertEqual(stat.S_IMODE(os.lstat(agent.token_path(h.dir)).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.lstat(agent.sock_path(h.dir)).st_mode), 0o600)

    @unittest.skipUnless(POSIX, "POSIX mode bits")
    def test_read_token_refuses_loose_foreign_or_odd_token_files(self):
        h = Harness(self)
        tp = agent.token_path(h.dir)
        os.chmod(tp, 0o644)
        with self.assertRaises(agent.AgentError) as cm:
            agent.read_token(h.dir)
        self.assertEqual(cm.exception.reason, "unsafe_token")
        os.chmod(tp, 0o600)
        with mock.patch.object(agent.os, "getuid", return_value=os.getuid() + 1):
            with self.assertRaises(agent.AgentError):
                agent.read_token(h.dir)
        with open(tp, "wb") as f:
            f.write(b"short")
        with self.assertRaises(agent.AgentError):
            agent.read_token(h.dir)

    def test_token_file_is_written_atomically_and_leaves_no_temp_file(self):
        d = tempfile.mkdtemp(prefix="ad-")
        self.addCleanup(shutil.rmtree, d, True)
        t1 = agent.write_token(d)
        t2 = agent.write_token(d)  # a new run replaces the old token in one step
        self.assertNotEqual(t1, t2)
        self.assertEqual(t2, open(agent.token_path(d)).read())
        self.assertEqual([agent.TOKEN_NAME], os.listdir(d))
        if POSIX:
            self.assertEqual(0o600, stat.S_IMODE(os.lstat(agent.token_path(d)).st_mode))

    @unittest.skipUnless(POSIX, "symlinks")
    def test_a_planted_symlink_at_the_token_name_is_replaced_not_followed(self):
        d = tempfile.mkdtemp(prefix="ad-")
        self.addCleanup(shutil.rmtree, d, True)
        victim = os.path.join(d, "victim")
        with open(victim, "w") as f:
            f.write("keep")
        os.symlink(victim, agent.token_path(d))
        agent.write_token(d)
        self.assertFalse(os.path.islink(agent.token_path(d)))
        self.assertEqual("keep", open(victim).read())

    def test_a_failed_write_leaves_no_temp_file(self):
        d = tempfile.mkdtemp(prefix="ad-")
        self.addCleanup(shutil.rmtree, d, True)
        with mock.patch.object(agent.os, "replace", side_effect=OSError("no")):
            with self.assertRaises(OSError):
                agent.write_token(d)
        self.assertEqual([], os.listdir(d))


class StartupTests(unittest.TestCase):
    def make_dir(self):
        base = tempfile.mkdtemp(prefix="ad-")
        self.addCleanup(shutil.rmtree, base, True)
        return os.path.join(base, "agent")

    def test_a_live_listener_means_nothing_of_ours_is_touched(self):
        h = Harness(self)
        before = (open(agent.token_path(h.dir)).read(), os.stat(agent.log_path(h.dir)).st_size
                  if os.path.exists(agent.log_path(h.dir)) else 0)
        with self.assertRaises(agent.AgentError) as cm:
            agent.Agent(h.dir, lambda argv: (0, "", "")).start()
        self.assertEqual("already_running", cm.exception.reason)
        self.assertEqual(before[0], open(agent.token_path(h.dir)).read())
        self.assertTrue(h.req({"op": "ping"})["ok"])

    def test_bind_happens_before_the_token_is_written(self):
        d = self.make_dir()
        order = []
        real_bind, real_write = agent.unix_bind, agent.write_token
        with mock.patch.object(agent, "unix_bind", lambda s, p: order.append("bind") or real_bind(s, p)), \
                mock.patch.object(agent, "write_token", lambda dd: order.append("token") or real_write(dd)):
            a = agent.Agent(d, lambda argv: (0, "", ""))
            a.start()
            self.addCleanup(a.cleanup)
        self.assertEqual(["bind", "token"], order)

    def test_a_failure_after_the_bind_removes_what_was_made(self):
        d = self.make_dir()
        a = agent.Agent(d, lambda argv: (0, "", ""))
        with mock.patch.object(agent, "write_token", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                a.start()
        self.assertFalse(os.path.lexists(agent.sock_path(d)))
        self.assertFalse(os.path.lexists(agent.token_path(d)))

    @unittest.skipUnless(POSIX, "mode bits")
    def test_the_log_is_not_touched_in_a_directory_that_failed_verification(self):
        d = self.make_dir()
        os.mkdir(d)
        os.chmod(d, 0o770)
        with open(agent.log_path(d), "wb") as f:
            f.write(b"x" * (agent.MAX_LOG_BYTES + 10))
        with self.assertRaises(agent.AgentError):
            agent.Agent(d, lambda argv: (0, "", "")).start()
        self.assertEqual(sorted(["agent.log"]), sorted(os.listdir(d)))  # no rotated agent.log.1

    def test_an_overlong_socket_path_is_its_own_error(self):
        d = os.path.join(self.make_dir(), "d" * 120)
        with self.assertRaises(agent.AgentError) as cm:
            agent.Agent(d, lambda argv: (0, "", "")).start()
        self.assertEqual("path_too_long", cm.exception.reason)
        self.assertIn("shorter", cm.exception.message)

    def test_a_bind_failure_with_nothing_in_the_way_is_not_already_running(self):
        d = self.make_dir()
        with mock.patch.object(agent, "unix_bind", side_effect=OSError("boom")):
            with self.assertRaises(agent.AgentError) as cm:
                agent.Agent(d, lambda argv: (0, "", "")).start()
        self.assertEqual("bind_failed", cm.exception.reason)


@unittest.skipUnless(POSIX, "POSIX mode bits")
class OverrideDirTests(unittest.TestCase):
    def tree(self, mode):
        base = tempfile.mkdtemp(prefix="ad-")
        self.addCleanup(shutil.rmtree, base, True)
        parent = os.path.join(base, "p")
        os.mkdir(parent)
        os.chmod(parent, mode)
        os.chmod(base, 0o700)
        return os.path.join(parent, "agent")

    def test_a_group_or_world_writable_ancestor_is_refused(self):
        for mode in (0o777, 0o775, 0o720):
            self.assertIn("writable by group or other", agent.ancestor_problem(self.tree(mode)))

    def test_sticky_or_private_ancestors_are_fine(self):
        self.assertIsNone(agent.ancestor_problem(self.tree(0o700)))
        self.assertIsNone(agent.ancestor_problem(self.tree(0o755)))
        self.assertIsNone(agent.ancestor_problem(self.tree(0o1777)))

    def test_a_symlinked_ancestor_is_judged_by_where_it_points(self):
        loose = os.path.dirname(self.tree(0o777))
        base = tempfile.mkdtemp(prefix="ad-")
        self.addCleanup(shutil.rmtree, base, True)
        link = os.path.join(base, "link")
        os.symlink(loose, link)
        self.assertIn("writable by group or other", agent.ancestor_problem(os.path.join(link, "agent")))

    def test_serve_and_client_refuse_an_unsafe_override_but_not_an_explicit_directory(self):
        d = self.tree(0o777)
        with mock.patch.dict(os.environ, {"ATLAS_DESKTOP_AGENT_DIR": d}):
            with self.assertRaises(agent.AgentError) as cm:
                agent.serve(lambda a: (0, "", ""), privileged=False, install_signals=False,
                            agent_factory=lambda *a, **k: self.fail("the agent must not be built"))
            self.assertEqual("unsafe_dir", cm.exception.reason)
            with self.assertRaises(agent.AgentError) as cm:
                agent.ping()
            self.assertEqual("unsafe_dir", cm.exception.reason)
        self.assertFalse(os.path.exists(d))
        agent.check_override_dir(d)  # no env override: nothing is checked

    def test_the_default_location_is_not_subject_to_the_check(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ATLAS_DESKTOP_AGENT_DIR", None)
            agent.check_override_dir(None)


def spin(argv):
    """A runner that never finishes on its own, in short steps like the real commands."""
    while True:
        time.sleep(0.01)


class WedgeTests(unittest.TestCase):
    def test_stop_op_interrupts_a_running_command_and_the_agent_exits(self):
        h = Harness(self, runner=spin)
        out = {}
        t = threading.Thread(target=lambda: out.update(h.req({"argv": ["wait"]}) or {}), daemon=True)
        t.start()
        time.sleep(0.4)
        self.assertTrue(h.agent.busy)
        self.assertTrue(h.req({"op": "stop"})["stopping"])
        t.join(5)
        self.assertEqual("interrupted", out.get("reason"))
        h.thread.join(5)
        self.assertFalse(h.thread.is_alive())

    def test_signal_from_another_thread_interrupts_the_running_command(self):
        h = Harness(self, runner=spin)
        out = {}
        t = threading.Thread(target=lambda: out.update(h.req({"argv": ["wait"]}) or {}), daemon=True)
        t.start()
        time.sleep(0.4)
        h.agent.handle_signal(15, None)
        t.join(5)
        self.assertEqual("interrupted", out.get("reason"))
        h.thread.join(5)
        self.assertFalse(h.thread.is_alive())

    def test_signal_on_the_runner_thread_raises_keyboardinterrupt(self):
        a = agent.Agent(tempfile.mkdtemp(prefix="ad-"), lambda argv: (0, "", ""))
        a._busy_thread = threading.get_ident()
        with self.assertRaises(KeyboardInterrupt):
            a.handle_signal(2, None)
        self.assertTrue(a.stop_event.is_set())

    def test_signal_while_idle_only_sets_the_event(self):
        a = agent.Agent(tempfile.mkdtemp(prefix="ad-"), lambda argv: (0, "", ""))
        a.handle_signal(15, None)
        self.assertTrue(a.stop_event.is_set())

    def test_one_command_is_cut_off_after_the_hard_limit_and_the_agent_keeps_serving(self):
        h = Harness(self, runner=lambda argv: spin(argv) if argv[0] == "wait" else (0, "{}", ""))
        with mock.patch.object(agent, "MAX_COMMAND_SECONDS", 0.3):
            r = h.req({"argv": ["wait"]})
        self.assertEqual("interrupted", r["reason"])
        self.assertTrue(h.req({"argv": ["list-apps"]})["ok"])

    def test_stale_timer_from_job_one_cannot_interrupt_job_two(self):
        timers = []
        real_timer = agent.threading.Timer

        class CapturingTimer(object):
            def __init__(self, interval, fn):
                self.fn = fn
                self.daemon = True
                self.cancelled = False
                timers.append(self)

            def start(self):
                pass

            def cancel(self):
                self.cancelled = True

        with mock.patch.object(agent.threading, "Timer", CapturingTimer):
            h = Harness(self, runner=lambda argv: (0, "{}", ""))
            self.assertTrue(h.req({"argv": ["list-apps"]})["ok"])
            self.assertTrue(timers[0].cancelled)
            started = threading.Event()
            release = threading.Event()

            def gated(argv):
                started.set()
                release.wait(2)
                return (0, "{}", "")

            h.agent.runner = gated
            out = {}
            t = threading.Thread(target=lambda: out.update(h.req({"argv": ["wait"]}) or {}), daemon=True)
            t.start()
            self.assertTrue(started.wait(2))
            timers[0].fn()  # stale callback from job 1 must be a no-op
            release.set()
            t.join(5)
            self.assertTrue(out.get("ok"), out)


class ConcurrencyTests(unittest.TestCase):
    def test_a_silent_peer_does_not_delay_a_real_client(self):
        h = Harness(self)
        silent = agent.unix_socket()
        agent.unix_connect(silent, agent.sock_path(h.dir))
        self.addCleanup(silent.close)
        t0 = time.time()
        self.assertTrue(h.req({"op": "ping"})["ok"])
        self.assertLess(time.time() - t0, 2.0)  # the silent peer holds a 5 s read, not the queue

    def test_unauthenticated_connections_are_capped_and_the_rest_dropped(self):
        h = Harness(self)
        held = []
        for _ in range(agent.MAX_UNAUTH):
            s = agent.unix_socket()
            agent.unix_connect(s, agent.sock_path(h.dir))
            held.append(s)
            self.addCleanup(s.close)
        time.sleep(0.3)
        extra = agent.unix_socket()
        agent.unix_connect(extra, agent.sock_path(h.dir))
        self.addCleanup(extra.close)
        extra.settimeout(2)
        try:
            data = extra.recv(10)
        except ConnectionResetError:
            data = b""
        self.assertEqual(b"", data)  # closed at once, not left waiting for a request
        for s in held:
            s.close()
        time.sleep(0.3)
        self.assertTrue(h.req({"op": "ping"})["ok"])

    def test_commands_never_run_at_the_same_time(self):
        state = {"now": 0, "max": 0}

        def runner(argv):
            state["now"] += 1
            state["max"] = max(state["max"], state["now"])
            time.sleep(0.15)
            state["now"] -= 1
            return 0, "{}", ""
        h = Harness(self, runner=runner)
        ts = [threading.Thread(target=h.req, args=({"argv": ["list-apps"]},), daemon=True) for _ in range(4)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(10)
        self.assertEqual(1, state["max"])

    def test_refused_requests_do_not_keep_the_agent_alive(self):
        now = [0.0]
        h = Harness(self, idle=60, clock=lambda: now[0])
        now[0] = 50.0
        h.req({"op": "ping"}, token="0" * 64)  # wrong token
        h.raw(b"[1,2]\n")  # not an object
        h.raw(b"nonsense\n")
        now[0] = 61.0
        h.thread.join(5)
        self.assertFalse(h.thread.is_alive())

    def test_a_valid_request_does_keep_it_alive(self):
        now = [0.0]
        h = Harness(self, idle=60, clock=lambda: now[0])
        now[0] = 50.0
        self.assertTrue(h.req({"op": "ping"})["ok"])
        now[0] = 100.0
        time.sleep(0.8)
        self.assertTrue(h.thread.is_alive())


class StaleSocketTests(unittest.TestCase):
    def make_dir(self):
        base = tempfile.mkdtemp(prefix="ad-")
        self.addCleanup(shutil.rmtree, base, True)
        return os.path.join(base, "agent")

    def test_a_stale_socket_nobody_listens_on_is_replaced(self):
        d = self.make_dir()
        agent.prepare_dir(d)
        s = agent.unix_socket()
        agent.unix_bind(s, agent.sock_path(d))
        s.close()  # the file stays, nothing listens
        self.assertTrue(os.path.lexists(agent.sock_path(d)))
        a = agent.Agent(d, lambda argv: (0, "", ""))
        a.start()
        self.addCleanup(a.cleanup)
        self.assertTrue(os.path.lexists(agent.sock_path(d)))

    def test_a_live_listener_is_never_removed(self):
        h = Harness(self)
        second = agent.Agent(h.dir, lambda argv: (0, "", ""))
        with self.assertRaises(agent.AgentError) as cm:
            second.start()
        self.assertEqual(cm.exception.reason, "already_running")
        self.assertTrue(h.req({"op": "ping"})["ok"])

    def test_the_first_agents_token_survives_a_refused_second_start(self):
        h = Harness(self)
        with self.assertRaises(agent.AgentError):
            agent.Agent(h.dir, lambda argv: (0, "", "")).start()
        self.assertEqual(agent.read_token(h.dir), h.token)

    def test_an_unconfirmable_socket_is_left_alone(self):
        d = self.make_dir()
        agent.prepare_dir(d)
        s = agent.unix_socket()
        agent.unix_bind(s, agent.sock_path(d))
        s.close()
        a = agent.Agent(d, lambda argv: (0, "", ""))
        with mock.patch.object(agent, "unix_connect", side_effect=socket.timeout("slow")):
            with self.assertRaises(agent.AgentError) as cm:
                a.start()
        self.assertEqual(cm.exception.reason, "already_running")
        self.assertTrue(os.path.lexists(agent.sock_path(d)))

    @unittest.skipUnless(POSIX, "stat type check")
    def test_a_regular_file_in_the_socket_slot_is_not_deleted(self):
        d = self.make_dir()
        agent.prepare_dir(d)
        with open(agent.sock_path(d), "w") as f:
            f.write("precious")
        with self.assertRaises(agent.AgentError):
            agent.Agent(d, lambda argv: (0, "", "")).start()
        self.assertEqual(open(agent.sock_path(d)).read(), "precious")


class PrivilegeAndIdleTests(unittest.TestCase):
    def test_refuses_when_privileged(self):
        with self.assertRaises(agent.AgentError) as cm:
            agent.serve(lambda a: (0, "", ""), directory="/nonexistent/x", privileged=True,
                        install_signals=False)
        self.assertEqual(cm.exception.reason, "privileged")

    def test_override_flag_lets_a_privileged_run_start(self):
        base = tempfile.mkdtemp(prefix="ad-")
        self.addCleanup(shutil.rmtree, base, True)
        created = []

        class Quick(agent.Agent):
            def serve_forever(self):
                created.append(self)
                self.cleanup()
        agent.serve(lambda a: (0, "", ""), directory=os.path.join(base, "a"), privileged=True,
                    allow_privileged=True, install_signals=False, agent_factory=Quick)
        self.assertEqual(len(created), 1)

    def test_unprivileged_runs_without_the_flag(self):
        base = tempfile.mkdtemp(prefix="ad-")
        self.addCleanup(shutil.rmtree, base, True)
        started = []

        class Quick(agent.Agent):
            def serve_forever(self):
                started.append(1)
                self.cleanup()
        agent.serve(lambda a: (0, "", ""), directory=os.path.join(base, "a"), privileged=False,
                    install_signals=False, agent_factory=Quick)
        self.assertEqual(started, [1])

    def test_idle_timeout_must_be_positive_and_bounded(self):
        for bad in (0, -5, agent.MAX_IDLE + 1):
            with self.assertRaises(agent.AgentError) as cm:
                agent.serve(lambda a: (0, "", ""), directory="/nonexistent/never-touched", idle=bad,
                            privileged=False, install_signals=False)
            self.assertEqual(cm.exception.reason, "bad_idle")

    @unittest.skipUnless(POSIX, "umask")
    def test_hardening_sets_umask_and_enters_the_verified_directory(self):
        d = tempfile.mkdtemp(prefix="ad-")
        self.addCleanup(shutil.rmtree, d, True)
        with mock.patch.object(agent.os, "umask") as um, mock.patch.object(agent.os, "chdir") as cd:
            agent.harden_process(d)
        um.assert_called_once_with(0o077)
        cd.assert_called_once_with(d)

    def test_serve_hardens_only_when_asked(self):
        base = tempfile.mkdtemp(prefix="ad-")
        self.addCleanup(shutil.rmtree, base, True)

        class Quick(agent.Agent):
            def serve_forever(self):
                self.cleanup()
        with mock.patch.object(agent, "harden_process") as hp:
            agent.serve(lambda a: (0, "", ""), directory=os.path.join(base, "a"), privileged=False,
                        install_signals=False, agent_factory=Quick)
            self.assertFalse(hp.called)
            agent.serve(lambda a: (0, "", ""), directory=os.path.join(base, "b"), privileged=False,
                        install_signals=False, agent_factory=Quick, harden=True)
            hp.assert_called_once_with(os.path.join(base, "b"))

    def test_the_real_entry_point_asks_for_hardening(self):
        src = (ROOT / "desktop").read_text()
        self.assertIn("harden=True", src)

    def test_default_idle_is_thirty_minutes(self):
        self.assertEqual(agent.DEFAULT_IDLE, 1800)

    def test_default_dirs(self):
        self.assertEqual(agent.default_dir({"LOCALAPPDATA": "C:\\L"}, windows=True),
                         os.path.join("C:\\L", "atlas-desktop"))
        self.assertTrue(agent.default_dir({}, windows=False).endswith(".atlas-desktop"))
        self.assertEqual(agent.default_dir({"ATLAS_DESKTOP_AGENT_DIR": "/x/y"}), "/x/y")


class ClientTests(unittest.TestCase):
    def test_call_preserves_exit_code_and_output(self):
        h = Harness(self, runner=lambda argv: (7, '{"a": 1}\n', "warn\n"))
        self.assertEqual(agent.call(["windows"], h.dir), (7, '{"a": 1}\n', "warn\n"))

    def test_call_raises_with_the_agents_reason(self):
        h = Harness(self)
        with self.assertRaises(agent.AgentError) as cm:
            agent.call(["serve"], h.dir)
        self.assertEqual(cm.exception.reason, "not_allowed")

    def test_no_agent_running(self):
        d = tempfile.mkdtemp(prefix="ad-")
        self.addCleanup(shutil.rmtree, d, True)
        if POSIX:
            os.chmod(d, 0o700)
        else:
            self.skipTest("Windows ACL path covered live")
        with self.assertRaises(agent.AgentError) as cm:
            agent.call(["list-apps"], d)
        self.assertEqual(cm.exception.reason, "agent_unavailable")

    def test_wrong_token_on_the_client_side_is_refused_by_the_agent(self):
        h = Harness(self)
        with open(agent.token_path(h.dir), "wb") as f:
            f.write(b"f" * 64)
        with self.assertRaises(agent.AgentError) as cm:
            agent.call(["list-apps"], h.dir)
        self.assertEqual(cm.exception.reason, "bad_token")
        self.assertEqual(h.calls, [])

    @unittest.skipUnless(POSIX, "peer credentials are POSIX only")
    def test_client_never_sends_the_token_to_a_listener_owned_by_another_uid(self):
        h = Harness(self)
        sent = []
        real = socket.socket.sendall

        def spy(self_, data, *a):
            sent.append(bytes(data))
            return real(self_, data, *a)
        with mock.patch.object(socket.socket, "sendall", spy):
            with self.assertRaises(agent.AgentError) as cm:
                agent.call(["list-apps"], h.dir, peer_uid_fn=lambda s: os.getuid() + 1)
        self.assertEqual(cm.exception.reason, "wrong_user")
        self.assertEqual(h.calls, [])
        self.assertFalse([d for d in sent if h.token.encode() in d])


    @unittest.skipUnless(POSIX, "POSIX mode bits")
    def test_client_refuses_a_loose_directory_before_reading_the_token(self):
        h = Harness(self)
        os.chmod(h.dir, 0o755)
        self.addCleanup(os.chmod, h.dir, 0o700)
        with self.assertRaises(agent.AgentError) as cm:
            agent.call(["list-apps"], h.dir)
        self.assertEqual(cm.exception.reason, "unsafe_dir")
        self.assertEqual(h.calls, [])

    def test_client_refuses_to_send_an_oversized_request(self):
        h = Harness(self)
        with self.assertRaises(agent.AgentError) as cm:
            agent.call(["type", "--text", "A" * agent.MAX_REQUEST], h.dir)
        self.assertEqual(cm.exception.reason, "request_too_large")



class ReadLineDeadlineTests(unittest.TestCase):
    def test_total_deadline_is_enforced_even_when_every_recv_returns_data(self):
        t = [0.0]

        class Conn(object):
            def settimeout(self, v):
                assert v > 0, "a non-positive timeout must never reach the socket"

            def recv(self, n):
                t[0] += 1.0
                return b" "
        with self.assertRaises(agent.AgentError) as cm:
            agent._read_line(Conn(), 1000, 3.0, clock=lambda: t[0])
        self.assertEqual(cm.exception.reason, "read_timeout")


class FakeWs2(object):
    def __init__(self, connect_err=0, accept_handle=7):
        self.connect_err, self.accept_handle = connect_err, accept_handle
        self.calls = []

    def bind(self, fd, addr, n):
        self.calls.append(("bind", bytes(addr._obj)[:2]))
        return 0

    def connect(self, fd, addr, n):
        self.calls.append(("connect", n))
        return -1 if self.connect_err else 0

    def accept(self, fd, a, b):
        return self.accept_handle

    def WSAGetLastError(self):
        return self.connect_err


class FakeSock(object):
    def __init__(self, timeout=None, so_error=0):
        self._t, self.so_error = timeout, so_error

    def fileno(self):
        return 3

    def gettimeout(self):
        return self._t

    def settimeout(self, t):
        self._t = t

    def getsockopt(self, level, name):
        return self.so_error


class WinsockShimTests(unittest.TestCase):
    """The ctypes route used where CPython has no AF_UNIX (Windows), driven
    with a fake ws2_32 so it can be checked on any OS."""

    def shim(self, lib):
        import ctypes

        class SockaddrUn(ctypes.Structure):
            _fields_ = [("sun_family", ctypes.c_ushort), ("sun_path", ctypes.c_char * 108)]
        stack = [mock.patch.object(agent, "NATIVE_UNIX", False),
                 mock.patch.object(agent, "_WS2", [ctypes, lib, SockaddrUn])]
        for m in stack:
            m.start()
            self.addCleanup(m.stop)

    def sock(self):
        s = socket.socket(socket.AF_INET if not hasattr(socket, "AF_UNIX") else socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(s.close)
        return s

    def test_connect_refused_maps_to_connection_refused(self):
        self.shim(FakeWs2(connect_err=10061))
        with self.assertRaises(ConnectionRefusedError):
            agent.unix_connect(self.sock(), "/x/y")

    def test_other_connect_errors_are_oserrors(self):
        self.shim(FakeWs2(connect_err=10013))
        with self.assertRaises(OSError) as cm:
            agent.unix_connect(self.sock(), "/x/y")
        self.assertNotIsInstance(cm.exception, ConnectionRefusedError)

    def test_connect_restores_the_socket_timeout(self):
        self.shim(FakeWs2())
        s = self.sock()
        s.settimeout(3.0)
        agent.unix_connect(s, "/x/y")
        self.assertEqual(s.gettimeout(), 3.0)

    def test_bind_passes_the_af_unix_family(self):
        lib = FakeWs2()
        self.shim(lib)
        agent.unix_bind(self.sock(), "/x/y")
        self.assertEqual(lib.calls[0], ("bind", (1).to_bytes(2, sys.byteorder)))

    def test_overlong_path_is_refused(self):
        self.shim(FakeWs2())
        with self.assertRaises(agent.AgentError) as cm:
            agent.unix_bind(self.sock(), "/" + "a" * 120)
        self.assertEqual(cm.exception.reason, "path_too_long")

    def test_a_path_the_code_page_cannot_encode_is_a_clear_error(self):
        self.shim(FakeWs2())
        with mock.patch.object(agent, "_wire_encoding", return_value="ascii"):
            with self.assertRaises(agent.AgentError) as cm:
                agent.unix_bind(self.sock(), "C:\\\u4e2d")
        self.assertEqual("bad_path", cm.exception.reason)

    def test_a_connect_that_never_completes_times_out_instead_of_hanging(self):
        self.shim(FakeWs2(connect_err=agent.WSAEWOULDBLOCK))
        s = FakeSock(timeout=0.2)
        with mock.patch("select.select", return_value=([], [], [])) as sel:
            with self.assertRaises(socket.timeout):
                agent.unix_connect(s, "/x/y")
        self.assertEqual(0.2, sel.call_args[0][3])
        self.assertEqual(0.2, s.gettimeout())

    def test_a_pending_connect_that_completes_succeeds(self):
        self.shim(FakeWs2(connect_err=agent.WSAEWOULDBLOCK))
        s = FakeSock()
        with mock.patch("select.select", return_value=([], [s], [])):
            agent.unix_connect(s, "/x/y")
        self.assertIsNone(s.gettimeout())  # the caller's timeout setting is restored

    def test_a_pending_connect_that_fails_reports_the_error(self):
        self.shim(FakeWs2(connect_err=agent.WSAEWOULDBLOCK))
        s = FakeSock(so_error=agent.WSAECONNREFUSED)
        with mock.patch("select.select", return_value=([], [], [s])):
            with self.assertRaises(ConnectionRefusedError):
                agent.unix_connect(s, "/x/y")

    def test_accept_timeout_and_failure(self):
        self.shim(FakeWs2(accept_handle=0))
        s = self.sock()
        s.settimeout(0.05)
        with mock.patch("select.select", return_value=([], [], [])):
            with self.assertRaises(socket.timeout):
                agent.unix_accept(s)
        with mock.patch("select.select", return_value=([s], [], [])):
            with self.assertRaises(OSError):
                agent.unix_accept(s)

# -- single instance, ownership of files, auto fallback ------------------------

def _tmp_agent_dir(test):
    base = tempfile.mkdtemp(prefix="ad-")
    test.addCleanup(shutil.rmtree, base, True)
    return os.path.join(base, "agent")


def _noop_runner(argv):
    return 0, "", ""


@unittest.skipUnless(POSIX, "real AF_UNIX probing")
class SingleInstanceTests(unittest.TestCase):
    def probe_connects(self, d):
        s = agent.unix_socket()
        try:
            agent.unix_connect(s, agent.sock_path(d))
            return True
        except OSError:
            return False
        finally:
            s.close()

    def test_the_socket_listens_before_chmod_and_before_the_token_is_written(self):
        d = _tmp_agent_dir(self)
        seen = {}
        real_chmod, real_write = os.chmod, agent.write_token

        def chmod(path, mode, *a, **k):
            if str(path) == agent.sock_path(d):
                seen["at_chmod"] = self.probe_connects(d)
            return real_chmod(path, mode, *a, **k)

        def write(dd):
            seen["at_token"] = self.probe_connects(d)
            return real_write(dd)
        a = agent.Agent(d, _noop_runner)
        self.addCleanup(a.cleanup)
        with mock.patch.object(agent.os, "chmod", chmod), mock.patch.object(agent, "write_token", write):
            a.start()
        self.assertEqual({"at_chmod": True, "at_token": True}, seen)

    def test_a_second_start_while_the_first_is_bound_but_not_finished_is_refused_and_touches_nothing(self):
        d = _tmp_agent_dir(self)
        seen = {}
        real_chmod = os.chmod

        def chmod(path, mode, *a, **k):
            if str(path) == agent.sock_path(d) and "err" not in seen:
                # the first agent has bound its socket and is not done starting
                before = os.lstat(path).st_ino
                try:
                    agent.Agent(d, _noop_runner).start()
                    seen["err"] = None
                except agent.AgentError as e:
                    seen["err"] = e.reason
                seen["same_inode"] = os.lstat(path).st_ino == before
                seen["token_exists"] = os.path.lexists(agent.token_path(d))
            return real_chmod(path, mode, *a, **k)
        a = agent.Agent(d, _noop_runner)
        self.addCleanup(a.cleanup)
        with mock.patch.object(agent.os, "chmod", chmod):
            a.start()
        self.assertEqual("already_running", seen["err"])
        self.assertTrue(seen["same_inode"])
        self.assertFalse(seen["token_exists"])
        self.assertEqual(a.token, agent.read_token(d))
        self.assertTrue(self.probe_connects(d))

    def test_the_lock_alone_refuses_a_second_start_even_when_the_socket_looks_stale(self):
        h = Harness(self)
        ino = os.lstat(agent.sock_path(h.dir)).st_ino
        token = open(agent.token_path(h.dir)).read()
        # ECONNREFUSED is what a connect sees while the first agent's backlog is full.
        with mock.patch.object(agent, "unix_connect", side_effect=ConnectionRefusedError("backlog")):
            with self.assertRaises(agent.AgentError) as cm:
                agent.Agent(h.dir, _noop_runner).start()
        self.assertEqual("already_running", cm.exception.reason)
        self.assertEqual(ino, os.lstat(agent.sock_path(h.dir)).st_ino)
        self.assertEqual(token, open(agent.token_path(h.dir)).read())
        self.assertTrue(h.req({"op": "ping"})["ok"])

    def test_the_lock_is_released_when_the_agent_stops_and_the_file_stays(self):
        d = _tmp_agent_dir(self)
        a = agent.Agent(d, _noop_runner)
        a.start()
        self.assertTrue(agent.agent_process_alive(d))
        a.cleanup()
        self.assertFalse(agent.agent_process_alive(d))
        self.assertTrue(os.path.lexists(agent.lock_path(d)))
        b = agent.Agent(d, _noop_runner)
        b.start()
        self.addCleanup(b.cleanup)

    def test_a_lock_file_that_is_a_symlink_is_refused(self):
        d = _tmp_agent_dir(self)
        agent.prepare_dir(d)
        target = os.path.join(os.path.dirname(d), "elsewhere")
        open(target, "w").close()
        os.symlink(target, agent.lock_path(d))
        with self.assertRaises(agent.AgentError) as cm:
            agent.Agent(d, _noop_runner).start()
        self.assertEqual("lock_unavailable", cm.exception.reason)  # a clean error, not a raw OSError
        self.assertFalse(os.path.lexists(agent.sock_path(d)))

    def test_a_directory_at_the_lock_path_is_a_clean_error(self):
        d = _tmp_agent_dir(self)
        agent.prepare_dir(d)
        os.mkdir(agent.lock_path(d))
        with self.assertRaises(agent.AgentError) as cm:
            agent.Agent(d, _noop_runner).start()
        self.assertEqual("lock_unavailable", cm.exception.reason)
        self.assertFalse(os.path.lexists(agent.sock_path(d)))

    def test_a_lock_file_with_loose_permissions_heals(self):
        d = _tmp_agent_dir(self)
        agent.prepare_dir(d)
        fd = os.open(agent.lock_path(d), os.O_CREAT | os.O_RDWR, 0o666)
        os.close(fd)
        os.chmod(agent.lock_path(d), 0o666)
        a = agent.Agent(d, _noop_runner)
        a.start()
        self.addCleanup(a.cleanup)
        self.assertEqual(0o600, stat.S_IMODE(os.lstat(agent.lock_path(d)).st_mode))


class WindowsLockTests(unittest.TestCase):
    """msvcrt cannot run here, so these use a fake with the same two calls."""

    class FakeMsvcrt(object):
        LK_NBLCK, LK_UNLCK = 2, 0

        def __init__(self, fail):
            self.fail, self.calls = fail, []

        def locking(self, fd, mode, nbytes):
            self.calls.append((fd, mode, nbytes))
            if self.fail and mode == self.LK_NBLCK:
                raise OSError(13, "locked")

    def run_with(self, fail):
        fake = self.FakeMsvcrt(fail)
        fd = os.open(os.devnull, os.O_RDONLY)
        self.addCleanup(os.close, fd)
        with mock.patch.object(agent, "IS_WINDOWS", True), mock.patch.dict(sys.modules, {"msvcrt": fake}):
            got = agent._try_lock(fd)
            agent._unlock(fd)
        return got, fake

    def test_a_free_lock_is_taken_without_blocking_and_released(self):
        got, fake = self.run_with(False)
        self.assertTrue(got)
        self.assertEqual([mode for _, mode, _ in fake.calls], [fake.LK_NBLCK, fake.LK_UNLCK])

    def test_a_held_lock_is_reported_not_raised(self):
        got, _ = self.run_with(True)
        self.assertFalse(got)

    def test_only_a_lock_violation_means_held_any_other_error_is_unsupported(self):
        import errno as _errno
        for held in (_errno.EACCES, _errno.EDEADLK):
            fake = self.FakeMsvcrt(False)
            fake.locking = mock.Mock(side_effect=OSError(held, "x"))
            with mock.patch.object(agent, "IS_WINDOWS", True), mock.patch.dict(sys.modules, {"msvcrt": fake}):
                self.assertFalse(agent._try_lock(os.open(os.devnull, os.O_RDONLY), "lockfile"))
        fake = self.FakeMsvcrt(False)
        fake.locking = mock.Mock(side_effect=OSError(_errno.EINVAL, "bad"))
        with mock.patch.object(agent, "IS_WINDOWS", True), mock.patch.dict(sys.modules, {"msvcrt": fake}):
            with self.assertRaises(agent.AgentError) as cm:
                agent._try_lock(os.open(os.devnull, os.O_RDONLY), "lockfile")
        self.assertEqual("lock_unsupported", cm.exception.reason)
        self.assertIn("cannot lock lockfile", cm.exception.message)


@unittest.skipUnless(POSIX, "flock")
class LockErrnoTests(unittest.TestCase):
    def flock_fails(self, err):
        return mock.patch("fcntl.flock", side_effect=OSError(err, os.strerror(err)))

    def test_a_held_lock_is_false_whatever_the_flavour_of_would_block(self):
        import errno as _errno
        fd = os.open(os.devnull, os.O_RDONLY)
        self.addCleanup(os.close, fd)
        for err in (_errno.EWOULDBLOCK, _errno.EAGAIN, _errno.EACCES):
            with self.flock_fails(err):
                self.assertFalse(agent._try_lock(fd))

    def test_a_filesystem_without_flock_is_lock_unsupported_not_already_running(self):
        import errno as _errno
        fd = os.open(os.devnull, os.O_RDONLY)
        self.addCleanup(os.close, fd)
        with self.flock_fails(_errno.ENOLCK):
            with self.assertRaises(agent.AgentError) as cm:
                agent._try_lock(fd, "/x/agent.lock")
        self.assertEqual("lock_unsupported", cm.exception.reason)
        self.assertIn("cannot lock /x/agent.lock", cm.exception.message)

    def test_serve_start_reports_lock_unsupported_and_makes_nothing(self):
        import errno as _errno
        d = _tmp_agent_dir(self)
        with self.flock_fails(_errno.ENOTSUP):
            with self.assertRaises(agent.AgentError) as cm:
                agent.Agent(d, _noop_runner).start()
        self.assertEqual("lock_unsupported", cm.exception.reason)
        self.assertFalse(os.path.lexists(agent.sock_path(d)))
        self.assertFalse(os.path.lexists(agent.token_path(d)))

    def test_agent_process_alive_is_unknown_not_false_when_the_lock_cannot_be_tested(self):
        import errno as _errno
        d = _tmp_agent_dir(self)
        agent.prepare_dir(d)
        os.close(agent._open_lock_file(d))
        self.assertIs(False, agent.agent_process_alive(d))
        with self.flock_fails(_errno.ENOLCK):
            self.assertIsNone(agent.agent_process_alive(d))
        os.chmod(agent.lock_path(d), 0)
        if os.getuid() != 0:
            self.assertIsNone(agent.agent_process_alive(d))  # cannot open it: unknown
        os.chmod(agent.lock_path(d), 0o600)

    def test_auto_does_not_run_directly_when_it_cannot_tell(self):
        import errno as _errno
        d = _tmp_agent_dir(self)
        agent.prepare_dir(d)
        os.close(agent._open_lock_file(d))
        out = io.StringIO()
        with mock.patch.object(agent, "default_dir", lambda environ=None, windows=None: d), \
                mock.patch.object(agent, "call", side_effect=agent.AgentError("agent_unavailable", "refused")), \
                self.flock_fails(_errno.ENOLCK), contextlib.redirect_stdout(out), \
                self.assertRaises(SystemExit):
            agent.run_client(["click-xy", "1", "2"], auto=True)
        self.assertEqual("agent_unverified", json.loads(out.getvalue())["reason"])


class ServeCleanupTests(unittest.TestCase):
    @unittest.skipUnless(POSIX, "real AF_UNIX sockets")
    def test_a_broken_announce_leaves_no_socket_or_token(self):
        d = _tmp_agent_dir(self)

        def announce(info):
            raise BrokenPipeError("stdout closed")
        with self.assertRaises(BrokenPipeError):
            agent.serve(_noop_runner, d, announce=announce, install_signals=False, privileged=False)
        self.assertFalse(os.path.lexists(agent.sock_path(d)))
        self.assertFalse(os.path.lexists(agent.token_path(d)))
        self.assertFalse(agent.agent_process_alive(d))  # and the lock was released


class ConnectTimeoutTests(unittest.TestCase):
    def test_the_timeout_is_set_before_the_connect(self):
        seen = {}

        class Sock(object):
            def __init__(self):
                self.t = None

            def settimeout(self, t):
                self.t = t

            def close(self):
                pass
        sock = Sock()

        def connect(s, path):
            seen["timeout_at_connect"] = s.t
            raise socket.timeout("backlog full")
        with mock.patch.object(agent, "unix_socket", lambda: sock), mock.patch.object(agent, "unix_connect", connect):
            with self.assertRaises(agent.AgentError) as cm:
                agent._connect("/nonexistent", 7.0)
        self.assertEqual(7.0, seen["timeout_at_connect"])
        self.assertEqual("agent_unavailable", cm.exception.reason)


@unittest.skipUnless(POSIX, "real AF_UNIX probing")
class CleanupOwnershipTests(unittest.TestCase):
    def test_an_instance_that_never_bound_leaves_a_live_agents_files_alone(self):
        h = Harness(self)
        ino = os.lstat(agent.sock_path(h.dir)).st_ino
        orphan = agent.Agent(h.dir, _noop_runner)
        orphan.cleanup()
        self.assertEqual(ino, os.lstat(agent.sock_path(h.dir)).st_ino)
        self.assertEqual(h.token, agent.read_token(h.dir))
        self.assertTrue(h.req({"op": "ping"})["ok"])

    def test_an_instance_whose_files_were_replaced_removes_neither(self):
        h = Harness(self)
        ino = os.lstat(agent.sock_path(h.dir)).st_ino
        stale = agent.Agent(h.dir, _noop_runner)
        stale._sock_id = (os.lstat(agent.sock_path(h.dir)).st_dev, ino + 1)  # a different file now
        stale.token = "0" * 64                                                # a different token
        stale.cleanup()
        self.assertEqual(ino, os.lstat(agent.sock_path(h.dir)).st_ino)
        self.assertEqual(h.token, agent.read_token(h.dir))

    def test_an_instance_removes_its_own_files_and_a_second_cleanup_is_harmless(self):
        d = _tmp_agent_dir(self)
        a = agent.Agent(d, _noop_runner)
        a.start()
        a.cleanup()
        a.cleanup()
        self.assertFalse(os.path.lexists(agent.sock_path(d)))
        self.assertFalse(os.path.lexists(agent.token_path(d)))


@unittest.skipUnless(POSIX, "real AF_UNIX probing")
class AutoFallbackTests(unittest.TestCase):
    def setUp(self):
        self.d = _tmp_agent_dir(self)
        agent.prepare_dir(self.d)
        patcher = mock.patch.object(agent, "default_dir", lambda environ=None, windows=None: self.d)
        patcher.start()
        self.addCleanup(patcher.stop)
        unavailable = agent.AgentError("agent_unavailable", "connection refused")
        patcher = mock.patch.object(agent, "call", side_effect=unavailable)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_no_agent_at_all_runs_directly(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertFalse(agent.run_client(["list-apps"], auto=True))

    def test_a_stale_lock_file_nobody_holds_still_runs_directly(self):
        os.close(agent._open_lock_file(self.d))
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertFalse(agent.run_client(["list-apps"], auto=True))

    def test_a_refusing_socket_held_by_a_live_agent_is_not_a_reason_to_run_directly(self):
        holder = agent.Agent(self.d, _noop_runner)
        holder._acquire_instance_lock()
        self.addCleanup(holder.cleanup)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as cm:
            agent.run_client(["click-xy", "1", "2"], auto=True)
        self.assertEqual(1, cm.exception.code)
        self.assertEqual("agent_busy", json.loads(out.getvalue())["reason"])


# -- signals, accept loop, queue cap, interrupt races -------------------------

def _runs_within(seconds, fn):
    """Run fn on a daemon thread; True when it returned in time. A hang fails the
    test instead of hanging the suite."""
    done = threading.Event()

    def target():
        try:
            fn()
        finally:
            done.set()
    threading.Thread(target=target, daemon=True).start()
    return done.wait(seconds)


class ReentrantSignalTests(unittest.TestCase):
    def test_a_signal_while_this_thread_holds_the_lock_returns(self):
        a = agent.Agent(_tmp_agent_dir(self), _noop_runner)

        def signal_inside_the_lock():
            with a._lock:
                a.handle_signal(15, None)
        self.assertTrue(_runs_within(3, signal_inside_the_lock), "handle_signal deadlocked on its own lock")
        self.assertTrue(a.stop_event.is_set())

    def test_a_signal_inside_the_lock_still_interrupts_a_command_on_another_thread(self):
        a = agent.Agent(_tmp_agent_dir(self), _noop_runner)
        a._begin_job(threading.get_ident() + 1)  # some other thread is running a command
        calls = []

        def signal_inside_the_lock():
            with a._lock:
                a.handle_signal(15, None)
        with mock.patch.object(agent, "_async_raise", lambda ident, exc: calls.append((ident, exc))):
            self.assertTrue(_runs_within(3, signal_inside_the_lock))
        self.assertEqual([(threading.get_ident() + 1, KeyboardInterrupt)], calls)


@unittest.skipUnless(POSIX, "real AF_UNIX sockets")
class AcceptLoopTests(unittest.TestCase):
    def test_the_acceptor_survives_an_accept_error_and_still_serves(self):
        real = agent.unix_accept
        state = {"raised": 0}

        def flaky(sock):
            if state["raised"] < 3:
                state["raised"] += 1
                raise OSError(24, "Too many open files")
            return real(sock)
        with mock.patch.object(agent, "unix_accept", flaky):
            h = Harness(self)
            self.assertTrue(h.req({"op": "ping"})["ok"])
        self.assertEqual(3, state["raised"])

    def test_the_acceptor_still_stops_when_asked_even_if_accept_keeps_failing(self):
        with mock.patch.object(agent, "unix_accept", side_effect=OSError(24, "Too many open files")):
            h = Harness(self)
            time.sleep(0.2)
            h.agent.stop_event.set()
            h.thread.join(5)
            self.assertFalse(h.thread.is_alive())

    def test_a_connection_thread_that_cannot_start_gives_its_slot_back(self):
        h = Harness(self)
        real_thread = agent.threading.Thread

        def thread(*a, **k):
            target = k.get("target")
            if getattr(target, "__name__", "") == "_connection_thread":
                raise RuntimeError("can't start new thread")
            return real_thread(*a, **k)
        socks = []
        with mock.patch.object(agent.threading, "Thread", thread):
            for _ in range(agent.MAX_UNAUTH + 3):  # more failures than there are slots
                s = agent.unix_socket()
                agent.unix_connect(s, agent.sock_path(h.dir))
                socks.append(s)
                self.addCleanup(s.close)
            time.sleep(0.4)
            self.assertEqual(0, h.agent._unauth)
        self.assertTrue(h.req({"op": "ping"})["ok"])  # the acceptor is alive and has slots

    def test_persistent_accept_errors_are_logged_once_without_content_and_a_non_oserror_does_not_end_the_acceptor(self):
        class Rec(object):
            def __init__(self):
                self.lines = []

            def line(self, **kw):
                self.lines.append(kw)
        h = Harness(self)
        h.agent.log = Rec()
        real = agent.unix_accept
        state = {"n": 0}

        def failing(sock):
            state["n"] += 1
            if state["n"] <= 12:
                raise (OSError(24, "Too many open files /secret/path") if state["n"] % 2 else ValueError("secret text"))
            return real(sock)
        with mock.patch.object(agent, "unix_accept", failing):
            deadline = time.time() + 5
            while state["n"] <= 12 and time.time() < deadline:  # let the acceptor go through every failure first
                time.sleep(0.02)
            self.assertTrue(h.req({"op": "ping"})["ok"])
        errs = [l for l in h.agent.log.lines if l.get("req") == "accept_error"]
        self.assertEqual(1, len(errs), errs)  # rate limited
        self.assertEqual({"req": "accept_error", "error": "OSError"}, errs[0])  # type name only
        self.assertTrue(h.thread.is_alive())

    def test_the_run_after_the_cap_is_refused_with_busy(self):
        d = _tmp_agent_dir(self)
        a = agent.Agent(d, _noop_runner)
        a.start()
        acceptor = threading.Thread(target=a._accept_loop, daemon=True)
        acceptor.start()  # nothing consumes the queue: every accepted run stays queued

        def stop():
            a.stop_event.set()
            a._closed.set()
            acceptor.join(5)
            time.sleep(0.5)
            a.cleanup()
        self.addCleanup(stop)
        for n in range(1, agent.MAX_QUEUED + 1):
            # one at a time: more than MAX_UNAUTH unauthenticated connections at once are dropped
            threading.Thread(target=lambda: agent._exchange({"op": "run", "argv": ["list-apps"]}, d, 20),
                             daemon=True).start()
            deadline = time.time() + 5
            while a.jobs.qsize() < n and time.time() < deadline:
                time.sleep(0.01)
        self.assertEqual(agent.MAX_QUEUED, a.jobs.qsize())
        with self.assertRaises(agent.AgentError) as cm:
            agent.call(["list-apps"], d, timeout=3)
        self.assertEqual("busy", cm.exception.reason)
        self.assertEqual(agent.MAX_QUEUED, a.jobs.qsize())  # the refused one was not queued
        # ping and stop are not runs: they are never refused for a full queue
        self.assertTrue(agent.ping(d)["ok"])


_STRESS = r"""
import queue, signal, sys, tempfile, threading, time
sys.path.insert(0, sys.argv[1])
from atlas_desktop import agent

class Quiet(object):
    def line(self, **kw):
        pass

a = agent.Agent(tempfile.mkdtemp(), lambda argv: (0, "", ""))
a.log = Quiet()
inside = []

def handler(signum, frame):
    if inside:  # no re-entry of the handler itself; the lock is what is under test
        return
    inside.append(1)
    try:
        a.handle_signal(signum, frame)
    finally:
        inside.pop()

signal.signal(signal.SIGALRM, handler)
stop = []

def connection_critical_section():
    while not stop:
        a._enqueue(agent.Job(None, ["list-apps"], None, 0))
        time.sleep(0.00005)  # a real connection thread is not a spin loop; keeps the lock fair

threads = [threading.Thread(target=connection_critical_section, daemon=True) for _ in range(3)]
for t in threads:
    t.start()
signal.setitimer(signal.ITIMER_REAL, 0.001, 0.001)  # a signal every millisecond, on this thread
end = time.time() + 4
while time.time() < end:
    try:
        a._dequeue()   # a tight loop: much of the time is inside the queue's own mutex
    except queue.Empty:
        pass
signal.setitimer(signal.ITIMER_REAL, 0)
stop.append(1)
print("finished")
"""


@unittest.skipUnless(POSIX and hasattr(signal, "setitimer"), "needs SIGALRM")
class QueueSignalDeadlockTests(unittest.TestCase):
    def test_a_fast_signal_source_against_the_connection_critical_section_never_hangs(self):
        # A signal handler takes the agent's lock on the thread that may be inside
        # the queue's own mutex. If any thread takes the agent's lock and THEN the
        # queue's mutex, the two meet and SIGTERM, Ctrl-C and `serve --stop` hang.
        # A subprocess with a hard timeout makes a hang fail in seconds.
        try:
            r = subprocess.run([sys.executable, "-B", "-c", _STRESS, str(ROOT / "src")],
                               capture_output=True, text=True, timeout=40)
        except subprocess.TimeoutExpired:
            self.fail("deadlock: the signal handler and the connection threads waited on each other")
        self.assertEqual("finished", r.stdout.strip(), r.stderr[-500:])

    def test_the_queue_is_not_touched_while_the_agent_lock_is_held(self):
        a = agent.Agent(_tmp_agent_dir(self), _noop_runner)
        inner = a.jobs
        held = []

        class Spy(object):
            def __getattr__(self, name):
                real = getattr(inner, name)

                def call(*args, **kw):
                    held.append((name, a._lock._is_owned()))
                    return real(*args, **kw)
                return call
        a.jobs = Spy()
        self.assertTrue(a._enqueue(agent.Job(None, ["x"], None, 0)))
        a._dequeue(1)
        a._enqueue(agent.Job(None, ["x"], None, 0))
        a._dequeue()
        self.assertEqual([False] * 4, [h for _, h in held], held)
        self.assertEqual(0, a._queued)

    def test_the_cap_counts_waiting_jobs_and_a_taken_job_frees_a_place(self):
        a = agent.Agent(_tmp_agent_dir(self), _noop_runner)
        for _ in range(agent.MAX_QUEUED):
            self.assertTrue(a._enqueue(agent.Job(None, ["x"], None, 0)))
        self.assertFalse(a._enqueue(agent.Job(None, ["x"], None, 0)))
        a._dequeue(1)
        self.assertTrue(a._enqueue(agent.Job(None, ["x"], None, 0)))


class _Conn(object):
    """The reply side of a Job, read back after _execute."""

    def __init__(self):
        self.a, self.b = socket.socketpair()

    def reply(self):
        self.b.settimeout(3)
        buf = b""
        while b"\n" not in buf:
            chunk = self.b.recv(65536)
            if not chunk:
                break
            buf += chunk
        return json.loads(buf.decode())


class _QuietLog(object):
    def line(self, **kw):
        pass


class InterruptRaceTests(unittest.TestCase):
    def make_agent(self, runner=_noop_runner):
        a = agent.Agent(_tmp_agent_dir(self), runner)
        a.log = _QuietLog()
        return a

    def execute(self, a, argv=("list-apps",)):
        conn = _Conn()
        self.addCleanup(conn.a.close)
        self.addCleanup(conn.b.close)
        job = agent.Job(conn.a, list(argv), None, time.time())
        a._execute(job)
        self.assertTrue(job.done.is_set())
        return conn.reply()

    def test_one_command_gets_at_most_one_interrupt(self):
        a = self.make_agent()
        a._begin_job(threading.get_ident() + 1)
        calls = []
        with mock.patch.object(agent, "_async_raise", lambda ident, exc: calls.append(exc)):
            for _ in range(5):
                self.assertTrue(a.interrupt_runner())
            a.handle_signal(15, None)
        self.assertEqual([KeyboardInterrupt], calls)

    def test_a_stale_generation_cannot_interrupt_the_next_command(self):
        a = self.make_agent()
        first = a._begin_job(threading.get_ident() + 1)
        a._end_job(threading.get_ident() + 1, None)
        second = a._begin_job(threading.get_ident() + 1)
        self.assertNotEqual(first, second)
        calls = []
        with mock.patch.object(agent, "_async_raise", lambda ident, exc: calls.append(exc)):
            a._timeout_interrupt(first)   # the first command's timer, firing late
            self.assertFalse(a.interrupt_runner(first))
            self.assertEqual([], calls)
            a._timeout_interrupt(second)  # the real one still works
        self.assertEqual([KeyboardInterrupt], calls)

    def test_a_pending_interrupt_is_cleared_when_the_command_ends(self):
        a = self.make_agent()
        calls = []
        with mock.patch.object(agent, "_async_raise", lambda ident, exc: calls.append(exc)):
            self.assertEqual(0, self.execute(a)["exit"])
        self.assertIsNone(calls[-1])  # exc=None clears whatever was sent but not yet delivered

    def test_an_interrupt_landing_in_the_end_of_command_bookkeeping_changes_nothing(self):
        a = self.make_agent()

        class FlakyLock(object):
            """Raises KeyboardInterrupt on the next `with`, like an interrupt that
            lands right after the runner finished."""
            def __init__(self, real):
                self.real, self.armed = real, 0

            def __enter__(self):
                if self.armed:
                    self.armed -= 1
                    raise KeyboardInterrupt
                return self.real.__enter__()

            def __exit__(self, *exc):
                return self.real.__exit__(*exc)
        flaky = FlakyLock(a._lock)
        a._lock = flaky

        def runner(argv):
            flaky.armed = 2
            return 0, "{}", ""
        a.runner = runner
        reply = self.execute(a)
        self.assertEqual({"ok": True, "exit": 0}, {k: reply[k] for k in ("ok", "exit")})  # not "interrupted"
        self.assertIsNone(a._busy_thread)
        self.assertEqual(0, flaky.armed)  # both stray interrupts were absorbed

    def test_an_interrupt_between_the_runner_returning_and_the_bookkeeping_keeps_the_reply(self):
        a = self.make_agent()
        real_end = a._end_job
        state = {"n": 0}

        def end_job(ident, timer):
            state["n"] += 1
            if state["n"] == 1:
                raise KeyboardInterrupt  # lands before _end_job's own try
            return real_end(ident, timer)
        a._end_job = end_job
        reply = self.execute(a)
        self.assertEqual({"ok": True, "exit": 0}, {k: reply[k] for k in ("ok", "exit")})  # the command's own result
        self.assertIsNone(a._busy_thread)

    def test_an_interrupt_before_the_command_has_any_result_is_an_interrupted_reply(self):
        a = self.make_agent()
        real_begin = a._begin_job

        def begin(ident):
            real_begin(ident)
            raise KeyboardInterrupt
        a._begin_job = begin
        self.assertEqual("interrupted", self.execute(a)["reason"])
        self.assertIsNone(a._busy_thread)

    def test_an_interrupt_during_the_command_gives_an_interrupted_reply_and_the_next_command_runs(self):
        a = self.make_agent(spin)
        a.runner = lambda argv: spin(argv) if argv[0] == "wait" else (0, "{}", "")
        result = {}

        def kick():
            time.sleep(0.2)
            for _ in range(50):
                a.interrupt_runner()
        threading.Thread(target=kick, daemon=True).start()
        result["first"] = self.execute(a, ("wait",))
        self.assertEqual("interrupted", result["first"]["reason"])
        self.assertIsNone(a._busy_thread)
        self.assertEqual(0, self.execute(a)["exit"])  # nothing leaked into the next command

    def test_an_interrupt_that_escapes_a_command_does_not_end_the_agent_or_drop_the_reply(self):
        h = Harness(self)
        real = h.agent._execute
        state = {"n": 0}

        def execute(job):
            state["n"] += 1
            if state["n"] == 1:
                raise KeyboardInterrupt  # escaped _execute, as a stray interrupt would
            return real(job)
        h.agent._execute = execute
        first = h.req({"argv": ["list-apps"]})
        self.assertEqual("interrupted", first["reason"])
        self.assertTrue(h.thread.is_alive())
        self.assertTrue(h.req({"argv": ["list-apps"]})["ok"])


if __name__ == "__main__":
    unittest.main()
