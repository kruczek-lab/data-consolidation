"""Static configuration: where things live and how the web server listens.

Settings that you change from the UI (dry run, hashing mode, junk rules, ...) live in
the catalog's ``setting`` table instead; see :mod:`archivist.settings`.

Lookup order: defaults, then ``/etc/archivist/config.toml`` (or the file named by
``ARCHIVIST_CONFIG``), then ``ARCHIVIST_*`` environment variables.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_CONFIG_FILE = Path("/etc/archivist/config.toml")

# Private and link-local ranges. The web UI refuses every other client address.
PRIVATE_NETWORKS = [
    "127.0.0.0/8",
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "169.254.0.0/16",
    "::1/128",
    "fc00::/7",
    "fe80::/10",
]


@dataclass
class Config:
    data_dir: Path = Path("/var/lib/archivist")
    etc_dir: Path = Path("/etc/archivist")
    source_root: Path = Path("/srv/archivist/src")
    dest_root: Path = Path("/srv/archivist/dest")
    mirror_root: Path = Path("/srv/archivist/mirror")   # the second copy of the archive, when you have one
    helper_socket: Path = Path("/run/archivist/helper.sock")
    web_host: str = "0.0.0.0"
    web_port: int = 8470
    allow_networks: list[str] = field(default_factory=lambda: list(PRIVATE_NETWORKS))
    tls_cert: Path | None = None
    tls_key: Path | None = None
    # Dev/test mode: devices come from a synthetic dataset instead of real hardware.
    fake_devices: Path | None = None

    @property
    def db_path(self) -> Path:
        return self.data_dir / "catalog.db"

    @property
    def cache_dir(self) -> Path:
        return self.data_dir / "cache"

    @property
    def backup_dir(self) -> Path:
        return self.data_dir / "backups"

    @property
    def log_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def writable_disks_file(self) -> Path:
        """Allowlist of disks that may be writable (system disk, destinations)."""
        return self.etc_dir / "writable-disks"

    def ensure_dirs(self) -> None:
        from archivist.safety.io import ensure_dir
        for d in (self.data_dir, self.cache_dir, self.backup_dir, self.log_dir):
            ensure_dir(d, forbidden=[self.source_root])


_PATH_KEYS = {"data_dir", "etc_dir", "source_root", "dest_root", "mirror_root", "helper_socket", "tls_cert", "tls_key", "fake_devices"}


def load_config(path: str | os.PathLike | None = None) -> Config:
    cfg = Config()
    file = Path(path or os.environ.get("ARCHIVIST_CONFIG") or DEFAULT_CONFIG_FILE)
    values: dict = {}
    if file.is_file():
        with open(file, "rb") as fh:
            raw = tomllib.load(fh)
        # Accept both flat keys and [paths]/[web] tables.
        for section in ("paths", "web", "dev"):
            values.update(raw.pop(section, {}) or {})
        values.update(raw)
        if "host" in values:
            values["web_host"] = values.pop("host")
        if "port" in values:
            values["web_port"] = values.pop("port")
    for key in list(Config.__dataclass_fields__):
        env = os.environ.get("ARCHIVIST_" + key.upper())
        if env is not None:
            values[key] = env
    for key, value in values.items():
        if key not in Config.__dataclass_fields__:
            continue
        if key in _PATH_KEYS:
            value = Path(value) if value not in (None, "") else None
        elif key == "web_port":
            value = int(value)
        elif key == "allow_networks" and isinstance(value, str):
            value = [v.strip() for v in value.split(",") if v.strip()]
        setattr(cfg, key, value)
    return cfg
