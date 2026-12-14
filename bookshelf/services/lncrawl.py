"""Client for a remote lncrawl server (lightnovel-crawler >= 4.x): only the conversation with it,
no database. ``services/webnovels.py`` turns its novels into books.

A crawl runs for minutes over there, so everything is submit-then-poll: the ``submit_*`` calls
return a job id at once, ``job`` looks at it, and ``latest_epub`` with ``download_epub`` fetch the
result. Errors are :class:`WebnovelError`s with a user-facing message.

Contract verified live against lncrawl 4.14.0.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from enum import IntEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..config import Settings

if TYPE_CHECKING:
    import httpx


class WebnovelError(Exception):
    """A web-novel import error carrying a user-facing message."""


class WebnovelUnavailable(WebnovelError):
    """A transient failure to reach lncrawl (timeout, connection): worth retrying, not fatal.

    Raised instead of :class:`WebnovelError` when the server could not be reached at all, so a
    busy lncrawl (slow to answer while crawling) does not turn a poll into a permanent failure.
    """


class WebnovelNoAnswer(WebnovelUnavailable):
    """lncrawl got the request but did not answer in time; it may still act on it."""


def _status_error(status: int, message: str) -> WebnovelError:
    """The error for an HTTP error status. A proxy answers 502 or 503 while lncrawl restarts;
    with 504 the request may have arrived."""
    if status in (502, 503):
        return WebnovelUnavailable(message)
    if status == 504:
        return WebnovelNoAnswer(message)
    return WebnovelError(message)


class JobStatus(IntEnum):
    PENDING = 0
    RUNNING = 1
    SUCCESS = 2
    FAILED = 3
    CANCELED = 4
    PAUSED = 5


def _to_int(value: Any) -> int:
    """An integer field from lncrawl; anything unusable counts as 0."""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _field(data: Any, key: str) -> Any:
    """A required field of an lncrawl reply, or a user-facing error if the reply is not shaped
    as expected (a version mismatch, or an error payload)."""
    try:
        return data[key]
    except (KeyError, IndexError, TypeError):
        raise WebnovelError("The web-novel server sent an unexpected reply.") from None


@dataclass(frozen=True)
class Job:
    """A crawl/render job. ``novel_id`` is only set once a fetch job has succeeded."""

    id: str
    status: JobStatus
    progress: int
    done: bool
    error: str
    title: str
    novel_id: str | None

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Job:
        extra = data.get("extra") or {}
        try:
            status = JobStatus(data["status"])
        except (KeyError, ValueError):
            status = JobStatus.FAILED
        return cls(
            id=data.get("id", ""),
            status=status,
            progress=_to_int(data.get("progress")),
            done=bool(data.get("is_done")),
            error=data.get("error") or extra.get("failure_detail") or "",
            title=data.get("job_title", ""),
            novel_id=extra.get("novel_id"),
        )


@dataclass(frozen=True)
class Artifact:
    """A produced file for a novel. ``output_file`` is the path under ``/static/``."""

    novel_id: str
    fmt: str
    file_name: str
    file_size: int
    output_file: str
    created_at: int

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Artifact:
        return cls(
            novel_id=data.get("novel_id", ""),
            fmt=data.get("format", ""),
            file_name=data.get("file_name", ""),
            file_size=_to_int(data.get("file_size")),
            output_file=data.get("output_file", ""),
            created_at=_to_int(data.get("created_at")),
        )


class WebnovelClient:
    """A thin, synchronous REST client for one lncrawl server and one account.

    lncrawl authenticates API calls with HTTP Basic (the account's username/email and
    password); its short-lived "API tokens" are not accepted as bearer credentials. The
    EPUB download is the exception: ``/static`` ignores the Authorization header and wants
    a login token in the query string, so the client logs in for that one call.

    One client serves the whole app, from any thread. Its :class:`httpx.Client` (connection pool
    and TLS setup) is made on first use.
    """

    def __init__(
        self,
        base_url: str,
        username: str,
        password: str,
        *,
        verify_tls: bool = True,
        timeout: float = 60.0,
        max_download_bytes: int | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._username = username
        self._password = password
        self._verify_tls = verify_tls
        self._timeout = timeout
        self._max_download_bytes = max_download_bytes
        self._lock = threading.Lock()
        self._client: httpx.Client | None = None

    @property
    def _http(self) -> httpx.Client:
        with self._lock:
            if self._client is None:
                import httpx  # imported on first use: it takes about 2 MB of memory

                self._client = httpx.Client(
                    base_url=self._base_url,
                    auth=httpx.BasicAuth(self._username, self._password),
                    verify=self._verify_tls,
                    timeout=self._timeout,
                    follow_redirects=True,
                )
            return self._client

    @_http.setter
    def _http(self, client: httpx.Client) -> None:  # tests put a mock transport here
        self._client = client

    @classmethod
    def from_settings(cls, settings: Settings) -> WebnovelClient | None:
        """Build a client from configuration, or None when the feature is unconfigured."""
        if not (settings.lncrawl_url and settings.lncrawl_username and settings.lncrawl_password):
            return None
        return cls(
            settings.lncrawl_url,
            settings.lncrawl_username,
            settings.lncrawl_password,
            verify_tls=settings.lncrawl_verify_tls,
            timeout=settings.lncrawl_timeout,
            max_download_bytes=settings.max_upload_bytes,
        )

    # -- low level ----------------------------------------------------------------------------

    def _json(self, method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
        import httpx

        try:
            resp = self._http.request(method, path, json=payload)
            resp.raise_for_status()
            return resp.json()
        except ValueError as exc:  # not JSON
            raise WebnovelError("The web-novel server sent an unexpected reply.") from exc
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            raise _status_error(
                status, f"The web-novel server rejected the request ({status})."
            ) from exc
        except httpx.ReadTimeout as exc:
            raise WebnovelNoAnswer("The web-novel server did not answer in time.") from exc
        except httpx.HTTPError as exc:
            raise WebnovelUnavailable(f"Could not reach the web-novel server: {exc}.") from exc

    # -- submitting jobs ----------------------------------------------------------------------

    def submit_fetch(self, url: str, *, full: bool = True) -> str:
        """Start crawling a novel: with ``full``, its chapters too; without, only its details
        and chapter list (quick). Returns the job id to poll."""
        job = self._json("POST", "/api/job/create/fetch-novels", {"urls": [url], "full": full})
        return str(_field(job, "id"))

    def submit_make_epub(self, novel_id: str) -> str:
        """Start rendering a crawled novel to EPUB. Returns the job id to poll."""
        payload = {"novel_id": novel_id, "formats": ["epub"]}
        job = self._json("POST", "/api/job/create/make-artifacts", payload)
        return str(_field(job, "id"))

    def submit_fetch_latest(self, novel_id: str) -> str:
        """Refresh metadata, download every chapter lncrawl has no text for yet and render a
        fresh EPUB, in one job (the refresh button, and the second step of linking a book)."""
        payload = {"novel_id": novel_id}
        job = self._json("POST", "/api/job/create/fetch-latest", payload)
        return str(_field(job, "id"))

    # -- polling ------------------------------------------------------------------------------

    def job(self, job_id: str) -> Job:
        return Job.from_json(self._json("GET", f"/api/job/{job_id}"))

    def cancel_job(self, job_id: str) -> None:
        self._json("POST", f"/api/job/{job_id}/cancel")

    # -- artifacts ----------------------------------------------------------------------------

    def latest_epub(self, novel_id: str) -> Artifact:
        """The newest EPUB for a novel. Look up by novel_id — not by the submitted job id,
        whose artifacts are produced by a child job."""
        data = self._json("GET", f"/api/novel/{novel_id}/artifacts")
        if not isinstance(data, list):
            raise WebnovelError("The web-novel server sent an unexpected reply.")
        epubs = [
            Artifact.from_json(a)
            for a in data
            if isinstance(a, dict) and a.get("format") == "epub" and a.get("is_available")
        ]
        if not epubs:
            raise WebnovelError("The web-novel server produced no EPUB for this novel.")
        return max(epubs, key=lambda a: a.created_at)

    def _login_token(self) -> str:
        """A short-lived login token for the one endpoint (``/static``) that needs it."""
        import httpx

        try:
            resp = self._http.post(
                "/api/auth/login", json={"email": self._username, "password": self._password}
            )
            resp.raise_for_status()
            return str(_field(resp.json(), "token"))
        except ValueError as exc:  # not JSON
            raise WebnovelError("The web-novel server sent an unexpected reply.") from exc
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            raise _status_error(
                status, f"The web-novel server rejected the sign-in ({status})."
            ) from exc
        except httpx.HTTPError as exc:
            raise WebnovelUnavailable(f"Could not sign in to the web-novel server: {exc}.") from exc

    def download_epub(self, artifact: Artifact, dest: Path) -> Path:
        """Stream the EPUB to ``dest``. The /static guard reads the token from the query
        string (the Authorization header is ignored there), so a login token is passed."""
        import httpx

        dest.parent.mkdir(parents=True, exist_ok=True)
        # The path comes from the server's reply and goes next to a login token: only a plain
        # relative path is followed, and never a redirect (which would carry the token along).
        parts = artifact.output_file.split("/")
        if (
            not artifact.output_file
            or artifact.output_file.startswith(("/", "\\"))
            or "://" in artifact.output_file
            or any(part in ("", ".", "..") or "\\" in part for part in parts)
        ):
            raise WebnovelError("The web-novel server sent an unexpected file path.")
        token = self._login_token()
        try:
            with self._http.stream(
                "GET",
                f"/static/{artifact.output_file}",
                params={"token": token},
                follow_redirects=False,
            ) as resp:
                resp.raise_for_status()
                limit = self._max_download_bytes
                written = 0
                with dest.open("wb") as fh:
                    for chunk in resp.iter_bytes(1024 * 64):
                        written += len(chunk)
                        if limit is not None and written > limit:
                            raise WebnovelError("The EPUB is larger than the upload limit.")
                        fh.write(chunk)
        except WebnovelError:
            dest.unlink(missing_ok=True)
            raise
        except httpx.HTTPStatusError as exc:
            dest.unlink(missing_ok=True)
            status = exc.response.status_code
            raise _status_error(
                status, f"The web-novel server rejected the download ({status})."
            ) from exc
        except httpx.HTTPError as exc:
            dest.unlink(missing_ok=True)
            raise WebnovelUnavailable(f"Could not download the EPUB: {exc}.") from exc
        finally:
            # A login may have set a cookie. The client lives on, and once that cookie expired
            # it could get in the way of the password.
            self._http.cookies.clear()
        if artifact.file_size and dest.stat().st_size != artifact.file_size:
            dest.unlink(missing_ok=True)
            raise WebnovelError("The downloaded EPUB was incomplete; try again.")
        return dest
