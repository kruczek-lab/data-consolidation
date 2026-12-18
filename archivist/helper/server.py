"""Unix-socket server for the root helper (``archivist helper``).

One JSON request per line, one JSON response per line. Only root and the
``archivist`` service user may connect (checked with SO_PEERCRED).
"""

from __future__ import annotations

import grp
import json
import logging
import os
import pwd
import shutil
import socket
import socketserver
import struct

from archivist.config import Config
from archivist.helper.service import HelperService

log = logging.getLogger("archivist.helper")
MAX_REQUEST = 64 * 1024


class _Handler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        creds = self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        pid, uid, _gid = struct.unpack("3i", creds)
        if uid not in self.server.allowed_uids:  # type: ignore[attr-defined]
            self._send({"ok": False, "error": "not allowed"})
            log.warning("refused connection from uid %s (pid %s)", uid, pid)
            return
        while True:
            line = self.rfile.readline(MAX_REQUEST + 1)
            if not line:
                return
            if len(line) > MAX_REQUEST:
                self._send({"ok": False, "error": "request too large"})
                return
            try:
                req = json.loads(line)
            except json.JSONDecodeError:
                self._send({"ok": False, "error": "bad JSON"})
                continue
            log.info("uid %s: %s %s", uid, req.get("cmd"), {k: v for k, v in (req.get("args") or {}).items()})
            resp = self.server.service.handle(req)  # type: ignore[attr-defined]
            if not resp.get("ok"):
                log.warning("%s failed: %s", req.get("cmd"), resp.get("error"))
            self._send(resp)

    def _send(self, obj: dict) -> None:
        self.wfile.write(json.dumps(obj).encode() + b"\n")
        self.wfile.flush()


class _Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def systemd_run() -> str | None:
    """systemd-run, when systemd runs this machine: FUSE mounts then get a scope of their own, so
    they outlive a restart of the helper (see HelperService._own_scope)."""
    if not os.path.isdir("/run/systemd/system"):
        return None
    return shutil.which("systemd-run")


def serve(cfg: Config, owner: str = "archivist") -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    path = str(cfg.helper_socket)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    allowed = {0}
    gid = None
    try:
        allowed.add(pwd.getpwnam(owner).pw_uid)
        gid = grp.getgrnam(owner).gr_gid
    except KeyError:
        log.warning("user %r not found; only root may use the helper", owner)
    server = _Server(path, _Handler)
    server.service = HelperService(cfg, owner=owner, systemd_run=systemd_run())  # type: ignore[attr-defined]
    server.service.clear_erase_marks()  # type: ignore[attr-defined]
    server.allowed_uids = allowed  # type: ignore[attr-defined]
    os.chmod(path, 0o660)
    if gid is not None:
        os.chown(path, 0, gid)
    log.info("helper listening on %s", path)
    try:
        server.serve_forever()
    finally:
        server.server_close()
