"""Chrome DevTools Protocol engine for the Chromium family, stdlib only.

A minimal RFC 6455 WebSocket client plus the few CDP calls the web layer
needs (Runtime.evaluate on a page target). It is the way to run page
JavaScript where AppleScript is unavailable, or when --engine cdp is given.

Security, same stance as the Marionette adapter: the debug port is an
unauthenticated local control channel, so before anything is sent the
listener on the port is checked (exactly one process, loopback only, owned by
this uid, a known Chromium-family binary). Anything else is refused and
NOTHING is sent. Connections go to the literal 127.0.0.1, never a hostname,
and never to a host taken from the browser's own reply. Error text never
carries script text or values.

Listener verification uses lsof and ps, so it exists on macOS and Linux only.
On Windows verification is not implemented, so CDP is refused there until
Phase 2. The Windows and Linux paths are UNVERIFIED: nothing here was run on
either.
"""

import base64
import hashlib
import json
import os
import re
import struct
import sys

from . import listener

CDP_HOST = "127.0.0.1"
DEFAULT_PORT = 9222
TIMEOUT = 8
MAX_MESSAGE = 16 * 1024 * 1024
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

# Basenames (lowercase) of the executables that may own the debug port. On
# macOS the path must also sit inside an .app bundle's Contents/MacOS.
CHROMIUM_BINARIES = (
    "google chrome", "chromium", "brave browser", "microsoft edge", "vivaldi",
    "opera", "arc", "dia",
    # Linux and Windows spellings (unverified)
    "chrome", "google-chrome", "google-chrome-stable", "chromium-browser",
    "brave", "brave-browser", "msedge", "vivaldi-bin", "opera",
    "chrome.exe", "msedge.exe", "brave.exe", "vivaldi.exe", "opera.exe",
)

NOT_LISTENING = (
    "No browser is listening for the DevTools protocol on 127.0.0.1:%d. Start a "
    "Chromium-family browser with --remote-debugging-port=%d AND a non-default "
    "--user-data-dir (recent Chrome ignores the port on its default profile), "
    "then retry. `desktop setup` shows the exact command.")

_TARGET_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def port_from_env():
    try:
        return int(os.environ.get("ATLAS_CDP_PORT", DEFAULT_PORT))
    except ValueError:
        return DEFAULT_PORT


def _exe_allowed(exe, platform=None):
    platform = platform or sys.platform
    base = os.path.basename(exe).lower()
    return base in CHROMIUM_BINARIES and (platform != "darwin" or listener.mac_app_binary_ok(exe))


def inspect_listener(port, run=None, uid=None, platform=None):
    """(problem, pid) for the listener on `port`. Exactly one process, bound
    only to 127.0.0.1:<port>, this uid, a known Chromium-family binary."""
    platform = platform or sys.platform
    if platform.startswith("win"):
        return ("refusing: listener verification is not implemented on Windows yet "
                "(Phase 2), so the DevTools port cannot be checked"), None
    return listener.inspect_listener(
        port, lambda exe: _exe_allowed(exe, platform), NOT_LISTENING % (port, port),
        "refusing: the listener on port %d is not a known Chromium-family browser (%s)",
        run=run, uid=uid)


def verify_listener(port, run=None, uid=None, platform=None):
    """None when the listener on `port` may be talked to, else an error string."""
    return inspect_listener(port, run=run, uid=uid, platform=platform)[0]


def open_verified(port):
    """A connected socket to the verified DevTools listener, or PermissionError.
    EVERY contact with the port goes through here."""
    return listener.open_verified(port, lambda: inspect_listener(port))


# ---------------------------------------------------------------------------
# WebSocket (RFC 6455), client side only
# ---------------------------------------------------------------------------

class WebSocketError(Exception):
    pass


