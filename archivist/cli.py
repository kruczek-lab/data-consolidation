"""Command line: ``archivist <command>``. Run ``archivist --help`` for the list."""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import signal
import sqlite3
import sys
import threading
from pathlib import Path

from archivist import __version__, db
from archivist.config import load_config


def _as_service_user(cfg) -> None:
    """Run catalog commands as the service user when started with sudo, so the files it
    creates (the catalog's -wal and -shm files) stay readable by the services."""
    import os
    import pwd
    if os.geteuid() != 0 or cfg.fake_devices is not None:
        return
    try:
        pw = pwd.getpwnam("archivist")
    except KeyError:
        return
    os.setgid(pw.pw_gid)
    os.setuid(pw.pw_uid)


def _cfg(args):
    cfg = load_config(getattr(args, "config", None))
    if getattr(args, "data", None):
        cfg.data_dir = Path(args.data)
    if getattr(args, "fake", None):
        cfg.fake_devices = Path(args.fake)
    return cfg


def cmd_web(args) -> int:
    import uvicorn

    from archivist.web.app import create_app
    cfg = _cfg(args)
    kw = {}
    if cfg.tls_cert and cfg.tls_key:
        kw = {"ssl_certfile": str(cfg.tls_cert), "ssl_keyfile": str(cfg.tls_key)}
    uvicorn.run(create_app(cfg), host=args.host or cfg.web_host, port=args.port or cfg.web_port,
                proxy_headers=False, log_level="info", **kw)
    return 0


def _install_stop(worker) -> None:
    def stop(signum, frame):
        worker.stopping.set()
        worker.wake.set()
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)


def cmd_worker(args) -> int:
    import faulthandler

    from archivist.worker import Worker
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    # Where every thread is, written to the journal on request, when a job seems stuck:
    #   sudo systemctl kill -s USR1 --kill-whom=main archivist-worker
    faulthandler.register(signal.SIGUSR1, all_threads=True)
    worker = Worker(_cfg(args))
    _install_stop(worker)
    worker.run_forever()
    return 0


def cmd_helper(args) -> int:
    from archivist.helper.server import serve
    serve(_cfg(args))
    return 0


def cmd_dev(args) -> int:
    """Worker and web UI in one process, with simulated drives from a test dataset."""
    import uvicorn

    from archivist.testdata.generator import generate
    from archivist.web.app import create_app
    from archivist.worker import Worker
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    data = Path(args.data or ("./dev-data-music" if args.music else "./dev-data"))
    # Next to the data folder, not in it: Archivist never writes inside a source drive's folder.
    fake = Path(args.fake or data.parent / f"{data.name}-drives")
    if not (fake / "devices.json").exists() or args.regenerate:
        print(f"Generating simulated drives in {fake} ...")
        if args.music:
            from archivist.testdata.music import generate_music
            generate_music(fake, seed=args.seed)
        else:
            generate(fake, seed=args.seed, scale=args.scale)
    from archivist.devices.fake import FakeHardware
    hw = FakeHardware(fake)
    if not any(hw.is_destination(k) for k in hw.devices):
        hw.add_blank_disk(attached=False)     # unplugged at first: plug it in on the Drives page to copy onto it
    if sum(hw.is_destination(k) for k in hw.devices) < 2:
        hw.add_blank_disk("sdy1", label="Second blank disk", attached=False,
                          description="An empty disk: use it as the second copy of the archive")
    if "sdv1" not in hw.devices:
        hw.add_makers_disk("sdv1", attached=False)     # a new drive with its maker's software: erase it to use it
    if args.disk_mb:
        # Small blank disks, so the archive needs several of them: as many as there are to try with.
        for kname, label in (("sdx1", "Third blank disk"), ("sdw1", "Fourth blank disk")):
            if kname not in hw.devices:
                hw.add_blank_disk(kname, label=label, attached=False,
                                  description="An empty disk: another archive disk, or part of the second copy")
        hw.resize_blank_disks(args.disk_mb * 10 ** 6)
        from archivist.safety import io as safety_io
        safety_io.fs_space = hw.fs_space        # each blank disk holds only --disk-mb
        print(f"Blank disks hold {args.disk_mb} MB each.")
    cfg = load_config(getattr(args, "config", None))
    cfg.data_dir = data
    cfg.fake_devices = fake
    cfg.source_root = fake / "drives"
    cfg.dest_root = fake / "destination"
    cfg.mirror_root = fake / "mirror"
    cfg.etc_dir = data / "etc"
    cfg.ensure_dirs()
    worker = Worker(cfg)
    if args.disk_mb:
        from archivist import settings
        settings.put(worker.conn, "dest_margin_gb", 0)      # 10 GB kept free would leave no room on a small disk
    if args.password:
        _set_password(cfg, args.password)
    t = threading.Thread(target=worker.run_forever, daemon=True, name="worker")
    t.start()
    print(f"Archivist dev mode: http://{args.host}:{args.port}  (simulated drives: {fake})")
    try:
        uvicorn.run(create_app(cfg), host=args.host, port=args.port, log_level="warning")
    finally:
        worker.stopping.set()
        worker.wake.set()
        t.join(10)
    return 0


def _set_password(cfg, password: str) -> None:
    from archivist.web.auth import hash_password
    from archivist import settings
    cfg.ensure_dirs()
    conn = db.open_catalog(cfg.db_path)
    with db.tx(conn):
        settings.put(conn, settings.PASSWORD_KEY, hash_password(password))
        conn.execute("DELETE FROM web_session")


