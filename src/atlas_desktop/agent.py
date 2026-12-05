"""Opt-in persistent local agent: `desktop serve` and `desktop --via-agent`.

Why. On Windows an SSH login cannot reach the desktop (Session 0). The old
route was a scheduled task per call plus polling an output file. With the
agent, one long-lived process runs inside the interactive session, and any
caller on the same account can send it a command over a local socket and read
the JSON reply, with the exit code preserved.

Threat model, in one paragraph. The agent can drive the desktop, so who may
talk to it is the whole security question. It listens on an AF_UNIX stream
socket only (never TCP), inside a per-user directory that must be owned by the
current user and closed to everyone else (mode 0700 on POSIX, an owner-only
ACL set and then verified with icacls on Windows). Every request carries a
random 256-bit per-run token kept in an owner-only file and compared in
constant time. On POSIX the peer's uid is also checked with the kernel
(SO_PEERCRED on Linux, LOCAL_PEERCRED on macOS). Requests are small (64 KB),
must arrive within a few seconds, and may only run a fixed list of the CLI's
own subcommands as an argv list, never through a shell. It logs one line per
request without any argument text (typed text may be secret), exits after an
idle period, and refuses to run as root, Administrator or SYSTEM unless told
to. What it does NOT protect against: any process running as the same user can
read the token file and drive the desktop. That was already true (such a
process could run `desktop` itself, or read the screen); the agent adds no new
capability to it. Windows has no kernel peer-credential check for AF_UNIX, so
there the directory ACL and the token are the only two gates.

Stdlib only. Python 3.9+. AF_UNIX stream sockets exist in Windows 10 build
17063 and later, but CPython's Windows builds do not expose them: on Python
3.14.10 for Windows `socket.AF_UNIX` is missing and `bind`, `connect` and
`accept` reject the family. So on Windows the three calls go to Winsock
(ws2_32) through ctypes on an ordinary Python socket object created with
family 1, and everything after that (listen, send, recv, close, select) is the
normal Python socket. Everywhere else the socket module is used as is.
"""

import ctypes
import errno
import functools
import hmac
import json
import ntpath
import os
import queue
import secrets
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time

IS_WINDOWS = sys.platform in ("win32", "cygwin")
NATIVE_UNIX = hasattr(socket, "AF_UNIX")
AF_UNIX = socket.AF_UNIX if NATIVE_UNIX else 1  # 1 is AF_UNIX on Windows too

SOCK_NAME = "agent.sock"
TOKEN_NAME = "token"
LOG_NAME = "agent.log"
LOCK_NAME = "agent.lock"

MAX_REQUEST = 64 * 1024          # bytes, one JSON line
MAX_REPLY = 32 * 1024 * 1024
READ_TIMEOUT = 5.0               # seconds to receive the whole request
WRITE_TIMEOUT = 30.0
DEFAULT_IDLE = 30 * 60           # seconds
MAX_IDLE = 24 * 60 * 60
MAX_ARGV = 64
TOKEN_BYTES = 32                 # 256 bits
MAX_LOG_BYTES = 1024 * 1024
ACCEPT_POLL = 0.5                # how often the loop wakes to check stop and idle
MAX_UNAUTH = 4                   # connections allowed to be unauthenticated at once; more are dropped
AGENT_MAX_WAIT = 300.0           # hard cap, seconds, on any wait or timeout reachable through the agent
MAX_COMMAND_SECONDS = 900.0      # one command is interrupted after this long, whatever it is doing
MAX_QUEUED = 16                  # authenticated runs allowed to wait for the runner; more get a "busy" refusal
ACCEPT_LOG_EVERY = 10.0           # seconds between accept_error log lines
ACCEPT_RETRY = 0.05              # seconds to back off after accept() fails, before trying again
LOCK_TRIES = 5                   # the single-instance lock is retried briefly (a client probe holds it for microseconds)
LOCK_RETRY_WAIT = 0.05

# The CLI's own subcommands, nothing else. `serve` is not here (no recursion)
# and neither is `setup` (it can change browser settings and asks questions).
ALLOWED = frozenset((
    "list-apps", "focus", "windows", "find", "dom", "select", "set-select", "fill", "click",
    "click-xy", "type", "key", "scroll", "wait", "macro", "screenshot", "calibrate",
))


class AgentError(Exception):
    """Carries a stable `reason` and a human sentence."""

    def __init__(self, reason, message):
        Exception.__init__(self, message)
        self.reason = reason
        self.message = message

    def as_dict(self):
        return {"error": self.message, "reason": self.reason}


# -- paths -------------------------------------------------------------------

def default_dir(environ=None, windows=None):
    env = os.environ if environ is None else environ
    if env.get("ATLAS_DESKTOP_AGENT_DIR"):
        return env["ATLAS_DESKTOP_AGENT_DIR"]
    win = IS_WINDOWS if windows is None else windows
    if win:
        base = env.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local")
        return os.path.join(base, "atlas-desktop")
    return os.path.join(os.path.expanduser("~"), ".atlas-desktop")


SOCKET_PATH_MAX = 103 if (sys.platform == "darwin" or "bsd" in sys.platform) else 107  # sun_path less the NUL


def check_socket_path_length(path):
    """An over-long AF_UNIX path is its own problem (macOS allows 103 bytes),
    not an 'already running' agent."""
    try:
        n = len(os.fsencode(path))
    except UnicodeEncodeError:
        n = len(path.encode("utf-8", "replace"))
    if n > SOCKET_PATH_MAX:
        raise AgentError("path_too_long", "the agent socket path is %d bytes and this system allows %d: %s. "
                                          "Use a shorter directory (ATLAS_DESKTOP_AGENT_DIR)." % (n, SOCKET_PATH_MAX, path))


def sock_path(d):
    return os.path.join(d, SOCK_NAME)


def token_path(d):
    return os.path.join(d, TOKEN_NAME)


def log_path(d):
    return os.path.join(d, LOG_NAME)


def lock_path(d):
    return os.path.join(d, LOCK_NAME)


# -- single-instance lock ----------------------------------------------------
# An advisory lock on a file in the agent directory, held for the life of the
# process (the kernel drops it when the process dies, however it dies). It is
# what makes "is an agent alive here" a yes or no: a socket that refuses a
# connection might be stale or might be a live agent with a full backlog, and
# only the lock tells them apart. The file is never deleted.

# errno values that mean "somebody else holds it". Anything else (ENOLCK, ENOTSUP,
# EINVAL on a filesystem without flock, ...) is a different problem and must not be
# reported as a live agent. EDEADLK is what msvcrt.locking raises for a held region.
_LOCK_HELD_ERRNOS = frozenset(
    e for e in (getattr(errno, n, None) for n in ("EWOULDBLOCK", "EAGAIN", "EACCES", "EDEADLK")) if e)