class WebSocket(object):
    def __init__(self, sock):
        self.sock = sock
        self.buf = b""
        self.closed = False

    @classmethod
    def connect(cls, port, path, timeout=TIMEOUT, key=None, sock=None):
        """Upgrade `sock` (already verified, see open_verified) to a
        WebSocket. Without one, a verified socket is opened."""
        if sock is None:
            sock = open_verified(port)
        sock.settimeout(timeout)
        ws = cls(sock)
        key = key or base64.b64encode(os.urandom(16)).decode("ascii")
        req = ("GET %s HTTP/1.1\r\nHost: %s:%d\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
               "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n"
               % (path, CDP_HOST, port, key))
        try:
            sock.sendall(req.encode("ascii"))
            head = ws._read_until(b"\r\n\r\n")
            lines = head.decode("latin-1").split("\r\n")
            if len(lines[0].split(" ")) < 2 or lines[0].split(" ")[1] != "101":
                raise WebSocketError("WebSocket upgrade refused (%s)" % lines[0][:40])
            headers = {}
            for ln in lines[1:]:
                if ":" in ln:
                    k, v = ln.split(":", 1)
                    headers[k.strip().lower()] = v.strip()
            want = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()).decode("ascii")
            if headers.get("sec-websocket-accept") != want:
                raise WebSocketError("WebSocket handshake accept value did not match")
        except Exception:
            sock.close()
            raise
        return ws

    def _read_until(self, marker):
        while marker not in self.buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise WebSocketError("connection closed during handshake")
            self.buf += chunk
            if len(self.buf) > 65536:
                raise WebSocketError("handshake response too large")
        head, _, self.buf = self.buf.partition(marker)
        return head

    def _read_exact(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(max(4096, n - len(self.buf)))
            if not chunk:
                raise WebSocketError("connection closed")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    @staticmethod
    def encode_frame(opcode, payload, mask_key=None):
        """One masked, final client frame."""
        mask_key = mask_key or os.urandom(4)
        n = len(payload)
        if n < 126:
            head = struct.pack("!BB", 0x80 | opcode, 0x80 | n)
        elif n < 65536:
            head = struct.pack("!BBH", 0x80 | opcode, 0x80 | 126, n)
        else:
            head = struct.pack("!BBQ", 0x80 | opcode, 0x80 | 127, n)
        masked = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
        return head + mask_key + masked

    def _send(self, opcode, payload=b""):
        self.sock.sendall(self.encode_frame(opcode, payload))

    def send_text(self, text):
        self._send(0x1, text.encode("utf-8"))

    def _read_frame(self):
        b1, b2 = struct.unpack("!BB", self._read_exact(2))
        fin, opcode = bool(b1 & 0x80), b1 & 0x0F
        if b2 & 0x80:
            raise WebSocketError("server sent a masked frame")
        n = b2 & 0x7F
        if n == 126:
            n = struct.unpack("!H", self._read_exact(2))[0]
        elif n == 127:
            n = struct.unpack("!Q", self._read_exact(8))[0]
        if n > MAX_MESSAGE:
            raise WebSocketError("frame too large")
        return fin, opcode, self._read_exact(n)

    def recv_text(self):
        """Next complete text message. Answers ping with pong, and a close
        frame with a close frame, then raises."""
        parts = []
        while True:
            fin, opcode, payload = self._read_frame()
            if opcode == 0x9:
                self._send(0xA, payload)
            elif opcode == 0xA:
                continue
            elif opcode == 0x8:
                if not self.closed:
                    self.closed = True
                    try:
                        self._send(0x8, payload[:2])
                    except OSError:
                        pass
                raise WebSocketError("connection closed by server")
            elif opcode in (0x1, 0x0):
                parts.append(payload)
                if sum(len(p) for p in parts) > MAX_MESSAGE:
                    raise WebSocketError("message too large")
                if fin:
                    return b"".join(parts).decode("utf-8")
            else:
                raise WebSocketError("unexpected opcode %d" % opcode)

    def close(self):
        if not self.closed:
            self.closed = True
            try:
                self._send(0x8, struct.pack("!H", 1000))
            except OSError:
                pass
        try:
            self.sock.close()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# CDP
# ---------------------------------------------------------------------------

def _dechunk(body):
    out = b""
    while body:
        size_line, _, body = body.partition(b"\r\n")
        size = int(size_line.split(b";")[0].strip() or b"0", 16)
        if size == 0:
            break
        out += body[:size]
        body = body[size + 2:]
    return out


def _http_complete(data):
    """True once a full HTTP response is in `data`. Chrome answers with a
    Content-Length and then keeps the connection open (observed), so waiting
    for EOF would hang."""
    head, sep, body = data.partition(b"\r\n\r\n")
    if not sep:
        return False
    low = head.lower()
    if b"transfer-encoding: chunked" in low:
        return body.endswith(b"0\r\n\r\n")
    for line in low.split(b"\r\n")[1:]:
        if line.startswith(b"content-length:"):
            return len(body) >= int(line.split(b":", 1)[1])
    return False


def http_json(port, path):
    """GET a DevTools HTTP endpoint over a verified loopback socket.
    HTTP/1.1 with Connection: close (Chrome 158 answers an HTTP/1.0 request
    with an empty reply, observed), and chunked bodies are handled."""
    sock = open_verified(port)
    try:
        sock.sendall(("GET %s HTTP/1.1\r\nHost: %s:%d\r\nConnection: close\r\n\r\n"
                      % (path, CDP_HOST, port)).encode("ascii"))
        data = b""
        while len(data) <= MAX_MESSAGE and not _http_complete(data):
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
    finally:
        sock.close()
    head, sep, body = data.partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    status = lines[0].split(b" ")
    if not sep or len(status) < 2 or status[1] != b"200":
        raise WebSocketError("DevTools HTTP request failed")
    if any(l.lower().startswith(b"transfer-encoding:") and b"chunked" in l.lower() for l in lines[1:]):
        body = _dechunk(body)
    return json.loads(body.decode("utf-8"))


def list_pages(port):
    """Page targets (the port is verified first, see open_verified), as the browser reports them (most recently used first
    is what was observed, not a documented guarantee)."""
    return [t for t in http_json(port, "/json/list") if t.get("type") == "page"]


class CdpConnection(object):
    def __init__(self, port, target_id, ws):
        self.port, self.target_id, self.ws, self.next_id = port, target_id, ws, 1

    def call(self, method, params=None):
        msg_id = self.next_id
        self.next_id += 1
        self.ws.send_text(json.dumps({"id": msg_id, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(self.ws.recv_text())
            if msg.get("id") == msg_id:
                if "error" in msg:
                    raise RuntimeError("CDP error %s" % msg["error"].get("code", ""))
                return msg.get("result", {})

    def close(self):
        self.ws.close()


_CONN = {"conn": None}


def close():
    conn = _CONN["conn"]
    _CONN["conn"] = None
    if conn is not None:
        conn.close()


def connect(port, target_id=None):
    """Verified connection to one page target. Reuses the open one when it
    is the same port and target."""
    conn = _CONN["conn"]
    if conn is not None and conn.port == port and (target_id is None or conn.target_id == target_id):
        return conn
    close()
    pages = list_pages(port)
    if target_id is None:
        if not pages:
            raise LookupError("the browser has no open page target")
        target_id = pages[0].get("id", "")
    elif target_id not in [p.get("id") for p in pages]:
        raise LookupError("no open page with target id %s" % target_id[:40])
    if not _TARGET_ID.match(target_id or ""):
        raise LookupError("the browser reported an unusable target id")
    # Build the path ourselves from the id; never follow the browser's own
    # webSocketDebuggerUrl, which could name another host.
    ws = WebSocket.connect(port, "/devtools/page/%s" % target_id)
    conn = CdpConnection(port, target_id, ws)
    _CONN["conn"] = conn
    return conn


def execute(js, port=None, target_id=None):
    """Run `js` (an expression) in the page. Returns (ok, out, err) shaped
    like the Apple Events path: a JSON string literal for strings, JSON for
    other values, `missing value` for null/undefined. Error text never
    includes the script."""
    port = port or port_from_env()
    try:
        conn = connect(port, target_id)
    except PermissionError as e:
        return False, "", str(e)
    except LookupError as e:
        return False, "", str(e)
    except (OSError, ValueError, WebSocketError):
        return False, "", "CDP connection error"
    try:
        res = conn.call("Runtime.evaluate", {"expression": js, "returnByValue": True,
                                             "awaitPromise": False})
    except RuntimeError as e:
        close()
        return False, "", str(e)
    except (OSError, ValueError, WebSocketError):
        close()
        return False, "", "CDP connection error"
    if res.get("exceptionDetails"):
        return False, "", "CDP script error"
    value = res.get("result", {}).get("value")
    if value is None:
        return True, "missing value", ""
    return True, json.dumps(value), ""
