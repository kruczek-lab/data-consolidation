"""Push notifications through ntfy (https://ntfy.sh or your own server).

Messages carry drive labels only, never file names or paths.
"""

from __future__ import annotations

import base64
import logging
import threading
import urllib.error
import urllib.request

from archivist import db, settings

log = logging.getLogger("archivist.notify")


def _header(value: str) -> str:
    try:
        value.encode("ascii")
        return value
    except UnicodeEncodeError:
        return "=?UTF-8?B?" + base64.b64encode(value.encode()).decode() + "?="


def send_ntfy(url: str, title: str, message: str, *, token: str = "", priority: str = "default",
              tags: str = "", timeout: float = 10) -> tuple[bool, str]:
    headers = {"Title": _header(title), "Priority": priority}
    if tags:
        headers["Tags"] = tags
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=message.encode(), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= resp.status < 300, ""
    except urllib.error.HTTPError as e:
        return False, f"the ntfy server answered {e.code}"
    except (urllib.error.URLError, OSError) as e:
        return False, f"couldn't reach the ntfy server ({getattr(e, 'reason', e)})"


TAGS = {"scan_finished": "white_check_mark", "drive_disconnected": "electric_plug",
        "drive_errors": "warning", "backup_failed": "warning", "copying": "floppy_disk"}


class Notifier:
    """Call as notifier(kind, title, message). Sends in the background; never raises."""

    def __init__(self, db_path, sender=send_ntfy):
        self.db_path = db_path
        self.sender = sender

    def __call__(self, kind: str, title: str, message: str) -> None:
        try:
            conn = db.connect(self.db_path, readonly=True)
            try:
                url = settings.get(conn, "ntfy_url")
                token = settings.get(conn, "ntfy_token")
                enabled = (settings.get(conn, "notify") or {}).get(kind, False)
            finally:
                conn.close()
        except Exception as e:  # noqa: BLE001
            log.warning("notification settings unreadable: %s", e)
            return
        if not url or not enabled:
            return
        prio = "high" if kind in ("drive_errors", "drive_disconnected", "backup_failed") else "default"
        if kind == "copying" and ("full" in title or "stopped" in title or "unplugged" in title):
            prio = "high"

        def go():
            ok, err = self.sender(url, title, message, token=token, priority=prio, tags=TAGS.get(kind, ""))
            if not ok:
                log.warning("notification failed: %s", err)

        threading.Thread(target=go, daemon=True).start()