def _try_lock(fd, path="the lock file"):
    """Take the exclusive lock without waiting. -> True when taken, False when
    another process holds it. Any other failure raises lock_unsupported."""
    try:
        if IS_WINDOWS:
            import msvcrt
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError as e:
        if e.errno in _LOCK_HELD_ERRNOS:
            return False
        raise AgentError("lock_unsupported", "cannot lock %s: %s" % (path, e))


def _unlock(fd):
    try:
        if IS_WINDOWS:
            import msvcrt
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


def _open_lock_file(d):
    flags = os.O_RDWR | os.O_CREAT
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        return os.open(lock_path(d), flags, 0o600)
    except OSError as e:
        raise AgentError("lock_unavailable", "cannot open the lock file %s: %s" % (lock_path(d), e))


def agent_process_alive(d=None):
    """Does a live agent hold the single-instance lock in `d`?

    True: one does. False: CERTAIN that none does (no lock file, or the lock
    could be taken). None: could not tell (the lock file cannot be opened, or
    the filesystem does not support the lock). Callers that would run a command
    directly must treat None like True: a direct run is allowed only when it is
    certain no agent holds the lock. An agent from before this lock existed
    cannot be told apart from no agent."""
    check_override_dir(d)
    d = d or default_dir()
    if not os.path.lexists(lock_path(d)):
        return False
    try:
        fd = _open_lock_file(d)
    except AgentError:
        return None
    try:
        try:
            if _try_lock(fd, lock_path(d)):
                _unlock(fd)
                return False
        except AgentError:
            return None
        return True
    finally:
        os.close(fd)


# -- AF_UNIX sockets (native where Python has them, Winsock via ctypes where not) --

WSAEWOULDBLOCK = 10035
WSAEINPROGRESS = 10036
WSAECONNREFUSED = 10061
CONNECT_TIMEOUT = 10.0           # seconds, when the caller set no timeout on the socket
_WS2 = []


def _ws2():
    if not _WS2:
        import ctypes

        class SockaddrUn(ctypes.Structure):
            _fields_ = [("sun_family", ctypes.c_ushort), ("sun_path", ctypes.c_char * 108)]
        lib = ctypes.WinDLL("ws2_32", use_last_error=True)
        for name in ("bind", "connect"):
            getattr(lib, name).argtypes = [ctypes.c_size_t, ctypes.c_void_p, ctypes.c_int]
            getattr(lib, name).restype = ctypes.c_int
        lib.accept.argtypes = [ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p]
        lib.accept.restype = ctypes.c_size_t
        lib.WSAGetLastError.restype = ctypes.c_int
        _WS2.extend([ctypes, lib, SockaddrUn])
    return _WS2


def _wire_encoding():
    return "mbcs" if IS_WINDOWS else "utf-8"


def _sockaddr_un(path):
    ctypes, lib, SockaddrUn = _ws2()
    try:
        raw = path.encode(_wire_encoding())
    except UnicodeEncodeError:
        raise AgentError("bad_path", "the socket path has characters the system code page cannot "
                                     "represent (Winsock takes it in that encoding): %s" % path)
    if len(raw) > 107:
        raise AgentError("path_too_long", "socket path is longer than 107 bytes: %s" % path)
    return SockaddrUn(AF_UNIX, raw)


def unix_socket():
    """A stream socket in the AF_UNIX family."""
    return socket.socket(AF_UNIX, socket.SOCK_STREAM)


def unix_bind(sock, path):
    if NATIVE_UNIX:
        return sock.bind(path)
    ctypes, lib, _ = _ws2()
    addr = _sockaddr_un(path)
    if lib.bind(sock.fileno(), ctypes.byref(addr), ctypes.sizeof(addr)) != 0:
        raise OSError("bind(%s) failed (Winsock error %d)" % (path, lib.WSAGetLastError()))


def unix_connect(sock, path):
    """Connect; raises ConnectionRefusedError when nobody listens (or the path
    is missing or is not a socket, which Winsock reports the same way)."""
    if NATIVE_UNIX:
        return sock.connect(path)
    ctypes, lib, _ = _ws2()
    addr = _sockaddr_un(path)
    import select
    timeout = sock.gettimeout()
    wait = CONNECT_TIMEOUT if timeout is None else timeout
    sock.settimeout(0)  # non-blocking: a wedged listener must not hang us in connect()
    try:
        rc = lib.connect(sock.fileno(), ctypes.byref(addr), ctypes.sizeof(addr))
        err = lib.WSAGetLastError() if rc != 0 else 0
        if err in (WSAEWOULDBLOCK, WSAEINPROGRESS):
            _, writable, failed = select.select([], [sock], [sock], wait)
            if not writable and not failed:
                raise socket.timeout("connect to %s timed out" % path)
            err = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
    finally:
        sock.settimeout(timeout)
    if err == WSAECONNREFUSED:
        raise ConnectionRefusedError("nothing is listening on %s" % path)
    if err:
        raise OSError("connect(%s) failed (Winsock error %d)" % (path, err))


def unix_accept(sock):
    """accept() that works for the ctypes-bound listener too. Honours the
    listener's timeout by raising socket.timeout."""
    if NATIVE_UNIX:
        return sock.accept()[0]
    import select
    ctypes, lib, _ = _ws2()
    ready, _, _ = select.select([sock], [], [], sock.gettimeout())
    if not ready:
        raise socket.timeout("timed out")
    handle = lib.accept(sock.fileno(), None, None)
    if handle in (0, 2 ** (8 * ctypes.sizeof(ctypes.c_size_t)) - 1):
        raise OSError("accept failed (Winsock error %d)" % lib.WSAGetLastError())
    return socket.socket(AF_UNIX, socket.SOCK_STREAM, 0, handle)


# -- directory and file checks (POSIX) ----------------------------------------

def stat_problem(st, uid, want_dir=True, strict_mode=True):
    """Why this lstat result is not acceptable, or None. Pure, so tests feed it
    fakes. A symlink, a foreign owner, or any group/other permission bit is
    refused."""
    mode = st.st_mode
    if stat.S_ISLNK(mode):
        return "is a symlink"
    if want_dir and not stat.S_ISDIR(mode):
        return "is not a directory"
    if st.st_uid != uid:
        return "is owned by uid %d, not you (uid %d)" % (st.st_uid, uid)
    if strict_mode and (mode & 0o077):
        return "has loose permissions (%s), expected owner-only" % oct(stat.S_IMODE(mode))
    return None


