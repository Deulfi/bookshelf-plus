"""Runtime configuration, read from environment variables prefixed with ``BOOKSHELF_``."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def env_value(name: str, default: str) -> str:
    """A variable's value. Empty or blank means the default: Unraid and Portainer pass a
    cleared field that way."""
    value = os.environ.get(name, "")
    return value if value.strip() else default


def _env_bool(name: str, default: bool) -> bool:
    value = env_value(name, "")
    if not value:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _env_path(name: str) -> Path | None:
    value = os.environ.get(name)
    return Path(value) if value else None


def _env_list(name: str) -> tuple[str, ...]:
    """Comma-separated values, e.g. "@eaDir, *.tmp"."""
    return tuple(item.strip() for item in os.environ.get(name, "").split(",") if item.strip())


AUTH_MODES = ("password", "none", "header")


@dataclass(frozen=True)
class Settings:
    data_dir: Path = Path("./data")
    # Allow KOReader clients to create accounts via the sync protocol (/users/create).
    allow_registration: bool = False
    max_upload_mb: int = 200
    session_days: int = 30
    # Most a user may keep in the WebDAV folder (KOReader statistics), in MB.
    max_webdav_mb: int = 200
    # Set to true when Bookshelf is served over HTTPS (e.g. behind a reverse proxy).
    secure_cookies: bool = False
    # IANA time zone used to group reading statistics by day (standard TZ variable).
    timezone: str = "UTC"
    # Directory to scan for new books (empty = disabled)
    ingest_dir: Path | None = None
    # Extra names (fnmatch patterns) that library scans skip; names starting with "." always are.
    scan_ignore: tuple[str, ...] = ()
    # How the web UI signs people in: "password" (login page), "none" (single user, no login)
    # or "header" (a reverse proxy sends the username in ``auth_header``). Device clients
    # (KOReader sync, OPDS, WebDAV) always use the account password.
    auth: str = "password"
    auth_header: str = "Remote-User"
    # IP addresses or networks of the proxies allowed to send ``auth_header`` (header mode).
    auth_proxies: tuple[str, ...] = ()
    # Remote lncrawl server for web-novel ingestion (empty = the feature is disabled).
    lncrawl_url: str = ""
    # lncrawl account Bookshelf signs in as (HTTP Basic); the admin account works.
    lncrawl_username: str = ""
    lncrawl_password: str = ""
    # Verify the lncrawl server's TLS certificate (set false for a self-signed LAN cert).
    lncrawl_verify_tls: bool = True
    # Seconds to wait for the lncrawl server; a busy lncrawl (mid-crawl) can be slow to answer.
    lncrawl_timeout: int = 60
    # Addresses whose X-Forwarded-For / -Proto headers are trusted (uvicorn's proxy handling):
    # comma-separated IPs or networks, or "*". The image sets the private networks.
    forwarded_allow_ips: str = "127.0.0.1"

    def __post_init__(self) -> None:
        if self.auth not in AUTH_MODES:
            raise ValueError(f"BOOKSHELF_AUTH must be one of {', '.join(AUTH_MODES)}.")
        if self.auth == "header" and not self.auth_proxies:
            raise ValueError(
                "BOOKSHELF_AUTH=header needs BOOKSHELF_AUTH_PROXIES: the IP addresses or "
                "networks of the proxies that may send the username header."
            )

    @classmethod
    def from_env(cls) -> Settings:
        return cls(
            auth=os.environ.get("BOOKSHELF_AUTH", "password").strip().lower() or "password",
            auth_header=os.environ.get("BOOKSHELF_AUTH_HEADER", "").strip() or "Remote-User",
            auth_proxies=_env_list("BOOKSHELF_AUTH_PROXIES"),
            data_dir=Path(env_value("BOOKSHELF_DATA_DIR", "./data")),
            allow_registration=_env_bool("BOOKSHELF_ALLOW_REGISTRATION", False),
            max_upload_mb=int(env_value("BOOKSHELF_MAX_UPLOAD_MB", "200")),
            session_days=int(env_value("BOOKSHELF_SESSION_DAYS", "30")),
            max_webdav_mb=int(env_value("BOOKSHELF_MAX_WEBDAV_MB", "200")),
            secure_cookies=_env_bool("BOOKSHELF_SECURE_COOKIES", False),
            timezone=os.environ.get("TZ", "UTC"),
            ingest_dir=_env_path("BOOKSHELF_INGEST_DIR"),
            scan_ignore=_env_list("BOOKSHELF_SCAN_IGNORE"),
            lncrawl_url=os.environ.get("BOOKSHELF_LNCRAWL_URL", "").strip().rstrip("/"),
            lncrawl_username=os.environ.get("BOOKSHELF_LNCRAWL_USERNAME", "").strip(),
            lncrawl_password=os.environ.get("BOOKSHELF_LNCRAWL_PASSWORD", ""),
            lncrawl_verify_tls=_env_bool("BOOKSHELF_LNCRAWL_VERIFY_TLS", True),
            lncrawl_timeout=int(env_value("BOOKSHELF_LNCRAWL_TIMEOUT", "60")),
            # FORWARDED_ALLOW_IPS is uvicorn's own name for it, still read for older setups.
            forwarded_allow_ips=(
                os.environ.get("BOOKSHELF_FORWARDED_ALLOW_IPS")
                or os.environ.get("FORWARDED_ALLOW_IPS")
                or "127.0.0.1"
            ).strip(),
        )

    @property
    def database_url(self) -> str:
        return f"sqlite:///{(self.data_dir / 'bookshelf.db').as_posix()}"

    @property
    def tzinfo(self) -> ZoneInfo:
        try:
            return ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError):
            return ZoneInfo("UTC")

    @property
    def max_webdav_bytes(self) -> int:
        return self.max_webdav_mb * 1024 * 1024

    @property
    def max_upload_bytes(self) -> int:
        return self.max_upload_mb * 1024 * 1024