def cmd_set_password(args) -> int:
    cfg = _cfg(args)
    _as_service_user(cfg)
    if args.stdin:
        pw = sys.stdin.readline().rstrip("\n")
    else:
        pw = getpass.getpass("New password for the Archivist web UI: ")
        if getpass.getpass("Again: ") != pw:
            print("The two passwords don't match.", file=sys.stderr)
            return 1
    if len(pw) < 8:
        print("Use at least 8 characters.", file=sys.stderr)
        return 1
    _set_password(cfg, pw)
    print("Password set. Everyone who was logged in has been logged out.")
    return 0


def cmd_doctor(args) -> int:
    from archivist.doctor import Doctor, summarize
    from archivist.helper.client import HelperClient
    cfg = _cfg(args)
    _as_service_user(cfg)
    conn = db.connect(cfg.db_path, readonly=True) if cfg.db_path.exists() else None
    helper = None if cfg.fake_devices else HelperClient(str(cfg.helper_socket), timeout=5)
    results = Doctor(cfg, conn, helper=helper).run()
    if args.json:
        print(json.dumps(results, indent=2))
    else:
        marks = {"ok": "  OK  ", "info": " info ", "warn": " WARN ", "fail": " FAIL "}
        for r in results:
            print(f"[{marks[r['status']]}] {r['title']}")
            print(f"         {r['detail']}")
            if r["fix"] and r["status"] in ("warn", "fail"):
                print(f"         Fix: {r['fix']}")
    worst = summarize(results)
    return {"ok": 0, "warn": 1, "fail": 2}[worst]


def cmd_diagnose(args) -> int:
    from archivist.diagnose import report
    cfg = _cfg(args)
    _as_service_user(cfg)
    if not cfg.db_path.exists():
        print(f"No catalog at {cfg.db_path}.", file=sys.stderr)
        return 1
    conn = db.connect(cfg.db_path, readonly=True)
    sys.stdout.write(report(conn, events=args.events, jobs=args.jobs))
    return 0


def cmd_backup(args) -> int:
    from archivist.backup import backup_catalog
    cfg = _cfg(args)
    _as_service_user(cfg)
    conn = db.open_catalog(cfg.db_path)
    print(backup_catalog(cfg, conn))
    return 0


def cmd_testdata(args) -> int:
    from archivist.testdata.generator import generate
    if args.music:
        from archivist.testdata.music import generate_music
        ds = generate_music(args.out, seed=args.seed)
    else:
        ds = generate(args.out, seed=args.seed, scale=args.scale)
    print(f"Generated {len(ds.entries)} entries on {len(ds.devices)} simulated drives in {args.out}")
    return 0


def cmd_init(args) -> int:
    cfg = _cfg(args)
    _as_service_user(cfg)
    cfg.ensure_dirs()
    try:
        conn = db.open_catalog(cfg.db_path)
    except (RuntimeError, sqlite3.Error) as e:
        print(f"Couldn't upgrade the catalog at {cfg.db_path}: {e}", file=sys.stderr)
        return 1
    print(f"Catalog ready at {cfg.db_path} (schema version {db.schema_version(conn)})")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="archivist", description="Consolidate old drives into one verified archive.")
    p.add_argument("--version", action="version", version=__version__)
    p.add_argument("--config", help="config file (default /etc/archivist/config.toml)")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("web", help="run the web UI")
    s.add_argument("--host")
    s.add_argument("--port", type=int)
    s.set_defaults(func=cmd_web)
    sub.add_parser("worker", help="run the background worker").set_defaults(func=cmd_worker)
    sub.add_parser("helper", help="run the root helper (as root)").set_defaults(func=cmd_helper)

    s = sub.add_parser("dev", help="try the app with simulated drives (worker + web in one process)")
    s.add_argument("--data", help="where the dev catalog lives (./dev-data, or ./dev-data-music with --music)")
    s.add_argument("--fake", help="simulated drives dataset (generated if missing; default: next to --data)")
    s.add_argument("--regenerate", action="store_true")
    s.add_argument("--seed", type=int, default=1)
    s.add_argument("--scale", type=int, default=1)
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8470)
    s.add_argument("--password", help="set this password at start (dev only)")
    s.add_argument("--music", action="store_true", help="generate the messy music drives instead")
    s.add_argument("--disk-mb", type=int, default=0,
                   help="make the blank disks this small (in MB), to try an archive split across several disks")
    s.set_defaults(func=cmd_dev)

    s = sub.add_parser("set-password", help="set the web UI password")
    s.add_argument("--stdin", action="store_true", help="read it from standard input")
    s.set_defaults(func=cmd_set_password)

    s = sub.add_parser("doctor", help="check every safety layer")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_doctor)

    s = sub.add_parser("diagnose", help="print what Archivist knows about the copying, to paste or save "
                                        "(sudo archivist diagnose > ~/archivist-diagnose.txt)")
    s.add_argument("--events", type=int, default=80, help="how many of the latest events (default 80)")
    s.add_argument("--jobs", type=int, default=30, help="how many of the latest jobs (default 30)")
    s.set_defaults(func=cmd_diagnose)

    sub.add_parser("backup-now", help="back up the catalog now").set_defaults(func=cmd_backup)
    sub.add_parser("init", help="create or upgrade the catalog").set_defaults(func=cmd_init)

    s = sub.add_parser("testdata", help="generate simulated drives for testing")
    s.add_argument("out")
    s.add_argument("--seed", type=int, default=1)
    s.add_argument("--scale", type=int, default=1)
    s.add_argument("--music", action="store_true", help="the messy music drives (Phase 5) instead")
    s.set_defaults(func=cmd_testdata)

    args = p.parse_args(argv)
    return args.func(args)