def ancestor_problem(path):
    """For a directory chosen with ATLAS_DESKTOP_AGENT_DIR: why one of its
    existing ancestors cannot be trusted, or None. An ancestor that group or
    other can write to (without the sticky bit) lets another user rename or
    replace the directory we verified. POSIX only: on Windows the directory's
    own owner and ACL are verified, but its parents are not inspected."""
    if IS_WINDOWS:
        return None
    cur = os.path.dirname(os.path.realpath(path))
    while True:
        try:
            mode = os.lstat(cur).st_mode
        except OSError:
            mode = None
        if mode is not None and (mode & 0o022) and not (mode & stat.S_ISVTX):
            return "%s is writable by group or other without the sticky bit" % cur
        parent = os.path.dirname(cur)
        if parent == cur:
            return None
        cur = parent


def check_override_dir(directory, environ=None):
    """Raise unsafe_dir when the directory came from ATLAS_DESKTOP_AGENT_DIR and
    an ancestor is writable by other users. A no-op for the default location."""
    env = os.environ if environ is None else environ
    if directory is not None or not env.get("ATLAS_DESKTOP_AGENT_DIR"):
        return
    problem = ancestor_problem(env["ATLAS_DESKTOP_AGENT_DIR"])
    if problem:
        raise AgentError("unsafe_dir", "refusing ATLAS_DESKTOP_AGENT_DIR: %s" % problem)


def prepare_dir_posix(path, uid=None):
    uid = os.getuid() if uid is None else uid
    if not os.path.lexists(path):
        os.mkdir(path, 0o700)
    problem = stat_problem(os.lstat(path), uid)
    if problem:
        raise AgentError("unsafe_dir", "refusing agent directory %s: it %s" % (path, problem))


def check_dir_posix(path, uid=None):
    uid = os.getuid() if uid is None else uid
    try:
        st = os.lstat(path)
    except OSError:
        raise AgentError("agent_unavailable", "no agent directory at %s (is `desktop serve` running?)" % path)
    problem = stat_problem(st, uid)
    if problem:
        raise AgentError("unsafe_dir", "refusing agent directory %s: it %s" % (path, problem))


# -- directory checks (Windows: owner-only ACL, set then verified) -----------

FILE_ATTRIBUTE_REPARSE_POINT = 0x400


def system32_exe(name, environ=None):
    """Absolute path of a System32 program. CreateProcess searches the current
    directory before PATH for a bare name, so `icacls` or `whoami` would run a
    planted file from the working directory; these checks are the trust root
    of the agent directory, so they never use a bare name."""
    env = os.environ if environ is None else environ
    root = env.get("SystemRoot") or env.get("SYSTEMROOT") or "C:\\Windows"
    return ntpath.join(root, "System32", name)


def _run(argv, run=None):
    return (run or subprocess.run)(argv, capture_output=True, text=True, timeout=30)


_SID_CACHE = []


def current_sid(run=None):
    """The current user's SID from `whoami /user` (cached for the process
    when the real command is used: the answer cannot change under us)."""
    if run is None and _SID_CACHE:
        return _SID_CACHE[0]
    proc = _run([system32_exe("whoami.exe"), "/user", "/fo", "csv", "/nh"], run)
    if proc.returncode != 0:
        raise AgentError("acl_failed", "whoami /user failed: " + (proc.stderr or "").strip())
    fields = [f.strip().strip('"') for f in proc.stdout.strip().split(",")]
    if len(fields) < 2 or not fields[-1].startswith("S-1-"):
        raise AgentError("acl_failed", "could not read the current user's SID from whoami")
    if run is None:
        _SID_CACHE.append(fields[-1])
    return fields[-1]


def parse_sddl_dacl(sddl):
    """-> {"protected": bool, "aces": [(type, sid), ...]} from an SDDL string
    (the part after `D:`). An ACE is (type;flags;rights;guid;inherit;sid)."""
    text = sddl.strip()
    if "D:" not in text:
        return {"protected": False, "aces": [], "present": False}
    dacl = text[text.index("D:") + 2:]
    for marker in ("S:", "O:", "G:"):
        if marker in dacl:
            dacl = dacl[:dacl.index(marker)]
    head, _, rest = dacl.partition("(")
    aces = []
    for chunk in ("(" + rest).split("(")[1:]:
        body = chunk.rstrip(")").strip()
        parts = body.split(";")
        if len(parts) >= 6:
            aces.append((parts[0], parts[5]))
    return {"protected": "P" in head, "aces": aces, "present": True}


def acl_violations(sddl, my_sid):
    """Reasons this directory ACL is not owner-only; empty means it is."""
    d = parse_sddl_dacl(sddl)
    bad = []
    if not d["present"]:
        bad.append("no DACL found")
        return bad
    if not d["protected"]:
        bad.append("inherits permissions from its parent (not protected)")
    if not d["aces"]:
        bad.append("has no access entries")
    for kind, sid in d["aces"]:
        if kind != "A":
            bad.append("has a non-allow entry (%s)" % kind)
        elif sid != my_sid:
            bad.append("grants access to %s" % sid)
    return bad


def read_dir_sddl(path, run=None):
    """The directory's SDDL via `icacls /save` (UTF-16 file, locale-proof)."""
    fd, tmp = tempfile.mkstemp(prefix="atlas-acl-", suffix=".txt")
    os.close(fd)
    try:
        proc = _run([system32_exe("icacls.exe"), path, "/save", tmp], run)
        if proc.returncode != 0:
            raise AgentError("acl_failed", "icacls /save failed: " + (proc.stdout or proc.stderr or "").strip())
        with open(tmp, "rb") as f:
            raw = f.read()
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    text = raw.decode("utf-16-le", "replace") if b"\x00" in raw[:8] else raw.decode("utf-8", "replace")
    return text.lstrip("﻿")


def lock_dir_windows(path, my_sid, run=None):
    proc = _run([system32_exe("icacls.exe"), path, "/inheritance:r", "/grant:r", "*%s:(OI)(CI)F" % my_sid], run)
    if proc.returncode != 0:
        raise AgentError("acl_failed", "icacls could not set an owner-only ACL on %s: %s"
                         % (path, (proc.stdout or proc.stderr or "").strip()))


ADMINS_SID = "S-1-5-32-544"  # BUILTIN\\Administrators


