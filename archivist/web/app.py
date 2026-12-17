"""FastAPI app: the JSON API under /api, the Svelte app everywhere else.

Every request passes the same guard:

* the client must be on a private network (192.168.x.x, 10.x.x.x, ...): anything else
  gets 403, even with a valid password;
* every /api call except login needs a session cookie (HttpOnly, SameSite=Strict);
* every state-changing call needs the ``X-Archivist: 1`` header, which browsers won't
  add to cross-site requests, and a matching Origin when one is sent.

The web process never touches hardware. Actions that need it (mounting, SMART) are
written to the catalog and carried out by the worker within a second or two.
"""

from __future__ import annotations

import asyncio
import json
import re
import threading
from pathlib import Path
from urllib.parse import urlparse

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse

from archivist import __version__, db, heartbeat, settings
from archivist.config import Config
from archivist.jobs.queue import queue_job, request as job_request
from archivist.notify import send_ntfy
from archivist.helper import mountopts
from archivist.util import now_iso
from archivist.integrity.cache import KINDS as PREVIEW_KINDS, PreviewCache
from archivist.resolve import choices, engine as resolver, rules as rule_sets, spotcheck
from archivist.web import auth, duplicates, health, music, plan as plan_views, review, views
from archivist.copy import control as copy_control
from archivist.devices import identity
from archivist.archive import control as archive_control, status as archive_status

STATIC = Path(__file__).parent / "static"
LABEL_RE = re.compile(r"^[^\x00-\x1f<>]{1,80}$")
HEX_RE = re.compile(r"^[0-9a-f]{64}$")

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    "Content-Security-Policy": ("default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; "
                                "script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
                                "form-action 'self'"),
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}


class _Conns(threading.local):
    conn = None


