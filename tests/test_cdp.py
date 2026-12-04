"""Tests for the CDP engine: WebSocket framing, listener verification, and a
fake in-process DevTools server. Nothing here talks to a real browser; the
live run against Chrome is recorded in the README."""

import base64
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import socket
import struct
import sys
import threading
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from atlas_desktop import cdp  # noqa: E402

ORIG_INSPECT = cdp.inspect_listener
GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _proc(stdout="", returncode=0):
    return type("R", (), {"returncode": returncode, "stdout": stdout, "stderr": ""})()


def server_frame(opcode, payload=b"", fin=True):
    n = len(payload)
    b1 = (0x80 if fin else 0) | opcode
    if n < 126:
        head = struct.pack("!BB", b1, n)
    elif n < 65536:
        head = struct.pack("!BBH", b1, 126, n)
    else:
        head = struct.pack("!BBQ", b1, 127, n)
    return head + payload


class FakeDevTools(object):
    """Accepts one HTTP or WebSocket client at a time on 127.0.0.1."""

    def __init__(self, pages=None, eval_result=None, bad_accept=False, ping_first=True, chunked=False):
        self.pages = pages if pages is not None else [{"id": "AAA111", "type": "page", "url": "http://x/", "title": "T"}]
        self.eval_result = eval_result if eval_result is not None else {"result": {"type": "string", "value": "hi"}}
        self.bad_accept, self.ping_first, self.chunked = bad_accept, ping_first, chunked
        self.received, self.paths, self.unmasked_seen = [], [], False
        self.srv = socket.socket()
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(5)
        self.port = self.srv.getsockname()[1]
        self.stop = False
        threading.Thread(target=self._loop, daemon=True).start()

    def close(self):
        self.stop = True
        try:
            self.srv.close()
        except OSError:
            pass

    def _loop(self):
        while not self.stop:
            try:
                c, _ = self.srv.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(c,), daemon=True).start()

    def _serve(self, c):
        try:
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = c.recv(4096)
                if not chunk:
                    return
                data += chunk
            head, _, rest = data.partition(b"\r\n\r\n")
            lines = head.decode().split("\r\n")
            path = lines[0].split(" ")[1]
            self.paths.append(path)
            headers = dict(l.split(": ", 1) for l in lines[1:] if ": " in l)
            if path == "/json/list":
                if not lines[0].endswith("HTTP/1.1"):
                    return  # like Chrome 158: an HTTP/1.0 request gets an empty reply
                body = json.dumps(self.pages).encode()
                if self.chunked:
                    h = len(body) // 2
                    c.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
                              + b"%x\r\n" % h + body[:h] + b"\r\n" + b"%x\r\n" % (len(body) - h) + body[h:] + b"\r\n0\r\n\r\n")
                    return
                c.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
                c.settimeout(3)
                try:
                    c.recv(1)  # like Chrome 158: do not close, wait for the client
                except OSError:
                    pass
                return
            key = headers["Sec-WebSocket-Key"]
            accept = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
            if self.bad_accept:
                accept = "bogus"
            c.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                       "Sec-WebSocket-Accept: %s\r\n\r\n" % accept).encode())
            buf = rest
            while True:
                while len(buf) < 2:
                    buf += c.recv(4096) or b"\0"
                b1, b2 = buf[0], buf[1]
                n, off = b2 & 0x7F, 2
                if not b2 & 0x80:
                    self.unmasked_seen = True
                if n == 126:
                    n, off = struct.unpack("!H", buf[2:4])[0], 4
                while len(buf) < off + 4 + n:
                    more = c.recv(4096)
                    if not more:
                        return
                    buf += more
                mask = buf[off:off + 4]
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(buf[off + 4:off + 4 + n]))
                buf = buf[off + 4 + n:]
                op = b1 & 0x0F
                if op == 0x8:
                    c.sendall(server_frame(0x8, payload))
                    return
                if op == 0x1:
                    msg = json.loads(payload)
                    self.received.append(msg)
                    if self.ping_first:
                        c.sendall(server_frame(0x9, b"p"))
                    reply = json.dumps({"id": msg["id"], "result": self.eval_result})
                    raw = reply.encode()
                    half = len(raw) // 2  # fragment it, to test reassembly
                    c.sendall(server_frame(0x1, raw[:half], fin=False) + server_frame(0x0, raw[half:]))
        except OSError:
            pass
        finally:
            c.close()