def owner_sid(path):
    """The owner SID string of a file or directory (ctypes, Windows only).
    icacls /save stores the DACL only, so the owner has to be read separately:
    an owner can rewrite the DACL at will (implicit WRITE_DAC), so an
    owner-only ACL on a directory somebody else owns proves nothing."""
    import ctypes
    from ctypes import wintypes
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    adv.GetNamedSecurityInfoW.argtypes = [
        wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    adv.GetNamedSecurityInfoW.restype = wintypes.DWORD
    adv.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    adv.ConvertSidToStringSidW.restype = wintypes.BOOL
    k32.LocalFree.argtypes = [ctypes.c_void_p]
    owner, sd = ctypes.c_void_p(), ctypes.c_void_p()
    rc = adv.GetNamedSecurityInfoW(path, 1, 1, ctypes.byref(owner), None, None, None, ctypes.byref(sd))  # SE_FILE_OBJECT, OWNER_SECURITY_INFORMATION
    if rc != 0:
        raise AgentError("acl_failed", "could not read the owner of %s (Win32 error %d)" % (path, rc))
    try:
        text = wintypes.LPWSTR()
        if not adv.ConvertSidToStringSidW(owner, ctypes.byref(text)):
            raise AgentError("acl_failed", "could not format the owner SID of %s" % path)
        try:
            return text.value
        finally:
            k32.LocalFree(ctypes.cast(text, ctypes.c_void_p))
    finally:
        k32.LocalFree(sd)


def token_is_admin():
    """True when this process's token has Administrators enabled (an elevated
    admin). A filtered admin token has it deny-only, which counts as no."""
    import ctypes
    from ctypes import wintypes
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    adv.ConvertStringSidToSidW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
    adv.CheckTokenMembership.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.POINTER(wintypes.BOOL)]
    k32.LocalFree.argtypes = [ctypes.c_void_p]
    sid = ctypes.c_void_p()
    if not adv.ConvertStringSidToSidW(ADMINS_SID, ctypes.byref(sid)):
        return False
    try:
        member = wintypes.BOOL()
        if not adv.CheckTokenMembership(None, sid, ctypes.byref(member)):
            return False
        return bool(member.value)
    finally:
        k32.LocalFree(sid)


def owner_problem(owner, my_sid, admin_token):
    """Why this owner is not acceptable, or None. The owner must be the current
    user. Windows makes an elevated administrator's new files belong to the
    Administrators group instead, so that owner is accepted only when this
    token itself has Administrators enabled (then it is no stronger a stranger
    than the elevated user already is)."""
    if owner == my_sid:
        return None
    if owner == ADMINS_SID and admin_token:
        return None
    return "is owned by %s, not by you (%s)" % (owner, my_sid)


def verify_owner_windows(path, my_sid, owner_fn=None, admin_fn=None):
    owner = (owner_fn or owner_sid)(path)
    problem = owner_problem(owner, my_sid, (admin_fn or token_is_admin)() if owner == ADMINS_SID else False)
    if problem:
        raise AgentError("unsafe_dir", "refusing %s: it %s" % (path, problem))


def _is_reparse(path):
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return bool(getattr(st, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT) or stat.S_ISLNK(st.st_mode)


def verify_dir_windows(path, run=None, sid=None, owner_fn=None, admin_fn=None):
    if _is_reparse(path):
        raise AgentError("unsafe_dir", "refusing agent directory %s: it is a symlink or junction" % path)
    sid = sid or current_sid(run)
    verify_owner_windows(path, sid, owner_fn, admin_fn)
    bad = acl_violations(read_dir_sddl(path, run), sid)
    if bad:
        raise AgentError("unsafe_dir", "refusing agent directory %s: its ACL %s" % (path, "; ".join(bad)))


def prepare_dir_windows(path, run=None):
    sid = current_sid(run)
    if not os.path.lexists(path):
        os.makedirs(path)
        lock_dir_windows(path, sid, run)
    verify_dir_windows(path, run, sid)


def prepare_dir(path, run=None):
    if IS_WINDOWS:
        prepare_dir_windows(path, run)
    else:
        prepare_dir_posix(path)


def check_dir(path, run=None):
    if IS_WINDOWS:
        if not os.path.lexists(path):
            raise AgentError("agent_unavailable", "no agent directory at %s (is `desktop serve` running?)" % path)
        verify_dir_windows(path, run)
    else:
        check_dir_posix(path)


# -- peer identity -------------------------------------------------------------

def peer_uid(sock):
    """The uid of the process on the other end of an AF_UNIX socket, read by
    the kernel. Raises AgentError when this OS offers no way to read it."""
    try:
        if sys.platform.startswith("linux"):
            data = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            return struct.unpack("3i", data)[1]
        if sys.platform == "darwin" or "bsd" in sys.platform:
            # struct xucred { u_int cr_version; uid_t cr_uid; short cr_ngroups; gid_t cr_groups[16]; }
            data = sock.getsockopt(0, 1, 76)  # SOL_LOCAL, LOCAL_PEERCRED
            return struct.unpack("=II", data[:8])[1]
    except OSError as e:
        raise AgentError("peer_unverifiable", "could not read the peer's uid: %s" % e)
    raise AgentError("peer_unverifiable", "no peer-credential check on %s" % sys.platform)


# -- privilege ---------------------------------------------------------------

def is_privileged():
    if IS_WINDOWS:
        import ctypes
        try:
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except (AttributeError, OSError):
            return False
    return os.geteuid() == 0


# -- token -------------------------------------------------------------------

def write_token(d):
    """A fresh 256-bit token in an owner-only file. Written to a private temp
    file in the same directory and moved into place with os.replace, so a
    reader never sees a partial token and a planted file or symlink at the
    final name is replaced, not followed."""
    token = secrets.token_hex(TOKEN_BYTES)
    fd, tmp = tempfile.mkstemp(prefix=".token-", suffix=".tmp", dir=d)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(token.encode("ascii"))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, token_path(d))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return token


def read_token(d):
    path = token_path(d)
    try:
        st = os.lstat(path)
    except OSError:
        raise AgentError("agent_unavailable", "no token file at %s (is `desktop serve` running?)" % path)
    if not IS_WINDOWS:
        problem = stat_problem(st, os.getuid(), want_dir=False)
        if problem or not stat.S_ISREG(st.st_mode):
            raise AgentError("unsafe_token", "refusing token file %s: it %s" % (path, problem or "is not a regular file"))
    if IS_WINDOWS:
        verify_owner_windows(path, current_sid())
    if st.st_size != TOKEN_BYTES * 2:
        raise AgentError("unsafe_token", "refusing token file %s: unexpected size %d" % (path, st.st_size))
    with open(path, "rb") as f:
        return f.read().decode("ascii", "replace")


# -- log -----------------------------------------------------------------------

class RequestLog(object):
    """One line per request. Only fixed fields go in: time, peer uid, outcome,
    the subcommand name when it is on the allowlist, argument count, exit code,
    milliseconds. Never argument text."""

    def __init__(self, path, clock=time.time):
        self.path, self.clock = path, clock
        try:
            if os.path.getsize(path) > MAX_LOG_BYTES:
                os.replace(path, path + ".1")
        except OSError:
            pass

    def line(self, **fields):
        ts = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(self.clock()))
        parts = [ts] + ["%s=%s" % (k, fields[k]) for k in fields if fields[k] is not None]
        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0)
            fd = os.open(self.path, flags, 0o600)
            with os.fdopen(fd, "ab") as f:
                f.write((" ".join(parts) + "\n").encode("ascii", "replace"))
        except OSError:
            pass


# -- the server --------------------------------------------------------------