def create_app(cfg: Config) -> FastAPI:
    cfg.ensure_dirs()
    db.open_catalog(cfg.db_path).close()   # run migrations once
    app = FastAPI(title="Archivist", version=__version__, docs_url=None, redoc_url=None, openapi_url="/api/openapi.json")
    local = _Conns()
    limiter = auth.RateLimiter()

    def conn():
        if local.conn is None:
            local.conn = db.connect(cfg.db_path)
        return local.conn

    def error(status: int, message: str, **extra):
        raise HTTPException(status_code=status, detail={"error": message, **extra})

    @app.exception_handler(HTTPException)
    async def _http_error(request: Request, exc: HTTPException):
        detail = exc.detail if isinstance(exc.detail, dict) else {"error": str(exc.detail)}
        return JSONResponse(detail, status_code=exc.status_code, headers=getattr(exc, "headers", None))

    # ── guard ───────────────────────────────────────────────────────────────────
    @app.middleware("http")
    async def guard(request: Request, call_next):
        host = request.client.host if request.client else ""
        if not auth.ip_allowed(host, cfg.allow_networks):
            return JSONResponse({"error": "Archivist only answers on your local network."}, status_code=403)
        path = request.url.path
        if path.startswith("/api/"):
            if request.method not in ("GET", "HEAD", "OPTIONS"):
                if request.headers.get("x-archivist") != "1":
                    return JSONResponse({"error": "Missing the X-Archivist request header."}, status_code=403)
                origin = request.headers.get("origin")
                if origin and urlparse(origin).netloc != request.headers.get("host"):
                    return JSONResponse({"error": "Cross-site request refused."}, status_code=403)
            if not path.startswith("/api/auth/"):
                c = conn()
                if not auth.password_set(c):
                    return JSONResponse({"error": "No password is set yet. On the server run: sudo archivist set-password",
                                         "code": "no_password"}, status_code=401)
                if not auth.session_valid(c, request.cookies.get(auth.COOKIE)):
                    return JSONResponse({"error": "Please log in.", "code": "login"}, status_code=401)
        response = await call_next(request)
        for k, v in SECURITY_HEADERS.items():
            response.headers.setdefault(k, v)
        if path.startswith("/api/") and not (path.startswith("/api/preview/") and response.status_code == 200):
            response.headers["Cache-Control"] = "no-store"
        return response

    # ── auth ────────────────────────────────────────────────────────────────────
    @app.get("/api/auth/state")
    def auth_state(request: Request):
        c = conn()
        return {"password_set": auth.password_set(c),
                "logged_in": auth.session_valid(c, request.cookies.get(auth.COOKIE)), "version": __version__}

    @app.post("/api/auth/login")
    def login(request: Request, body: dict = Body(...)):
        c = conn()
        key = request.client.host if request.client else "?"
        wait = limiter.retry_after(key)
        if wait:
            raise HTTPException(429, detail={"error": f"Too many attempts. Try again in {wait} seconds."},
                                headers={"Retry-After": str(wait)})
        if not auth.password_set(c):
            error(401, "No password is set yet. On the server run: sudo archivist set-password", code="no_password")
        if not auth.verify_password(settings.get(c, settings.PASSWORD_KEY), str(body.get("password") or "")):
            limiter.failed(key)
            error(401, "That password isn't right.")
        limiter.reset(key)
        token = auth.create_session(c, request.headers.get("user-agent", ""))
        resp = JSONResponse({"ok": True})
        resp.set_cookie(auth.COOKIE, token, max_age=auth.SESSION_DAYS * 86400, httponly=True, samesite="strict",
                        secure=request.url.scheme == "https", path="/")
        return resp

    @app.post("/api/auth/logout")
    def logout(request: Request):
        auth.end_session(conn(), request.cookies.get(auth.COOKIE))
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(auth.COOKIE, path="/")
        return resp

    # ── home, drives, devices ───────────────────────────────────────────────────
    @app.get("/api/status")
    def status():
        return views.status(conn(), cfg)

    @app.get("/api/drives")
    def drives():
        return {"drives": views.drives(conn()), "devices": views.devices(conn())}

    @app.get("/api/drives/{vid}")
    def drive(vid: int):
        d = views.drive_detail(conn(), vid)
        if not d:
            error(404, "No such drive.")
        return d

    @app.patch("/api/drives/{vid}")
    def update_drive(vid: int, body: dict = Body(...)):
        c = conn()
        if not db.fetch_one(c, "SELECT id FROM volume WHERE id=?", (vid,)):
            error(404, "No such drive.")
        with db.tx(c):
            if "label" in body:
                label = str(body["label"]).strip()
                if not LABEL_RE.match(label):
                    error(400, "Give the drive a name of 1 to 80 characters.")
                c.execute("UPDATE volume SET label=? WHERE id=?", (label, vid))
            if "notes" in body:
                c.execute("UPDATE volume SET notes=? WHERE id=?", (str(body["notes"])[:2000], vid))
            if "codepage" in body:
                cp = str(body["codepage"] or "").strip()
                if cp and not cp.isdigit():
                    error(400, "The codepage is a number, such as 437 or 850.")
                c.execute("UPDATE volume SET codepage=? WHERE id=?", (cp or None, vid))
            if "include_system" in body:
                c.execute("UPDATE volume SET include_system=? WHERE id=?", (int(bool(body["include_system"])), vid))
        return views.drive_detail(c, vid)

    @app.post("/api/drives/{vid}/scan")
    def scan(vid: int, body: dict = Body(default={})):
        c = conn()
        card = next((d for d in views.drives(c) if d["id"] == vid), None)
        if not card or card["role"] != "source":
            error(404, "No such source drive.")
        kind = body.get("kind", "full")
        if kind not in ("full", "inventory", "hash"):
            error(400, "kind must be full, inventory or hash")
        if card["health"]["verdict"] in ("caution", "at_risk") and kind != "inventory" and not body.get("confirm_unhealthy"):
            error(409, f"{card['health']['summary']}. A deep scan reads every file, which is hard on a failing drive. "
                       "Imaging it with ddrescue first reads it only once, start to finish. Scan anyway?",
                  needs_confirmation=True)
        params = {"retry_errors": True} if body.get("retry_errors") else {}
        with db.tx(c):
            if kind == "full":
                jid = queue_job(c, "inventory", vid, then_kind="hash")
            else:
                jid = queue_job(c, kind, vid, params=params)
        return {"job_id": jid}

    @app.post("/api/devices/{kname}/register")
    def register(kname: str, body: dict = Body(...)):
        c = conn()
        row = db.fetch_one(c, "SELECT * FROM attached_device WHERE kname=?", (kname,))
        if not row or row["match_state"] not in ("new", "ambiguous"):
            error(409, "That drive isn't waiting to be registered.")
        label = str(body.get("label") or "").strip()
        if not LABEL_RE.match(label):
            error(400, "Give the drive a name of 1 to 80 characters.")
        if db.fetch_one(c, "SELECT id FROM volume WHERE label=?", (label,)):
            error(409, "Another drive already has that name.")
        cp = str(body.get("codepage") or "").strip() or None
        if cp and not cp.isdigit():
            error(400, "The codepage is a number, such as 437 or 850.")
        info = json.loads(row["info"])
        with db.tx(c):
            cur = c.execute("INSERT INTO volume (label, fs_type, fs_uuid, fs_label, part_uuid, size_bytes, fingerprint, codepage, "
                            "identity_state, created_at) VALUES (?,?,?,?,?,?,?,?, 'confirmed', ?)",
                            (label, info.get("fstype"), info.get("uuid"), info.get("label"), info.get("partuuid"),
                             info.get("size"), json.dumps(info.get("fingerprint") or {}), cp, now_iso()))
            c.execute("UPDATE attached_device SET match_state='link_requested', volume_id=?, updated_at=? WHERE kname=?",
                      (cur.lastrowid, now_iso(), kname))
        return {"volume_id": cur.lastrowid}

    @app.post("/api/devices/{kname}/confirm")
    def confirm(kname: str, body: dict = Body(...)):
        c = conn()
        row = db.fetch_one(c, "SELECT * FROM attached_device WHERE kname=?", (kname,))
        if not row or row["match_state"] not in ("new", "ambiguous"):
            error(409, "That drive isn't waiting to be identified.")
        vid = int(body.get("volume_id") or 0)
        if not db.fetch_one(c, "SELECT id FROM volume WHERE id=? AND role='source'", (vid,)):
            error(404, "No such drive.")
        if db.fetch_one(c, "SELECT kname FROM attached_device WHERE volume_id=? AND match_state='matched'", (vid,)):
            error(409, "That drive is already connected under another device, so this can't be the same one.")
        c.execute("UPDATE attached_device SET match_state='link_requested', volume_id=?, updated_at=? WHERE kname=?",
                  (vid, now_iso(), kname))
        return {"volume_id": vid}

    @app.post("/api/devices/{kname}/destination")
    def make_destination(kname: str, body: dict = Body(...)):
        c = conn()
        row = db.fetch_one(c, "SELECT * FROM attached_device WHERE kname=?", (kname,))
        role = str(body.get("role") or "destination")
        if role not in ("destination", "mirror"):
            error(400, "A new archive disk is part of the archive or of its second copy.")
        what = "an archive disk" if role == "destination" else "a second-copy disk"
        if not row or row["match_state"] not in ("new", "ambiguous"):
            error(409, f"Only a newly connected drive can become {what}.")
        have = {r[0] for r in c.execute("SELECT role FROM volume WHERE role IN ('destination', 'mirror')")}
        if role == "mirror" and "destination" not in have:
            error(409, "Register an archive disk first: the second copy is a copy of the archive.")
        info = json.loads(row["info"])
        why = identity.not_blank(info.get("fingerprint") or {}, what)
        if why:
            error(409, why)
        if info.get("fstype") not in mountopts.DEST_FS or not info.get("ptuuid"):
            error(409, f"It's blank, but {views.unusable_format(info)}, so it can't be {what} as it is. Erase it "
                       "on the Drives page to format it as NTFS, or format it yourself (setup guide, section 8).")
        label = str(body.get("label") or "").strip()
        if not LABEL_RE.match(label):
            error(400, f"Give {what} a name of 1 to 80 characters.")
        if db.fetch_one(c, "SELECT id FROM volume WHERE label=?", (label,)):
            error(409, "Another drive already has that name.")
        if str(body.get("confirm") or "").strip() != label:
            error(400, f"Type the name of {what} exactly to confirm: Archivist will write to it.")
        info["requested_label"] = label
        info["requested_role"] = role
        c.execute("UPDATE attached_device SET match_state='dest_requested', info=?, updated_at=? WHERE kname=?",
                  (json.dumps(info), now_iso(), kname))
        return {"ok": True}

    @app.post("/api/devices/{kname}/erase")
    def erase_device(kname: str, body: dict = Body(...)):
        """Erase a new drive that holds nothing of yours, then make it an archive disk (or a
        second-copy disk). The worker checks it again, and the root helper once more."""
        c = conn()
        row = db.fetch_one(c, "SELECT * FROM attached_device WHERE kname=?", (kname,))
        role = str(body.get("role") or "destination")
        if role not in ("destination", "mirror"):
            error(400, "A new archive disk is part of the archive or of its second copy.")
        what = "an archive disk" if role == "destination" else "a second-copy disk"
        if not row or row["match_state"] != "new":
            error(409, "Only a newly connected drive that isn't one you've registered can be erased.")
        have = {r[0] for r in c.execute("SELECT role FROM volume WHERE role IN ('destination', 'mirror')")}
        if role == "mirror" and "destination" not in have:
            error(409, "Register an archive disk first: the second copy is a copy of the archive.")
        info = json.loads(row["info"])
        expect = body.get("expect") or {}
        if expect.get("uuid") != info.get("uuid") or \
                expect.get("listing_hash") != (info.get("fingerprint") or {}).get("listing_hash"):
            error(409, "The drive changed since this page showed it. Look at it again before erasing it.")
        rows = db.fetch_all(c, "SELECT kname, info FROM attached_device WHERE kname<>?", (kname,))
        siblings = []
        for r in rows:
            i = json.loads(r["info"])
            if i.get("disk_kname") == info.get("disk_kname"):
                siblings.append({"kname": r["kname"], "parttype": i.get("parttype"), "label": i.get("label"),
                                 "size": i.get("size")})
        opts = views.archive_options(c, "new", info, siblings)
        if opts["usable"]:
            error(409, f"It's blank already: it can become {what} without erasing it.")
        if not opts["erase"]:
            error(409, opts["why_not"] or "It can't be erased from here.")
        label = str(body.get("label") or "").strip()
        if not LABEL_RE.match(label):
            error(400, f"Give {what} a name of 1 to 80 characters.")
        if db.fetch_one(c, "SELECT id FROM volume WHERE label=?", (label,)):
            error(409, "Another drive already has that name.")
        if str(body.get("confirm") or "").strip() != label:
            error(400, "Type the name again exactly to confirm: everything on the drive will be erased.")
        info["requested_label"] = label
        info["requested_role"] = role
        c.execute("UPDATE attached_device SET match_state='erase_requested', info=?, updated_at=? WHERE kname=? "
                  "AND match_state='new'", (json.dumps(info), now_iso(), kname))
        return {"ok": True}

    @app.post("/api/devices/{kname}/finish-erase")
    def finish_erase(kname: str):
        """Finish erasing a drive whose erasing didn't finish (formatting timed out, the drive
        was unplugged): there's nothing on it to look at, and the root helper allows it only for
        a disk it started erasing itself."""
        c = conn()
        row = db.fetch_one(c, "SELECT * FROM attached_device WHERE kname=?", (kname,))
        if not row or row["match_state"] != "erase_failed":
            error(409, "Only a drive whose erasing didn't finish can be finished here.")
        info = json.loads(row["info"])
        attempt = info.get("erase_attempt") or {}
        label, role = attempt.get("label") or "", attempt.get("role") or "destination"
        if not LABEL_RE.match(label):
            error(409, "Archivist doesn't know what this drive was to become. Unplug it and plug it back in.")
        if db.fetch_one(c, "SELECT id FROM volume WHERE label=?", (label,)):
            error(409, f"Another drive is called “{label}” now. Unplug this one and plug it back in.")
        info.update(requested_label=label, requested_role=role, finish=True)
        c.execute("UPDATE attached_device SET match_state='erase_requested', info=?, updated_at=? WHERE kname=? "
                  "AND match_state='erase_failed'", (json.dumps(info), now_iso(), kname))
        return {"ok": True}

    @app.post("/api/devices/{kname}/retry")
    def retry(kname: str):
        conn().execute("DELETE FROM attached_device WHERE kname=? AND match_state IN ('error', 'unsupported', 'encrypted')", (kname,))
        return {"ok": True}

    # ── jobs, events ────────────────────────────────────────────────────────────
    @app.get("/api/jobs")
    def list_jobs(active: bool = False, volume_id: int | None = None, limit: int = 50):
        return {"jobs": views.jobs(conn(), active_only=active, volume_id=volume_id, limit=min(limit, 500))}

    @app.get("/api/jobs/{jid}")
    def get_job(jid: int):
        c = conn()
        j = db.fetch_one(c, "SELECT j.*, v.label FROM job j LEFT JOIN volume v ON v.id=j.volume_id WHERE j.id=?", (jid,))
        if not j:
            error(404, "No such job.")
        events = db.fetch_all(c, "SELECT * FROM event WHERE job_id=? ORDER BY id DESC LIMIT 50", (jid,))
        return {**views.job_view(j), "events": events}

    @app.post("/api/jobs/{jid}/{action}")
    def control_job(jid: int, action: str):
        if action not in ("pause", "resume", "cancel"):
            error(400, "action must be pause, resume or cancel")
        try:
            j = job_request(conn(), jid, action)
        except KeyError:
            error(404, "No such job.")
        return views.job_view({**j, "label": None})

    @app.get("/api/events")
    def events(limit: int = 50, volume_id: int | None = None):
        sql = "SELECT * FROM event" + (" WHERE volume_id=?" if volume_id else "") + " ORDER BY last_ts DESC, id DESC LIMIT ?"
        args = (volume_id, min(limit, 500)) if volume_id else (min(limit, 500),)
        return {"events": db.fetch_all(conn(), sql, args)}

    # ── search and browse ───────────────────────────────────────────────────────
    @app.get("/api/search")
    def search(q: str = "", type: str = "all", volume_id: int | None = None, limit: int = 50):  # noqa: A002
        return views.search(conn(), q[:200], type if type in ("files", "folders", "all") else "all", volume_id, min(limit, 200))

    @app.get("/api/files/{fid}")
    def file(fid: int):
        f = views.file_detail(conn(), fid)
        if not f:
            error(404, "No such file.")
        return f

    @app.get("/api/browse")
    def browse(volume_id: int, dir_id: int | None = None, offset: int = 0, limit: int = 500):
        b = views.browse(conn(), volume_id, dir_id, max(0, offset), min(limit, 2000))
        if not b:
            error(404, "No such folder.")
        return b

    # ── duplicates (Phase 3: what was found; nothing is decided here) ────────────
    @app.get("/api/duplicates")
    def dup_summary():
        return duplicates.summary(conn())

    @app.get("/api/duplicates/exact")
    def dup_exact(volume_id: int | None = None, offset: int = 0, limit: int = 60):
        return duplicates.exact(conn(), volume_id, max(0, offset), min(max(1, limit), 200))

    @app.get("/api/duplicates/folders")
    def dup_folders(volume_id: int | None = None, offset: int = 0, limit: int = 40):
        return duplicates.folder_groups(conn(), max(0, offset), min(max(1, limit), 200), volume_id)

    @app.get("/api/duplicates/folders/{gid}")
    def dup_folder(gid: int):
        g = duplicates.folder_compare(conn(), gid)
        if not g:
            error(404, "That folder group no longer exists. The duplicates may have been looked for again.")
        return g

    @app.get("/api/duplicates/photos")
    def dup_photos(kind: str = "near_photo", offset: int = 0, limit: int = 30):
        return duplicates.photo_groups(conn(), kind, max(0, offset), min(max(1, limit), 100))

    @app.get("/api/duplicates/libraries")
    def dup_libraries():
        return duplicates.libraries(conn())

    @app.post("/api/analyze")
    def analyze_now():
        return {"job_id": queue_job(conn(), "analyze")}

    # ── music (Phase 5: the Music folder as it will be) ─────────────────────────
    @app.get("/api/music")
    def music_summary():
        return music.summary(conn())

    @app.get("/api/music/browse")
    def music_browse(path: str = ""):
        return music.browse(conn(), path)

    @app.get("/api/music/search")
    def music_search(q: str = ""):
        return music.search(conn(), q)

    @app.get("/api/music/playlists")
    def music_playlists():
        return music.playlists(conn())

    @app.get("/api/music/playlists/{pid}")
    def music_playlist(pid: int):
        p = music.playlist(conn(), pid)
        if not p:
            error(404, "That playlist is no longer in the catalog. Playlists are read again each time duplicates "
                       "are looked for.")
        return p

    @app.get("/api/music/history")
    def music_history(limit: int = 50):
        return music.history(conn(), min(max(1, limit), 500))

    @app.get("/api/music/player-files")
    def music_player_files():
        return music.player_files(conn())

    @app.post("/api/music/tag-source")
    def music_tag_source(body: dict = Body(...)):
        """Which version a kept song's name and tags come from: automatic (null), its own only (0), or one."""
        c = conn()
        try:
            cid = int(body.get("content_id"))
            donor = body.get("donor")
            donor = None if donor is None else int(donor)
        except (TypeError, ValueError):
            error(400, "Say which song, and which version its tags should come from.")
        try:
            music.set_tag_source(c, cid, donor)
        except music.TagSourceError as e:
            error(409, str(e))
        gid = music._group_of(c, cid)
        return {"group": review.group_card(c, gid) if gid else None}

    @app.post("/api/music/template-preview")
    def music_template_preview(body: dict = Body(...)):
        return music.template_preview(body if isinstance(body, dict) else {})

    # ── plan (Phase 6: where everything goes, approved before anything is copied) ─
    def _plan_call(fn, *args, **kw):
        try:
            return fn(*args, **kw)
        except LookupError as e:
            error(404, str(e))
        except plan_views.PlanError as e:
            error(409, str(e))

    @app.get("/api/plan")
    def plan_overview():
        return plan_views.overview(conn())

    @app.post("/api/plan/build")
    def plan_build():
        return {"job_id": _plan_call(plan_views.request_build, conn())}

    @app.get("/api/plan/{pid}/browse")
    def plan_browse(pid: int, path: str = "", offset: int = 0):
        return _plan_call(plan_views.browse, conn(), pid, path, max(0, offset))

    @app.get("/api/plan/{pid}/search")
    def plan_search(pid: int, q: str = ""):
        return _plan_call(plan_views.search, conn(), pid, q)

    @app.get("/api/plan/{pid}/list/{kind}")
    def plan_list(pid: int, kind: str, offset: int = 0):
        return _plan_call(plan_views.special, conn(), pid, kind, max(0, offset))

    @app.get("/api/plan/{pid}/changes/{kind}")
    def plan_changes(pid: int, kind: str, offset: int = 0):
        return _plan_call(plan_views.changes, conn(), pid, kind, max(0, offset))

    @app.post("/api/plan/{pid}/approve")
    def plan_approve(pid: int):
        return _plan_call(plan_views.approve, conn(), pid)

    @app.get("/api/plan/{pid}/plan.csv")
    def plan_csv(pid: int):
        _plan_call(plan_views._plan, conn(), pid)

        def rows():
            c = db.connect(cfg.db_path, readonly=True)
            try:
                yield from plan_views.export_csv(c, pid)
            finally:
                c.close()

        return StreamingResponse(rows(),
                                 media_type="text/csv; charset=utf-8",
                                 headers={"Content-Disposition": f'attachment; filename="archivist-plan-{pid}.csv"'})

    @app.get("/api/plan/{pid}/plan.html")
    def plan_html(pid: int):
        page = _plan_call(plan_views.export_html, conn(), pid)
        return HTMLResponse(page, headers={"Content-Disposition": f'inline; filename="archivist-plan-{pid}.html"'})

    # ── copying (Phase 6) ────────────────────────────────────────────────────────
    def _copy_call(fn, *args, **kw):
        try:
            return fn(*args, **kw)
        except copy_control.CopyError as e:
            error(409, str(e))

    @app.get("/api/copy")
    def copy_status():
        return copy_control.status(conn())

    @app.post("/api/copy/start")
    def copy_start():
        _copy_call(copy_control.start, conn())
        return copy_control.status(conn())

    @app.post("/api/copy/pause")
    def copy_pause():
        copy_control.pause(conn())
        return copy_control.status(conn())

    @app.post("/api/copy/resume")
    def copy_resume():
        _copy_call(copy_control.resume, conn())
        return copy_control.status(conn())

    @app.get("/api/copy/problems")
    def copy_problems(offset: int = 0):
        st = copy_control.status(conn())
        if not st.get("plan_id"):
            return {"total": 0, "items": [], "offset": 0}
        return copy_control.problems(conn(), st["plan_id"], max(0, offset))

    # ── the archive once copied: checks, the second copy, repairs, replaced files ──
    def _archive_call(fn, *args, **kw):
        try:
            return fn(*args, **kw)
        except KeyError:
            error(404, "That isn't an archive disk.")
        except archive_control.ArchiveError as e:
            error(409, str(e))

    @app.get("/api/archive")
    def archive_overview():
        return archive_status.overview(conn())

    @app.get("/api/archive/{vid}/problems")
    def archive_problems(vid: int, offset: int = 0):
        return _archive_call(archive_status.problems, conn(), vid, max(0, offset))

    @app.get("/api/archive/{vid}/superseded")
    def archive_superseded(vid: int, offset: int = 0):
        return archive_status.superseded(conn(), vid, max(0, offset))

    @app.get("/api/archive/{vid}/unexpected")
    def archive_unexpected(vid: int):
        return archive_status.unexpected(conn(), vid)

    @app.post("/api/archive/{vid}/check")
    def archive_check(vid: int):
        return {"job_id": _archive_call(archive_control.check, conn(), vid)}

    @app.post("/api/archive/{vid}/repair")
    def archive_repair(vid: int):
        return {"job_id": _archive_call(archive_control.repair, conn(), vid)}

    @app.post("/api/archive/mirror")
    def archive_mirror(body: dict | None = Body(None)):
        vid = (body or {}).get("volume_id")
        ids = _archive_call(archive_control.update_mirror, conn(), int(vid) if vid else None)
        return {"job_id": ids[0], "job_ids": ids}

    @app.post("/api/archive/{vid}/purge")
    def archive_purge(vid: int, body: dict = Body(...)):
        return {"job_id": _archive_call(archive_control.purge, conn(), vid, str(body.get("confirm") or ""))}

    # ── review (Phase 4: decisions) ─────────────────────────────────────────────
    def _choice_error(e: Exception):
        error(409 if isinstance(e, choices.ChoiceError) else 400, str(e))

    @app.get("/api/review")
    def review_summary():
        return review.summary(conn())

    def _filters(kind, what, why, drive) -> dict:
        return {"kind": kind, "what": what, "why": why, "drive": drive}

    @app.get("/api/review/queue")
    def review_queue(offset: int = 0, limit: int = 20, kind: str | None = None, what: str | None = None,
                     why: str | None = None, drive: str | None = None):
        return review.queue(conn(), max(0, offset), min(max(1, limit), 100), _filters(kind, what, why, drive))

    @app.get("/api/review/facets")
    def review_facets(kind: str | None = None, what: str | None = None, why: str | None = None,
                      drive: str | None = None):
        return review.facets(conn(), _filters(kind, what, why, drive))

    @app.get("/api/review/bulk-preview")
    def review_bulk_preview(kind: str | None = None, what: str | None = None, why: str | None = None,
                            drive: str | None = None):
        p = review.bulk_preview(conn(), _filters(kind, what, why, drive))
        p.pop("_ids", None)
        return p

    @app.post("/api/review/bulk-accept")
    def review_bulk_accept(body: dict = Body(...)):
        c = conn()
        raw = body.get("filters") if isinstance(body.get("filters"), dict) else {}
        try:
            b = review.bulk_accept(c, raw, str(body.get("token") or ""))
        except (choices.ChoiceError, ValueError) as e:
            _choice_error(e)
        return {"bulk": b, "summary": review.summary(c)}

    @app.get("/api/review/groups/{gid}")
    def review_group(gid: int):
        g = review.group_card(conn(), gid)
        if not g:
            error(404, "That group no longer exists: the duplicates were looked for again. Reload the page.")
        return g

    @app.get("/api/review/groups/{gid}/tags")
    def review_group_tags(gid: int):
        got = review.group_tags(conn(), gid)
        if got is None:
            error(404, "That group no longer exists: the duplicates were looked for again. Reload the page.")
        return got

    @app.post("/api/review/groups/{gid}")
    def review_decide(gid: int, body: dict = Body(...)):
        c = conn()
        try:
            ch = choices.choose(c, gid, str(body.get("action") or ""), [str(x) for x in body.get("keep") or []])
        except (choices.ChoiceError, ValueError) as e:
            _choice_error(e)
        return {"choice": ch, "group": review.group_card(c, gid), "summary": review.summary(c)}

    @app.get("/api/review/groups/{gid}/similar")
    def review_similar(gid: int, action: str = "accept"):
        found = choices.similar(conn(), gid, action)
        for p in found.get("patterns", []):
            p.pop("_ids", None)
        return found

    @app.post("/api/review/groups/{gid}/similar")
    def review_apply_similar(gid: int, body: dict = Body(...)):
        c = conn()
        try:
            b = choices.apply_similar(c, gid, str(body.get("action") or ""), str(body.get("pattern") or ""))
        except (choices.ChoiceError, ValueError) as e:
            _choice_error(e)
        return {"bulk": b, "summary": review.summary(c)}

    @app.get("/api/review/exact/{cid}")
    def review_exact(cid: int):
        x = review.exact_card(conn(), cid)
        if not x:
            error(404, "No such file.")
        return x

    @app.post("/api/review/exact/{cid}")
    def review_exact_choose(cid: int, body: dict = Body(...)):
        c = conn()
        try:
            ch = choices.choose_copy(c, cid, [int(x) for x in body.get("keep") or []])
        except (choices.ChoiceError, ValueError, TypeError) as e:
            _choice_error(e)
        return {"choice": ch, "exact": review.exact_card(c, cid)}

    @app.post("/api/review/choices/{choice_id}/undo")
    def review_undo(choice_id: int):
        c = conn()
        try:
            ch = choices.undo(c, choice_id)
        except choices.ChoiceError as e:
            _choice_error(e)
        return {"choice": ch, "summary": review.summary(c)}

    @app.post("/api/review/bulk/{bulk_id}/undo")
    def review_undo_bulk(bulk_id: int):
        c = conn()
        try:
            b = choices.undo_bulk(c, bulk_id)
        except choices.ChoiceError as e:
            _choice_error(e)
        return {"bulk": b, "summary": review.summary(c)}

    @app.get("/api/review/history")
    def review_history(offset: int = 0, limit: int = 50):
        return review.history(conn(), max(0, offset), min(max(1, limit), 200))

    @app.get("/api/review/spotcheck")
    def review_spot(rule: str | None = None):
        return review.spot(conn(), rule if rule in spotcheck.CHECKS else None)

    @app.post("/api/review/spotcheck")
    def review_spot_answer(body: dict = Body(...)):
        c = conn()
        try:
            if "on" in body:
                spotcheck.set_enabled(c, str(body.get("rule")), bool(body["on"]))
            else:
                spotcheck.answer(c, str(body.get("rule")), str(body.get("target")), int(body.get("id")),
                                 str(body.get("verdict")), str(body.get("title") or ""))
        except (ValueError, TypeError) as e:
            error(400, str(e))
        return {"stats": spotcheck.stats(c)}

    @app.post("/api/review/resolve")
    def review_resolve_now():
        return {"job_id": queue_job(conn(), "resolve")}

    @app.get("/api/rules")
    def get_rules():
        version, rules = rule_sets.current(conn())
        return rule_sets.describe(rules, version)

    @app.post("/api/rules/preview")
    def preview_rules(body: dict = Body(...)):
        try:
            return resolver.preview(conn(), body.get("rules") or {})
        except ValueError as e:
            error(400, str(e))

    @app.put("/api/rules")
    def save_rules(body: dict = Body(...)):
        c = conn()
        try:
            version = rule_sets.save(c, body.get("rules") or {}, str(body.get("note") or ""))
        except ValueError as e:
            error(400, str(e))
        queue_job(c, "resolve")
        _, rules = rule_sets.current(c)
        return rule_sets.describe(rules, version)

    # ── health ──────────────────────────────────────────────────────────────────
    @app.get("/api/health")
    def health_page(grade: str = "corrupt", group: str | None = None, volume_id: int | None = None,
                    offset: int = 0, limit: int = 60):
        return health.page(conn(), grade, group, volume_id, max(0, offset), min(max(1, limit), 200))

    @app.get("/api/preview/{hexdigest}/{kind}")
    def preview(hexdigest: str, kind: str):
        """Thumbnails, previews and clips, by content hash (they never change, so they're cached for good)."""
        if not HEX_RE.match(hexdigest) or kind not in PREVIEW_KINDS:
            error(404, "No such preview.")
        path = cfg.cache_dir / PreviewCache.rel(hexdigest, kind)
        if not path.is_file():
            error(404, "No preview for this file.")
        return FileResponse(path, media_type=PREVIEW_KINDS[kind][2],
                            headers={"Cache-Control": "private, max-age=31536000, immutable"})

    # ── settings, safety, backups, notifications ────────────────────────────────
    @app.get("/api/settings")
    def get_settings():
        s = settings.all_settings(conn())
        s.pop("ntfy_token", None)
        s["ntfy_token_set"] = bool(settings.get(conn(), "ntfy_token"))
        return s

    @app.patch("/api/settings")
    def patch_settings(body: dict = Body(...)):
        c = conn()
        clean = {}
        for key, value in body.items():
            try:
                clean[key] = settings.validate_update(key, value)
            except KeyError:
                error(400, f"Unknown setting {key}.")
            except ValueError as e:
                error(400, str(e))
        with db.tx(c):
            for key, value in clean.items():
                settings.put(c, key, value)
            if clean.get("dry_run") is True:
                copy_control.pause(c)          # dry run back on: copying stops at the next file
        return get_settings()

    @app.get("/api/safety")
    def safety():
        from archivist.doctor import Doctor, summarize
        helper = None
        if cfg.fake_devices is None:
            from archivist.helper.client import HelperClient
            helper = HelperClient(str(cfg.helper_socket), timeout=3)
        results = Doctor(cfg, conn(), helper=helper).run()
        return {"overall": summarize(results), "checks": results}

    @app.post("/api/backup")
    def backup_now():
        return {"job_id": queue_job(conn(), "backup")}

    @app.post("/api/notify/test")
    def notify_test():
        c = conn()
        url = settings.get(c, "ntfy_url")
        if not url:
            error(400, "Set the ntfy address first.")
        ok, err = send_ntfy(url, "Archivist test", "Notifications work. You'll hear about finished scans and drive problems.",
                            token=settings.get(c, "ntfy_token"))
        return {"ok": ok, "error": err}

    # ── dev mode: plug and unplug simulated drives ──────────────────────────────
    if cfg.fake_devices is not None:
        from archivist.devices.fake import FakeHardware
        hw = FakeHardware(cfg.fake_devices)

        @app.get("/api/dev/drives")
        def dev_drives():
            return {"drives": [{"kname": k, "drive": d["drive"], "description": d.get("description", ""),
                                "attached": hw.attached(k)} for k, d in hw.devices.items()]}

        @app.post("/api/dev/drives/{kname}/{action}")
        def dev_plug(kname: str, action: str):
            if kname not in hw.devices or action not in ("plug", "unplug"):
                error(404, "No such simulated drive.")
            (hw.plug if action == "plug" else hw.unplug)(kname)
            return {"ok": True}

    # ── live updates ────────────────────────────────────────────────────────────
    @app.get("/api/stream")
    async def stream(request: Request):
        async def gen():
            c = db.connect(cfg.db_path, readonly=True)
            last = None
            quiet = 0
            try:
                while not await request.is_disconnected():
                    jobs_now = views.jobs(c, active_only=True, limit=50)
                    dev_rev = c.execute("SELECT count(*), coalesce(max(updated_at), '') FROM attached_device").fetchone()
                    ev = c.execute("SELECT coalesce(max(id), 0), coalesce(max(last_ts), '') FROM event").fetchone()
                    alive = heartbeat.read(cfg)["alive"]
                    payload = {"jobs": jobs_now, "devices": list(dev_rev), "events": list(ev), "worker_alive": alive,
                               "dry_run": bool(settings.get(c, "dry_run"))}
                    if payload != last:
                        yield f"data: {json.dumps(payload)}\n\n"
                        last = payload
                        quiet = 0
                    else:
                        quiet += 1
                        if quiet >= 15:
                            yield ": keep-alive\n\n"
                            quiet = 0
                    await asyncio.sleep(1)
            finally:
                c.close()

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    @app.get("/api/{rest:path}")
    def api_404(rest: str):
        error(404, "No such API endpoint.")

    # ── the Svelte app ──────────────────────────────────────────────────────────
    static_root = STATIC.resolve()

    @app.get("/{path:path}")
    def spa(path: str):
        index = static_root / "index.html"
        if path:
            candidate = (static_root / path).resolve()
            if candidate.is_file() and candidate.is_relative_to(static_root):
                headers = {"Cache-Control": "public, max-age=31536000, immutable"} if path.startswith("assets/") else {}
                return FileResponse(candidate, headers=headers)
        if index.is_file():
            return FileResponse(index, headers={"Cache-Control": "no-cache"})
        return HTMLResponse("<h1>Archivist</h1><p>The web UI hasn't been built. Run <code>npm run build</code> in "
                            "<code>frontend/</code>.</p>")

    return app