class FrameTests(unittest.TestCase):
    def test_rfc6455_masked_hello_example(self):
        # RFC 6455 section 5.7: a single-frame masked text message "Hello"
        frame = cdp.WebSocket.encode_frame(0x1, b"Hello", mask_key=bytes([0x37, 0xfa, 0x21, 0x3d]))
        self.assertEqual(bytes([0x81, 0x85, 0x37, 0xfa, 0x21, 0x3d, 0x7f, 0x9f, 0x4d, 0x51, 0x58]), frame)

    def test_extended_lengths_are_masked(self):
        for size, marker in ((200, 126), (70000, 127)):
            frame = cdp.WebSocket.encode_frame(0x1, b"a" * size, mask_key=b"\0\0\0\0")
            self.assertEqual(0x80 | marker, frame[1])

    def test_handshake_accept_value_is_checked(self):
        srv = FakeDevTools(bad_accept=True)
        self.addCleanup(srv.close)
        sock = socket.create_connection(("127.0.0.1", srv.port))
        with self.assertRaises(cdp.WebSocketError):
            cdp.WebSocket.connect(srv.port, "/devtools/page/AAA111", sock=sock)


class VerifyListenerTests(unittest.TestCase):
    def lsof(self, *entries):
        out = ""
        for pid, uid, names in entries:
            out += "p%s\nu%s\n" % (pid, uid) + "".join("n%s\n" % n for n in names)
        return out

    def check(self, lsof_out, exe, uid=501, platform="darwin"):
        def run(cmd, **kw):
            return _proc(lsof_out) if cmd[0] == "lsof" else _proc(exe + "\n")
        return cdp.verify_listener(9222, run=run, uid=uid, platform=platform)

    CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"

    def test_accepts_exactly_127_0_0_1_chrome_same_uid(self):
        self.assertIsNone(self.check(self.lsof((10, 501, ["127.0.0.1:9222"])), self.CHROME))

    def test_ipv6_loopback_is_refused_because_we_dial_127_0_0_1(self):
        # verified on ::1 but dialled on 127.0.0.1 would be two different sockets
        for names in (["[::1]:9222"], ["127.0.0.1:9222", "[::1]:9222"], ["localhost:9222"]):
            self.assertIn("not bound to loopback only, exactly 127.0.0.1:9222",
                          self.check(self.lsof((10, 501, names)), self.CHROME))

    def test_refusals(self):
        ok = self.lsof((10, 501, ["127.0.0.1:9222"]))
        self.assertIn("No browser is listening", self.check("", self.CHROME))
        self.assertIn("2 different processes", self.check(self.lsof((1, 501, ["127.0.0.1:9222"]), (2, 501, ["127.0.0.1:9222"])), self.CHROME))
        self.assertIn("not bound to loopback", self.check(self.lsof((10, 501, ["*:9222"])), self.CHROME))
        self.assertIn("not bound to loopback", self.check(self.lsof((10, 501, ["127.0.0.1:9222", "192.0.2.5:9222"])), self.CHROME))
        self.assertIn("owned by another user", self.check(self.lsof((10, 0, ["127.0.0.1:9222"])), self.CHROME))
        self.assertIn("not a known Chromium-family", self.check(ok, "/usr/bin/python3"))
        # right name but not inside an app bundle on macOS
        self.assertIn("not a known Chromium-family", self.check(ok, "/tmp/Google Chrome"))
        # firefox is not a CDP browser here
        self.assertIn("not a known Chromium-family", self.check(ok, "/Applications/Firefox.app/Contents/MacOS/firefox"))

    def test_app_bundle_outside_the_application_folders_is_refused(self):
        ok = self.lsof((10, 501, ["127.0.0.1:9222"]))
        for exe in ("/tmp/evil.app/Contents/MacOS/Arc",
                    "/private/tmp/dl/Google Chrome.app/Contents/MacOS/Google Chrome",
                    "/Applications/../tmp/evil.app/Contents/MacOS/Arc",
                    "/Applicationsx/Arc.app/Contents/MacOS/Arc"):
            self.assertIn("not a known Chromium-family", self.check(ok, exe), exe)

    def test_application_folders_are_accepted(self):
        ok = self.lsof((10, 501, ["127.0.0.1:9222"]))
        home = os.path.expanduser("~")
        for exe in ("/Applications/Arc.app/Contents/MacOS/Arc",
                    "/System/Applications/Arc.app/Contents/MacOS/Arc",
                    home + "/Applications/Arc.app/Contents/MacOS/Arc"):
            self.assertIsNone(self.check(ok, exe), exe)

    def test_windows_is_refused_not_guessed(self):
        self.assertIn("not implemented on Windows", cdp.verify_listener(9222, platform="win32"))

    def test_lsof_failure_refuses(self):
        def run(cmd, **kw):
            raise OSError("no lsof")
        self.assertIn("refusing", cdp.verify_listener(9222, run=run, uid=501, platform="darwin"))