def _read_line(conn, limit, timeout, clock=time.monotonic):
    """One newline-terminated line, at most `limit` bytes, within `timeout`
    seconds in total. -> bytes, or raises AgentError."""
    deadline = clock() + timeout
    buf = b""
    while b"\n" not in buf:
        left = deadline - clock()
        if left <= 0:
            raise AgentError("read_timeout", "request not received within %.0f seconds" % timeout)
        conn.settimeout(left)
        try:
            chunk = conn.recv(4096)
        except socket.timeout:
            raise AgentError("read_timeout", "request not received within %.0f seconds" % timeout)
        except OSError as e:
            raise AgentError("read_error", "read failed: %s" % e)
        if not chunk:
            raise AgentError("bad_request", "connection closed before a full request line")
        buf += chunk
        if len(buf) > limit + 1 and b"\n" not in buf[:limit + 1]:
            raise AgentError("request_too_large", "request exceeds %d bytes" % limit)
    line = buf.split(b"\n", 1)[0]
    if len(line) > limit:
        raise AgentError("request_too_large", "request exceeds %d bytes" % limit)
    return line


def token_matches(supplied, expected):
    """Constant-time token check. The supplied value must be an ASCII str of
    exactly the token's length before it is encoded: a lone surrogate such as
    "\\ud800" cannot be encoded and must not raise out of the request handler."""
    if not isinstance(supplied, str) or len(supplied) != TOKEN_BYTES * 2 or not supplied.isascii():
        return False
    return hmac.compare_digest(supplied.encode("ascii"), expected.encode("ascii"))


def validate_request(req):
    """The shape of an authenticated request -> ("run", argv) | ("ping", None) |
    ("stop", None), or raises AgentError. Never called before the token matched."""
    if not isinstance(req, dict):
        raise AgentError("bad_request", "request must be a JSON object")
    op = req.get("op", "run")
    if op in ("ping", "stop"):
        return op, None
    if op != "run":
        raise AgentError("bad_request", "unknown op")
    argv = req.get("argv")
    if not isinstance(argv, list) or not argv or len(argv) > MAX_ARGV:
        raise AgentError("bad_request", "argv must be a non-empty list of at most %d strings" % MAX_ARGV)
    for a in argv:
        if not isinstance(a, str) or "\x00" in a:
            raise AgentError("bad_request", "argv entries must be strings without NUL")
    if argv[0] not in ALLOWED:
        raise AgentError("not_allowed", "this subcommand is not available through the agent")
    return "run", argv


def _async_raise(ident, exc):
    """Raise `exc` inside the thread `ident` at its next bytecode; exc=None
    clears one that is pending."""
    ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(ident), None if exc is None else ctypes.py_object(exc))


_INTERRUPTED = {"ok": False, "reason": "interrupted",
                "error": "the command was interrupted (stop, signal, or the time limit)"}


class Job(object):
    """An authenticated `run` request waiting for the single runner."""

    def __init__(self, conn, argv, uid, started):
        self.conn, self.argv, self.uid, self.started = conn, argv, uid, started
        self.done = threading.Event()


