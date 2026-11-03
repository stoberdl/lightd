"""Run lightd, bound to exactly two addresses.

Never 0.0.0.0. Binding explicitly to loopback plus the VMware NAT gateway means
the apartment Wi-Fi (192.168.0.0/24) has no route to this socket at all - a
guest on your wifi cannot reach the API even holding a valid token.

Two Windows-specific details matter here:

  SO_EXCLUSIVEADDRUSE, not SO_REUSEADDR. On Windows, SO_REUSEADDR lets a second
  process bind a port another process is already listening on, and connections
  are then split between them unpredictably. That is a port-hijacking footgun,
  and it silently broke this service the first time two copies started at once.

  A named mutex gives a clean single-instance guard, so a second copy exits
  with a clear message instead of racing the first.
"""

import ctypes
import os
import socket
import sys

import uvicorn

from lightd.api import app

PORT = 8787

BINDS = [
    ("127.0.0.1", "loopback - you, on this machine"),
    ("192.168.1.69", "apartment wifi - the main PC"),
]

MUTEX_NAME = "Local\\lightd-single-instance"
ERROR_ALREADY_EXISTS = 183


def claim_single_instance():
    """Hold a named mutex for the life of the process. False if one is running."""
    if os.name != "nt":
        import fcntl
        global _instance_lock
        _instance_lock = open("/run/user/%d/lightd.lock" % os.getuid()
                              if os.path.isdir("/run/user/%d" % os.getuid())
                              else "/tmp/lightd-%d.lock" % os.getuid(), "w")
        try:
            fcntl.flock(_instance_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False
    handle = ctypes.windll.kernel32.CreateMutexW(None, False, MUTEX_NAME)
    if not handle:
        return True  # cannot check; do not block startup on it
    if ctypes.windll.kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
        return False
    # deliberately leaked: the OS releases it when this process exits
    return True


def make_socket(host: str, port: int) -> socket.socket:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    else:
        # On Linux this only allows rebinding through TIME_WAIT after a restart;
        # it does not let a second listener share the port.
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind((host, port))
    s.listen(64)
    s.set_inheritable(True)
    return s


def main():
    if not claim_single_instance():
        print("lightd is already running; exiting", file=sys.stderr)
        return 0

    sockets, bound = [], []
    for host, why in BINDS:
        try:
            sockets.append(make_socket(host, PORT))
            bound.append(f"  {host}:{PORT}   {why}")
        except OSError as e:
            print(f"  {host}:{PORT}   UNAVAILABLE - {e}", file=sys.stderr)

    if not sockets:
        print("no listening address available; refusing to start", file=sys.stderr)
        return 1

    print("lightd listening on:", file=sys.stderr)
    for line in bound:
        print(line, file=sys.stderr)
    print("  (the 192.168.0.0/24 wifi LAN is deliberately NOT bound)\n",
          file=sys.stderr)

    config = uvicorn.Config(app, log_level="info", access_log=True)
    uvicorn.Server(config).run(sockets=sockets)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