class ExecuteTests(unittest.TestCase):
    def setUp(self):
        cdp.close()
        self.addCleanup(cdp.close)
        # the in-process fake server is "the verified listener": same pid, and
        # the post-connect peer check runs for real against lsof
        p = mock.patch.object(cdp, "inspect_listener", return_value=(None, str(os.getpid())))
        p.start()
        self.addCleanup(p.stop)

    def server(self, **kw):
        s = FakeDevTools(**kw)
        self.addCleanup(s.close)
        return s

    def test_string_result_is_a_json_literal_and_frames_are_masked(self):
        s = self.server()
        ok, out, err = cdp.execute("document.title", port=s.port)
        self.assertEqual((True, '"hi"', ""), (ok, out, err))
        self.assertFalse(s.unmasked_seen)
        self.assertEqual("Runtime.evaluate", s.received[0]["method"])
        self.assertEqual("document.title", s.received[0]["params"]["expression"])
        self.assertEqual(["/json/list", "/devtools/page/AAA111"], s.paths)

    def test_null_is_missing_value_and_number_is_json(self):
        s = self.server(eval_result={"result": {"type": "undefined"}})
        self.assertEqual((True, "missing value", ""), cdp.execute("void 0", port=s.port))
        cdp.close()
        s2 = self.server(eval_result={"result": {"type": "number", "value": 3}})
        self.assertEqual((True, "3", ""), cdp.execute("1+2", port=s2.port))

    def test_chunked_target_list_is_decoded(self):
        s = self.server(chunked=True)
        self.assertEqual("hi", json.loads(cdp.execute("1", port=s.port)[1]))

    def test_connection_is_reused(self):
        s = self.server()
        cdp.execute("1", port=s.port)
        cdp.execute("2", port=s.port)
        self.assertEqual(1, s.paths.count("/devtools/page/AAA111"))
        self.assertEqual(2, len(s.received))

    def test_script_exception_never_echoes_the_script(self):
        s = self.server(eval_result={"exceptionDetails": {"text": "x", "exception": {"description": "SECRETFILLVALUE"}}})
        ok, out, err = cdp.execute("throw 'SECRETFILLVALUE'", port=s.port)
        self.assertFalse(ok)
        self.assertEqual("CDP script error", err)
        self.assertNotIn("SECRET", err)

    def test_pinned_tab_id_and_unknown_tab(self):
        pages = [{"id": "AAA111", "type": "page"}, {"id": "BBB222", "type": "page"}, {"id": "SW1", "type": "service_worker"}]
        s = self.server(pages=pages)
        self.assertTrue(cdp.execute("1", port=s.port, target_id="BBB222")[0])
        self.assertIn("/devtools/page/BBB222", s.paths)
        cdp.close()
        ok, _out, err = cdp.execute("1", port=s.port, target_id="SW1")
        self.assertFalse(ok)
        self.assertIn("no open page with target id", err)

    def test_target_id_with_path_characters_is_refused(self):
        s = self.server(pages=[{"id": "../x?y", "type": "page"}])
        ok, _o, err = cdp.execute("1", port=s.port)
        self.assertFalse(ok)
        self.assertIn("unusable target id", err)

    def test_connects_only_to_literal_loopback(self):
        s = self.server()
        with mock.patch.object(cdp.listener.socket, "create_connection",
                               wraps=cdp.listener.socket.create_connection) as cc:
            cdp.execute("1", port=s.port)
        self.assertTrue(cc.called)
        for call in cc.call_args_list:
            self.assertEqual("127.0.0.1", call[0][0][0])

    def test_unverified_listener_sends_nothing(self):
        s = self.server()
        with mock.patch.object(cdp, "inspect_listener", return_value=("refusing: x", None)), \
                mock.patch.object(cdp.listener.socket, "create_connection", side_effect=AssertionError("dialled an unverified port")) as cc:
            ok, _o, err = cdp.execute("1", port=s.port)
        self.assertEqual((False, "refusing: x"), (ok, err))
        cc.assert_not_called()
        self.assertEqual([], s.paths)

    def test_list_pages_refuses_before_any_contact(self):
        # the target lookup used to skip the gate: it must not even dial
        s = self.server()
        with mock.patch.object(cdp, "inspect_listener", return_value=("refusing: x", None)), \
                mock.patch.object(cdp.listener.socket, "create_connection", side_effect=AssertionError("dialled an unverified port")) as cc:
            with self.assertRaises(PermissionError):
                cdp.list_pages(s.port)
            with self.assertRaises(PermissionError):
                cdp.http_json(s.port, "/json/version")
        cc.assert_not_called()
        self.assertEqual([], s.paths)

    def test_peer_owned_by_another_pid_is_refused_and_nothing_sent(self):
        # verification said pid X; the socket we reached is owned by this
        # process (a different pid): a verification/connection differential
        s = self.server()
        other = str(os.getpid() + 1)
        with mock.patch.object(cdp, "inspect_listener", return_value=(None, other)):
            ok, _o, err = cdp.execute("1", port=s.port)
        self.assertFalse(ok)
        self.assertIn("not owned by the verified process", err)
        self.assertEqual([], s.paths)

    def test_nothing_listening(self):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        with mock.patch.object(cdp, "inspect_listener", ORIG_INSPECT):
            ok, _o, err = cdp.execute("1", port=port)
        self.assertFalse(ok)
        self.assertIn("--user-data-dir", err)

    def test_port_env(self):
        with mock.patch.dict(cdp.os.environ, {"ATLAS_CDP_PORT": "9333"}):
            self.assertEqual(9333, cdp.port_from_env())
        with mock.patch.dict(cdp.os.environ, {"ATLAS_CDP_PORT": "junk"}):
            self.assertEqual(9222, cdp.port_from_env())


class EngineSelectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_loader(
            "atlas_desktop_cdp_cli_test",
            importlib.machinery.SourceFileLoader("atlas_desktop_cdp_cli_test", str(ROOT / "desktop")))
        cls.d = importlib.util.module_from_spec(spec)
        sys.modules["atlas_desktop_cdp_cli_test"] = cls.d
        spec.loader.exec_module(cls.d)

    def setUp(self):
        self.addCleanup(self.d.set_engine, "auto")

    def eng(self, plat, family, engine="auto"):
        from atlas_desktop.platform import get_platform
        self.d.set_engine(engine)
        with mock.patch.object(self.d, "PLATFORM", get_platform(plat)):
            try:
                return self.d.engine_for(family)
            except ValueError as e:
                return "ERR:" + str(e)

    def test_matrix(self):
        self.assertEqual("applescript", self.eng("darwin", "chromium"))
        self.assertEqual("cdp", self.eng("darwin", "chromium", "cdp"))
        self.assertEqual("cdp", self.eng("win32", "chromium"))
        self.assertEqual("cdp", self.eng("linux", "chromium"))
        self.assertEqual("applescript", self.eng("darwin", "safari"))
        self.assertEqual("marionette", self.eng("win32", "firefox"))
        self.assertTrue(self.eng("win32", "safari").startswith("ERR:"))
        self.assertTrue(self.eng("darwin", "safari", "cdp").startswith("ERR:"))
        self.assertTrue(self.eng("darwin", "firefox", "cdp").startswith("ERR:"))
        self.assertTrue(self.eng("linux", "chromium", "applescript").startswith("ERR:"))

    def test_browser_execute_js_routes_to_cdp(self):
        self.d.set_engine("cdp")
        self.d.set_js_target(None, "TAB1")
        self.addCleanup(self.d.set_js_target, None, None)
        with mock.patch.object(self.d._cdp, "execute", return_value=(True, '"v"', "")) as ex, \
                mock.patch.object(self.d.subprocess, "run") as run:
            self.assertEqual((True, '"v"', ""), self.d.browser_execute_js("1", "Google Chrome"))
        ex.assert_called_once_with("1", target_id="TAB1")
        run.assert_not_called()

    def test_target_info_does_not_touch_the_port_when_unverified(self):
        self.d.set_engine("cdp")
        self.addCleanup(self.d.set_js_target, None, None)
        srv = FakeDevTools()
        self.addCleanup(srv.close)
        with mock.patch.dict(cdp.os.environ, {"ATLAS_CDP_PORT": str(srv.port)}), \
                mock.patch.object(cdp, "inspect_listener", return_value=("refusing: not chrome", None)):
            info = self.d.browser_target_info("Google Chrome")
        self.assertEqual("refusing: not chrome", info["error"])
        self.assertEqual("cdp", info["engine"])
        self.assertNotIn("url", info)
        self.assertEqual([], srv.paths)  # the fake server never saw a request

    def test_target_info_reads_a_verified_listener(self):
        self.d.set_engine("cdp")
        self.addCleanup(self.d.set_js_target, None, None)
        srv = FakeDevTools()
        self.addCleanup(srv.close)
        with mock.patch.dict(cdp.os.environ, {"ATLAS_CDP_PORT": str(srv.port)}), \
                mock.patch.object(cdp, "inspect_listener", return_value=(None, str(os.getpid()))):
            info = self.d.browser_target_info("Google Chrome")
        self.assertEqual(("AAA111", "http://x/"), (info["tabId"], info["url"]))

    def test_parse_js_json_works_on_cdp_output(self):
        ok, out, _ = (True, json.dumps(json.dumps({"a": 1})), "")
        self.assertEqual({"a": 1}, self.d._parse_js_json(out))


if __name__ == "__main__":
    unittest.main()