class Agent(object):
    def __init__(self, directory, runner, idle=DEFAULT_IDLE, peer_uid_fn=None,
                 clock=time.monotonic, log=None):
        self.dir = directory
        self.runner = runner
        self.idle = idle
        self.peer_uid_fn = peer_uid_fn if peer_uid_fn is not None else (None if IS_WINDOWS else peer_uid)
        self.clock = clock
        self._log = log  # built lazily: the log file must not be touched before prepare_dir verified the directory
        self.token = None
        self.stop_event = threading.Event()
        self._closed = threading.Event()  # set once serve_forever has finished
        self.srv = None
        self.last_activity = clock()
        self.uid = None if IS_WINDOWS else os.getuid()
        self.jobs = queue.Queue()
        # Jobs put on the queue and not yet taken by the runner. Changed only under
        # self._lock. The queue's own mutex is NEVER touched while self._lock is held:
        # a signal handler takes self._lock on the thread that may be inside jobs.get()
        # holding that mutex, so the two orders together deadlock.
        self._queued = 0
        self._accept_logged = None  # monotonic time of the last accept_error log line
        # Re-entrant: a signal handler runs on the main thread, possibly while
        # that same thread already holds this lock, and must not wait on itself.
        self._lock = threading.RLock()
        self._unauth = 0
        self._busy_thread = None  # ident of the thread running a command, else None
        self._busy_gen = None     # generation of the command running now
        self._gen = 0             # counts commands; ties a timer or a stop to one command
        self._interrupted_gen = 0  # generation that already got its one interrupt
        self._lock_fd = None      # the single-instance lock, held from start() to cleanup()
        self._sock_id = None      # (st_dev, st_ino) of the socket this instance bound

    @property
    def log(self):
        if self._log is None:
            self._log = RequestLog(log_path(self.dir))
        return self._log

    @log.setter
    def log(self, value):
        self._log = value

    @property
    def busy(self):
        return self._busy_thread is not None

    # startup ----------------------------------------------------------------

    def _clear_stale(self):
        path = sock_path(self.dir)
        try:
            st = os.lstat(path)
        except OSError:
            return
        if not IS_WINDOWS:
            problem = stat_problem(st, self.uid, want_dir=False, strict_mode=False)
            if problem or not stat.S_ISSOCK(st.st_mode):
                raise AgentError("unsafe_dir", "refusing to replace %s: it %s" % (
                    path, problem or "is not a socket"))
        probe = unix_socket()
        probe.settimeout(2.0)
        try:
            unix_connect(probe, path)
        except (ConnectionRefusedError, FileNotFoundError):
            pass  # nobody listens: stale
        except OSError as e:
            # Anything else (including a timeout) is "cannot prove nobody listens".
            raise AgentError("already_running", "cannot confirm %s is stale (%s); not removing it" % (path, e))
        else:
            raise AgentError("already_running", "an agent is already listening on %s" % path)
        finally:
            probe.close()
        os.unlink(path)

    def _acquire_instance_lock(self):
        """Exclusive single-instance lock, taken before anything is bound. A
        second `serve` stops here with already_running without touching the
        first one's socket, token or log."""
        fd = _open_lock_file(self.dir)
        try:
            if not IS_WINDOWS:
                try:
                    os.fchmod(fd, 0o600)  # a file we own with loose bits heals; one we do not own is refused below
                except OSError:
                    pass
                problem = stat_problem(os.fstat(fd), self.uid, want_dir=False)
                if problem:
                    raise AgentError("unsafe_dir", "refusing lock file %s: it %s" % (lock_path(self.dir), problem))
            for i in range(LOCK_TRIES):
                if _try_lock(fd, lock_path(self.dir)):
                    self._lock_fd = fd
                    return
                if i + 1 < LOCK_TRIES:
                    time.sleep(LOCK_RETRY_WAIT)
            raise AgentError("already_running", "another agent holds %s" % lock_path(self.dir))
        except BaseException:
            os.close(fd)
            raise

    def _bind(self):
        """Bind a fresh socket to the agent socket path and start listening at
        once, so no other process can ever see it bound but refusing
        connections. Remembers which file it made. -> the listening socket."""
        srv = unix_socket()
        old = os.umask(0o077) if not IS_WINDOWS else None
        try:
            unix_bind(srv, sock_path(self.dir))
            st = os.lstat(sock_path(self.dir))
            self._sock_id = (st.st_dev, st.st_ino)
            srv.listen(8)
        except BaseException:
            srv.close()
            raise
        finally:
            if old is not None:
                os.umask(old)
        return srv

    def start(self):
        """Verify the directory, take the single-instance lock, then BIND AND
        LISTEN FIRST. With the lock held no other agent is alive here, so a
        socket that is in the way is stale (it is still probed, for agents that
        predate the lock) and is replaced. The token is written only after the
        bind won, and any failure after that removes only what we made."""
        path = sock_path(self.dir)
        check_socket_path_length(path)
        prepare_dir(self.dir)
        try:
            self._acquire_instance_lock()
            try:
                self.srv = self._bind()
            except AgentError:
                raise
            except OSError as e:
                if not os.path.lexists(path):
                    raise AgentError("bind_failed", "could not bind %s: %s" % (path, e))
                self._clear_stale()  # raises already_running when something answers
                try:
                    self.srv = self._bind()
                except OSError as e2:
                    raise AgentError("already_running", "could not bind %s: %s" % (path, e2))
            if not IS_WINDOWS:
                os.chmod(path, 0o600)
            self.srv.settimeout(ACCEPT_POLL)
            self.token = write_token(self.dir)
            self.log  # build the request log now that the directory is verified
            self.last_activity = self.clock()
        except BaseException:
            self.cleanup()
            raise

    def cleanup(self):
        """Remove what THIS instance made, and only that: the socket if it is
        still the file we bound, the token if it still holds our token. An
        instance that never bound, or that lost its files to a newer one,
        leaves the live instance's files alone. Safe to call twice."""
        if self.srv is not None:
            try:
                self.srv.close()
            except OSError:
                pass
        sid, self._sock_id = self._sock_id, None
        if sid is not None:
            try:
                st = os.lstat(sock_path(self.dir))
                if (st.st_dev, st.st_ino) == sid:
                    os.unlink(sock_path(self.dir))
            except OSError:
                pass
        token = self.token
        if token:
            try:
                with open(token_path(self.dir), "rb") as f:
                    mine = hmac.compare_digest(f.read(len(token) + 1), token.encode("ascii"))
                if mine:
                    os.unlink(token_path(self.dir))
            except OSError:
                pass
        fd, self._lock_fd = self._lock_fd, None
        if fd is not None:
            _unlock(fd)
            os.close(fd)

    # serving ----------------------------------------------------------------

    def _refuse(self, conn, err, uid=None):
        self.log.line(uid=uid, req="refused", reason=err.reason)
        self._send(conn, {"ok": False, "reason": err.reason, "error": err.message})

    def _send(self, conn, obj):
        data = (json.dumps(obj) + "\n").encode("utf-8")
        try:
            conn.settimeout(WRITE_TIMEOUT)
            conn.sendall(data)
        except OSError:
            pass

    def _authenticate(self, conn):
        """Peer check, read, parse, token, shape. -> (uid, op, argv), or None
        after replying with a refusal. Only a request that passed ALL of it
        counts as activity."""
        uid = None
        if self.peer_uid_fn is not None:
            try:
                uid = self.peer_uid_fn(conn)
            except AgentError as e:
                self._refuse(conn, e)
                return None
            if uid != self.uid:
                self._refuse(conn, AgentError("wrong_user", "peer uid is not the agent's user"), uid)
                return None
        try:
            line = _read_line(conn, MAX_REQUEST, READ_TIMEOUT)
            try:
                req = json.loads(line.decode("utf-8"))
            except (ValueError, RecursionError):  # bad UTF-8, bad JSON, or nested too deep
                raise AgentError("bad_request", "request is not valid JSON")
            supplied = req.get("token") if isinstance(req, dict) else None
            if not token_matches(supplied, self.token):
                raise AgentError("bad_token", "missing or wrong token")
            op, argv = validate_request(req)
        except AgentError as e:
            self._refuse(conn, e, uid)
            return None
        self.last_activity = self.clock()
        return uid, op, argv

    def _answer_simple(self, conn, uid, op):
        if op == "ping":
            self._send(conn, {"ok": True, "pid": os.getpid()})
            self.log.line(uid=uid, req="ping")
        else:
            self._send(conn, {"ok": True, "stopping": True})
            self.log.line(uid=uid, req="stop")
            self.stop_event.set()
            self.interrupt_runner()  # a stop also ends a command that is still running

    def _begin_job(self, ident):
        """Mark this thread as running a command. -> the command's generation."""
        with self._lock:
            self._gen += 1
            self._busy_thread = ident
            self._busy_gen = self._gen
            return self._gen

    def _end_job(self, ident, timer):
        """Stop the timer, mark the thread idle and clear any interrupt that was
        sent but has not landed yet, so it cannot hit the next command or the
        serve loop. An interrupt that lands while this runs is absorbed: only
        one is ever sent per command (see _request_interrupt), so the retry
        happens at most once."""
        while True:
            try:
                if timer is not None:
                    timer.cancel()
                with self._lock:
                    self._busy_thread = None
                    self._busy_gen = None
                    _async_raise(ident, None)
                return
            except KeyboardInterrupt:
                continue

    def _timeout_interrupt(self, gen):
        """The time limit of command `gen`. A no-op once that command is over,
        even when the next one is already running on the same thread."""
        self.interrupt_runner(gen)

    def _run_job(self, job, ident, state):
        """begin, run, end. `state` keeps what the caller needs if an interrupt
        escapes from anywhere in here: the timer to stop and, once the command
        has finished, its result."""
        try:
            gen = self._begin_job(ident)
            state["timer"] = threading.Timer(MAX_COMMAND_SECONDS, functools.partial(self._timeout_interrupt, gen))
            state["timer"].daemon = True
            state["timer"].start()
            code, out, err = self.runner(list(job.argv))
            state["result"] = ({"ok": True, "exit": code, "stdout": out, "stderr": err}, "exit=%s" % code)
        except KeyboardInterrupt:
            if state["result"] is None:  # an interrupt after the command finished keeps its result
                state["result"] = (_INTERRUPTED, "interrupted")
        except Exception as e:  # the command crashed; say so, do not leak a traceback
            state["result"] = ({"ok": False, "reason": "command_failed",
                                "error": "the command raised %s inside the agent" % type(e).__name__},
                               "error=%s" % type(e).__name__)
        self._end_job(ident, state["timer"])

    def _execute(self, job):
        """Run one job on the calling thread (the only runner). Always sends a
        reply and sets job.done."""
        ident = threading.get_ident()
        state = {"timer": None, "result": None}
        try:
            try:
                self._run_job(job, ident, state)
            except KeyboardInterrupt:
                # The one interrupt of this command landed outside _run_job's own
                # handlers (after the runner returned, before the bookkeeping).
                # Finish the bookkeeping; keep the command's result if it had one.
                self._end_job(ident, state["timer"])
                if state["result"] is None:
                    state["result"] = (_INTERRUPTED, "interrupted")
            reply, outcome = state["result"]
            if len(json.dumps(reply)) > MAX_REPLY:
                reply = {"ok": False, "reason": "reply_too_large",
                         "error": "the command's output is over %d bytes" % MAX_REPLY}
            self._send(job.conn, reply)
            self.log.line(uid=job.uid, req="run", cmd=job.argv[0], argc=len(job.argv), result=outcome,
                          ms=int((time.time() - job.started) * 1000))
        finally:
            self.last_activity = self.clock()
            job.done.set()

    def _request_interrupt(self, gen=None):
        """Interrupt the command running now, at most ONCE per command. With
        `gen`, only if that command is still the one running (a stale timer
        or a late stop is then a no-op). -> (a command is running, the caller
        is that command's own thread and must raise KeyboardInterrupt itself).
        """
        with self._lock:
            ident = self._busy_thread
            if ident is None or (gen is not None and gen != self._busy_gen):
                return False, False
            if self._interrupted_gen == self._busy_gen:
                return True, False
            self._interrupted_gen = self._busy_gen
            if ident == threading.get_ident():
                return True, True
            _async_raise(ident, KeyboardInterrupt)
            return True, False

    def interrupt_runner(self, gen=None):
        """End the command running now (KeyboardInterrupt inside the runner
        thread; it lands at the next bytecode, so a long C call finishes first
        and the commands here sleep in short steps). -> True when one was running."""
        running, raise_here = self._request_interrupt(gen)
        if raise_here:
            raise KeyboardInterrupt
        return running

    def handle_signal(self, signum, frame):
        """SIGTERM, SIGINT, SIGBREAK. Sets the stop event AND ends a command
        that is running, so Ctrl-C, `kill` and `serve --stop` cannot be
        outlived by a spinning command. In the usual case this runs on the
        runner's own thread, which then gets the KeyboardInterrupt right here;
        otherwise it is injected into the runner. The lock is re-entrant, so
        a signal landing while this thread holds it cannot deadlock."""
        self.stop_event.set()
        self.interrupt_runner()

    def handle(self, conn):
        """Serve one connection start to finish on the calling thread (used by
        tests and by the per-connection threads for everything but the run)."""
        try:
            auth = self._authenticate(conn)
            if auth is None:
                return
            uid, op, argv = auth
            if op in ("ping", "stop"):
                self._answer_simple(conn, uid, op)
            else:
                self._execute(Job(conn, argv, uid, time.time()))
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _enqueue(self, job):
        """Reserve a place under the lock (counter only), then put outside it.
        -> False when MAX_QUEUED runs are already waiting."""
        with self._lock:
            if self._queued >= MAX_QUEUED:
                return False
            self._queued += 1
        try:
            self.jobs.put(job)
        except BaseException:
            with self._lock:
                self._queued -= 1
            raise
        return True

    def _dequeue(self, timeout=None):
        """Take the next job (queue.Empty when none). The counter is adjusted after
        the queue call returned, under the lock, never inside it."""
        job = self.jobs.get_nowait() if timeout is None else self.jobs.get(timeout=timeout)
        with self._lock:
            self._queued -= 1
        return job

    def _connection_thread(self, conn):
        """One short-lived thread per accepted connection: it authenticates,
        and a `run` is queued for the single runner (the thread waits so the
        socket stays open until the reply is sent)."""
        try:
            try:
                auth = self._authenticate(conn)
            finally:
                with self._lock:
                    self._unauth -= 1
            if auth is None:
                return
            uid, op, argv = auth
            if op in ("ping", "stop"):
                self._answer_simple(conn, uid, op)
                return
            job = Job(conn, argv, uid, time.time())
            full = not self._enqueue(job)
            if full:
                self._refuse(conn, AgentError(
                    "busy", "%d commands are already waiting for this agent; try again shortly" % MAX_QUEUED), uid)
                return
            while not job.done.wait(0.2):
                if self._closed.is_set():  # the loop ended after this job was queued
                    self._send(conn, {"ok": False, "reason": "agent_stopping", "error": "the agent is stopping"})
                    return
        except Exception as e:  # one bad peer must never end the agent
            try:
                self.log.line(req="handler_error", error=type(e).__name__)
            except Exception:
                pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _log_accept_error(self, exc):
        now = time.monotonic()
        if self._accept_logged is not None and now - self._accept_logged < ACCEPT_LOG_EVERY:
            return
        self._accept_logged = now
        try:
            self.log.line(req="accept_error", error=type(exc).__name__)
        except Exception:
            pass

    def _accept_loop(self):
        while not self.stop_event.is_set():
            try:
                conn = unix_accept(self.srv)
            except socket.timeout:
                continue
            except Exception as e:
                # EMFILE, ECONNABORTED and friends are momentary, and nothing else may end
                # the acceptor silently either: say so (rate limited, type name only),
                # back off and keep serving.
                self._log_accept_error(e)
                if self.stop_event.wait(ACCEPT_RETRY):
                    break
                continue
            with self._lock:
                if self._unauth >= MAX_UNAUTH:
                    drop = True
                else:
                    drop = False
                    self._unauth += 1
            if drop:
                try:
                    conn.close()
                except OSError:
                    pass
                continue
            try:
                threading.Thread(target=self._connection_thread, args=(conn,), daemon=True).start()
            except Exception:  # no thread to be had: give the slot back, drop this peer, keep accepting
                with self._lock:
                    self._unauth -= 1
                try:
                    conn.close()
                except OSError:
                    pass

    def serve_forever(self):
        acceptor = threading.Thread(target=self._accept_loop, daemon=True)
        acceptor.start()
        try:
            while not self.stop_event.is_set():
                if self.clock() - self.last_activity > self.idle:
                    self.log.line(req="idle_exit", idle_seconds=int(self.idle))
                    break
                try:
                    job = self._dequeue(ACCEPT_POLL)
                except queue.Empty:
                    continue
                try:
                    self._execute(job)
                except KeyboardInterrupt:
                    # An interrupt that escaped _execute must not end the agent
                    # or leave this client without a reply.
                    if not job.done.is_set():
                        self._send(job.conn, {"ok": False, "reason": "interrupted",
                                              "error": "the command was interrupted (stop, signal, or the time limit)"})
                        job.done.set()
        except KeyboardInterrupt:
            pass  # a signal that landed between commands: just stop
        finally:
            self.stop_event.set()
            acceptor.join(ACCEPT_POLL * 4 + 1)
            while True:  # anything still queued gets a clean refusal, not a hang
                try:
                    job = self._dequeue()
                except queue.Empty:
                    break
                self._send(job.conn, {"ok": False, "reason": "agent_stopping", "error": "the agent is stopping"})
                job.done.set()
            self._closed.set()
            self.cleanup()


