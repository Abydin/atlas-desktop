"""Shared checks for unauthenticated local control ports (CDP, Marionette).

inspect_listener() decides whether the process listening on a port may be
talked to at all, and returns its pid. open_verified() then dials the literal
127.0.0.1 and confirms, after connecting, that the far end of OUR socket
belongs to that same pid, so a listener that was verified is the socket that
was dialled (no verification/connection differential). Both use lsof and ps,
so they exist on macOS and Linux only. Not run on Linux or Windows.

Error text never carries script text or values.
"""

import os
import socket
import subprocess

LOOPBACK = "127.0.0.1"
TIMEOUT = 8


def mac_app_binary_ok(exe, home=None):
    """True when `exe` has the shape of a macOS app's executable
    (`<name>.app/Contents/MacOS/<bin>`) AND lives under /Applications,
    ~/Applications or /System/Applications. The path is normalised first, so
    `..` segments cannot smuggle in another location. This is a LOCATION
    check on the path the process reports. It is not code-signing
    verification: it does not prove the binary is the vendor's."""
    p = os.path.normpath(exe)
    roots = ("/Applications/", "/System/Applications/",
             os.path.join(home or os.path.expanduser("~"), "Applications") + "/")
    return p.startswith(roots) and ".app/Contents/MacOS/" in p


def parse_lsof_listeners(text):
    """lsof -Fpcnu output -> {pid: {"uid": str|None, "names": [str]}}."""
    listeners = {}
    pid = None
    for line in text.splitlines():
        if not line:
            continue
        tag, val = line[0], line[1:]
        if tag == "p":
            pid = val
            listeners.setdefault(pid, {"uid": None, "names": []})
        elif pid is not None and tag == "u":
            listeners[pid]["uid"] = val
        elif pid is not None and tag == "n":
            listeners[pid]["names"].append(val)
    return listeners


def inspect_listener(port, exe_allowed, not_listening, bad_binary, run=None, uid=None):
    """Return (problem, pid). problem is None when the listener on `port` is
    exactly one process, bound ONLY to 127.0.0.1:<port>, owned by this uid,
    whose executable passes exe_allowed(exe). bad_binary is a format string
    taking (port, exe)."""
    run = run or subprocess.run
    uid = str(os.getuid()) if uid is None else str(uid)
    try:
        proc = run(["lsof", "-nP", "-iTCP:%d" % port, "-sTCP:LISTEN", "-Fpcnu"],
                   capture_output=True, text=True, timeout=TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        return "could not inspect the process listening on port %d (lsof failed); refusing" % port, None
    listeners = parse_lsof_listeners(proc.stdout)
    if not listeners:
        return not_listening, None
    if len(listeners) != 1:
        return "refusing: %d different processes are listening on port %d" % (len(listeners), port), None
    pid, info = next(iter(listeners.items()))
    want = "%s:%d" % (LOOPBACK, port)
    if not info["names"] or any(n != want for n in info["names"]):
        return ("refusing: the listener on port %d is not bound to loopback only, exactly %s (%s)"
                % (port, want, ", ".join(info["names"]) or "unknown address")), None
    if info["uid"] != uid:
        return "refusing: the listener on port %d is owned by another user" % port, None
    try:
        ps = run(["ps", "-p", pid, "-o", "comm="], capture_output=True, text=True, timeout=TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        return "could not read the executable of the listener on port %d; refusing" % port, None
    exe = ps.stdout.strip()
    if not exe_allowed(exe):
        return bad_binary % (port, exe or "unknown"), None
    return None, pid


def peer_problem(sock, port, pid, run=None):
    """After connecting: None when the far end of `sock` is 127.0.0.1:<port>
    and lsof says the socket on that end is owned by `pid`, else an error."""
    run = run or subprocess.run
    try:
        if sock.getpeername()[:2] != (LOOPBACK, port):
            return "refusing: connected to an unexpected address"
        local_port = sock.getsockname()[1]
        proc = run(["lsof", "-nP", "-iTCP:%d" % port, "-Fpn"],
                   capture_output=True, text=True, timeout=TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        return "could not confirm who owns the connection on port %d; refusing" % port
    server_end = "%s:%d->%s:%d" % (LOOPBACK, port, LOOPBACK, local_port)
    cur = None
    for line in proc.stdout.splitlines():
        if line[:1] == "p":
            cur = line[1:]
        elif line[:1] == "n" and line[1:] == server_end and cur == str(pid):
            return None
    return ("refusing: the connection on port %d is not owned by the verified process"
            % port)


def open_verified(port, inspect, run=None):
    """inspect() -> (problem, pid) for this port. Returns a connected socket
    to the verified process. Raises PermissionError with a refusal text.
    Nothing is sent here."""
    problem, pid = inspect()
    if problem:
        raise PermissionError(problem)
    sock = socket.create_connection((LOOPBACK, port), timeout=TIMEOUT)
    sock.settimeout(TIMEOUT)
    problem = peer_problem(sock, port, pid, run=run)
    if problem:
        sock.close()
        raise PermissionError(problem)
    return sock