def harden_process(directory):
    """After the directory was verified: owner-only umask for every file a
    command creates, and the verified directory as the working directory, so a
    relative path in a request cannot land somewhere arbitrary."""
    if not IS_WINDOWS:
        os.umask(0o077)
    os.chdir(directory)


def serve(runner, directory=None, idle=DEFAULT_IDLE, allow_privileged=False, announce=None,
          install_signals=True, privileged=None, agent_factory=None, harden=False):
    """Run the agent in the foreground until stopped, idle, or signalled.
    Returns the exit code."""
    if not (0 < idle <= MAX_IDLE):
        raise AgentError("bad_idle", "--idle-timeout must be between 1 and %d seconds" % MAX_IDLE)
    if (privileged if privileged is not None else is_privileged()) and not allow_privileged:
        raise AgentError(
            "privileged", "refusing to run as root, Administrator or SYSTEM: the agent drives the "
            "desktop and a privileged one is a bigger prize. Run it as your normal user, or pass "
            "--allow-privileged if you really mean it.")
    check_override_dir(directory)
    d = directory or default_dir()
    agent = (agent_factory or Agent)(d, runner, idle=idle)
    agent.start()
    try:
        if harden:
            harden_process(d)
        if install_signals and threading.current_thread() is threading.main_thread():
            stop = agent.handle_signal
            for name in ("SIGTERM", "SIGINT", "SIGBREAK"):
                if hasattr(signal, name):
                    try:
                        signal.signal(getattr(signal, name), stop)
                    except (ValueError, OSError):
                        pass
        agent.log.line(req="start", pid=os.getpid(), idle_seconds=int(idle))
        if announce:
            announce({"serving": True, "socket": sock_path(d), "pid": os.getpid(),
                      "idleTimeoutSeconds": idle, "tokenFile": token_path(d)})
    except BaseException:  # e.g. announce hit a closed pipe: leave no stale socket or token
        agent.cleanup()
        raise
    agent.serve_forever()
    agent.log.line(req="stop_done")
    return 0


# -- the client --------------------------------------------------------------

def _connect(d, timeout):
    path = sock_path(d)
    s = unix_socket()
    try:
        s.settimeout(timeout)  # before the connect: a full backlog can block it on some systems
        unix_connect(s, path)
    except (FileNotFoundError, ConnectionRefusedError):
        s.close()
        raise AgentError("agent_unavailable", "no agent is listening on %s (start one with `desktop serve`)" % path)
    except OSError as e:
        s.close()
        raise AgentError("agent_unavailable", "could not connect to %s: %s" % (path, e))
    return s


def _exchange(request, d=None, timeout=600.0, run=None, peer_uid_fn=None):
    check_override_dir(d)
    d = d or default_dir()
    check_dir(d, run)
    token = read_token(d)
    if IS_WINDOWS and os.path.lexists(sock_path(d)):
        verify_owner_windows(sock_path(d), current_sid(run))
    s = _connect(d, 10.0)
    try:
        if not IS_WINDOWS:
            # The listener must be a process of mine before I hand it the token.
            fn = peer_uid_fn or peer_uid
            if fn(s) != os.getuid():
                raise AgentError("wrong_user", "the socket at %s is served by another user; not sending the token" % sock_path(d))
        req = dict(request)
        req["token"] = token
        data = (json.dumps(req) + "\n").encode("utf-8")
        if len(data) > MAX_REQUEST:
            raise AgentError("request_too_large", "request exceeds %d bytes" % MAX_REQUEST)
        s.settimeout(WRITE_TIMEOUT)
        s.sendall(data)
        raw = _read_line(s, MAX_REPLY + 1024, timeout)
    finally:
        s.close()
    try:
        return json.loads(raw.decode("utf-8"))
    except ValueError:
        raise AgentError("bad_reply", "the agent sent something that is not JSON")


def call(argv, d=None, timeout=600.0, run=None, peer_uid_fn=None):
    """Run argv (a subcommand and its arguments) through the agent.
    -> (exit_code, stdout, stderr). Raises AgentError on any refusal."""
    reply = _exchange({"op": "run", "argv": list(argv)}, d, timeout, run, peer_uid_fn)
    if not reply.get("ok"):
        raise AgentError(reply.get("reason", "agent_error"), reply.get("error", "the agent refused the request"))
    return int(reply["exit"]), reply.get("stdout", ""), reply.get("stderr", "")


def stop(d=None, run=None):
    reply = _exchange({"op": "stop"}, d, 15.0, run)
    if not reply.get("ok"):
        raise AgentError(reply.get("reason", "agent_error"), reply.get("error", "refused"))
    return reply


def ping(d=None, run=None):
    reply = _exchange({"op": "ping"}, d, 15.0, run)
    if not reply.get("ok"):
        raise AgentError(reply.get("reason", "agent_error"), reply.get("error", "refused"))
    return reply


def run_client(argv, auto=False):
    """Front end for `desktop --via-agent ...`: send argv, mirror the agent's
    stdout, stderr and exit code, and exit. With auto=True and no agent
    running, say so on stderr and return False so the caller runs the command
    directly. A refusal is never turned into a direct run, and neither is a
    refused connection while a live agent holds the single-instance lock (a
    saturated agent also refuses; running directly then could overlap its
    command). An agent that predates the lock cannot be told from a stale
    socket, so for that one the old behaviour stands."""
    try:
        code, out, err = call(argv)
    except AgentError as e:
        if auto and e.reason == "agent_unavailable":
            alive = agent_process_alive()
            if alive is True:
                e = AgentError("agent_busy", "an agent is running but did not accept the connection (busy); "
                                             "not running directly, try again shortly")
            elif alive is None:
                e = AgentError("agent_unverified", "could not check whether an agent is running (%s); not "
                                                   "running directly" % e.message)
            else:
                sys.stderr.write("desktop: no agent running, running directly (%s)\n" % e.message)
                return False
        sys.stdout.write(json.dumps(e.as_dict()) + "\n")
        sys.exit(1)
    sys.stdout.write(out)
    sys.stdout.flush()
    sys.stderr.write(err)
    sys.exit(code)
