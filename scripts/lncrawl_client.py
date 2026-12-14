#!/usr/bin/env python3
"""Reference client for lncrawl's REST API (lightnovel-crawler >= 4.x "server" mode).

A standalone, synchronous probe that drives the full "turn a web-novel URL into an
EPUB" flow against a remote lncrawl instance, and the basis for a Bookshelf service
module (which would use httpx + the app's error types instead of requests/prints).

Verified live against lncrawl 4.14.0. The contract it encodes:

    POST /api/auth/login            {email, password}            -> {token, user}
      -> Authorization: Bearer <token>   on every /api/... call
    POST /api/job/create/fetch-novels    {urls:[url], full:bool} -> Job
      -> on SUCCESS: novel_id = job.extra["novel_id"]
    POST /api/job/create/make-artifacts  {novel_id, formats}     -> Job
    GET  /api/job/{id}                                           -> Job (poll)
    GET  /api/novel/{novel_id}/artifacts                         -> [Artifact]
    GET  /static/{artifact.output_file}?token=<token>           -> the .epub bytes
    POST /api/job/create/fetch-latest    {novel_id}              -> Job   (refresh)

Gotchas baked in below (all learned from live data):
  * Key off novel_id, never the submitted job id: artifacts are produced by child
    jobs, and the same title can exist as several distinct novels.
  * The /static download guard reads the token from the ?token= QUERY param ONLY;
    the Authorization header returns 403 there.
  * JobStatus is serialised as an int (see JobStatus below).
  * Crawls fail routinely when a source blocks the server; FAILED is a normal
    outcome a caller must surface, not an exception to hide.

Personal use only. Usage:
    python scripts/lncrawl_client.py --base https://lncrawler.pve.lan --insecure \\
        --email admin --password admin --out ./out "<novel source url>"
    python scripts/lncrawl_client.py ... --refresh <novel_id>
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from urllib.parse import quote

import requests

# --- JobStatus (serialised as an int by the server) -------------------------
PENDING, RUNNING, SUCCESS, FAILED, CANCELED, PAUSED = range(6)
STATUS_NAME = {
    PENDING: "pending",
    RUNNING: "running",
    SUCCESS: "success",
    FAILED: "failed",
    CANCELED: "canceled",
    PAUSED: "paused",
}


class LncrawlError(RuntimeError):
    """Any failure talking to lncrawl, or a job that did not reach SUCCESS."""


class LncrawlClient:
    """Thin REST client for one lncrawl server + one user."""

    def __init__(self, base_url: str, *, verify_tls: bool = True, timeout: float = 30.0):
        self.base = base_url.rstrip("/")
        self.timeout = timeout
        self.token: str | None = None
        self._http = requests.Session()
        self._http.verify = verify_tls

    # -- low level ----------------------------------------------------------
    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"} if self.token else {}

    def _request(self, method: str, path: str, *, json: dict | None = None) -> dict | list:
        resp = self._http.request(
            method,
            f"{self.base}{path}",
            json=json,
            headers=self._headers(),
            timeout=self.timeout,
        )
        if not resp.ok:
            raise LncrawlError(f"{method} {path} -> HTTP {resp.status_code}: {resp.text[:300]}")
        return resp.json()

    # -- auth ---------------------------------------------------------------
    def login(self, email: str, password: str) -> dict:
        data = self._request("POST", "/api/auth/login", json={"email": email, "password": password})
        self.token = data["token"]
        return data["user"]

    def mint_token(self) -> str:
        """Issue a dedicated API token so the caller need not store the password."""
        data = self._request("POST", "/api/auth/me/create-token", json={})
        return data["token"]

    # -- jobs ---------------------------------------------------------------
    def get_job(self, job_id: str) -> dict:
        return self._request("GET", f"/api/job/{job_id}")  # type: ignore[return-value]

    def wait_for_job(self, job_id: str, *, poll: float = 3.0, on_progress=None) -> dict:
        """Poll a job until it is done. Return the job on SUCCESS, raise otherwise."""
        while True:
            job = self.get_job(job_id)
            if on_progress:
                on_progress(job)
            if job.get("is_done"):
                status = job.get("status")
                if status == SUCCESS:
                    return job
                raise LncrawlError(
                    f"job {job_id} {STATUS_NAME.get(status, status)}: "
                    f"{job.get('error') or job.get('extra', {}).get('failure_detail') or 'no detail'}"
                )
            time.sleep(poll)

    def fetch_novel(self, url: str, *, full: bool = True, **wait_kw) -> str:
        """Crawl a novel (and, with full=True, its chapters). Return its novel_id."""
        job = self._request("POST", "/api/job/create/fetch-novels", json={"urls": [url], "full": full})
        done = self.wait_for_job(job["id"], **wait_kw)
        novel_id = (done.get("extra") or {}).get("novel_id")
        if not novel_id:
            raise LncrawlError(f"fetch-novels job {job['id']} finished without a novel_id in extra")
        return novel_id

    def make_epub(self, novel_id: str, **wait_kw) -> dict:
        job = self._request(
            "POST", "/api/job/create/make-artifacts", json={"novel_id": novel_id, "formats": ["epub"]}
        )
        return self.wait_for_job(job["id"], **wait_kw)

    def fetch_latest(self, novel_id: str, **wait_kw) -> dict:
        """Refresh metadata, pull new chapters, and re-render artifacts in one job."""
        job = self._request("POST", "/api/job/create/fetch-latest", json={"novel_id": novel_id})
        return self.wait_for_job(job["id"], **wait_kw)

    # -- artifacts ----------------------------------------------------------
    def latest_epub(self, novel_id: str) -> dict:
        """Return the newest available EPUB artifact for a novel (lookup by novel_id)."""
        arts = self._request("GET", f"/api/novel/{novel_id}/artifacts")
        epubs = [
            a for a in arts if a.get("format") == "epub" and a.get("is_available")  # type: ignore[union-attr]
        ]
        if not epubs:
            raise LncrawlError(f"no available EPUB artifact for novel {novel_id}")
        return max(epubs, key=lambda a: a.get("created_at", 0))

    def download_artifact(self, artifact: dict, dest: Path) -> Path:
        """Stream an artifact to dest. The /static guard needs the token as a query param."""
        # output_file is like novels/<id>/artifacts/<name>.epub; keep its slashes.
        rel = quote(artifact["output_file"], safe="/")
        url = f"{self.base}/static/{rel}"
        with self._http.get(
            url, params={"token": self.token}, stream=True, timeout=self.timeout
        ) as resp:
            if not resp.ok:
                raise LncrawlError(f"download -> HTTP {resp.status_code}: {resp.text[:200]}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            with dest.open("wb") as fh:
                for chunk in resp.iter_content(chunk_size=65536):
                    fh.write(chunk)
        size = artifact.get("file_size")
        if size and dest.stat().st_size != size:
            raise LncrawlError(f"size mismatch: got {dest.stat().st_size}, expected {size}")
        return dest

    # -- high level ---------------------------------------------------------
    def novel_to_epub(self, url: str, dest_dir: Path, *, on_progress=None) -> tuple[str, Path]:
        """Full add-a-webnovel flow. Return (novel_id, epub_path)."""
        novel_id = self.fetch_novel(url, full=True, on_progress=on_progress)
        self.make_epub(novel_id, on_progress=on_progress)
        art = self.latest_epub(novel_id)
        path = self.download_artifact(art, dest_dir / art["file_name"])
        return novel_id, path

    def refresh_to_epub(self, novel_id: str, dest_dir: Path, *, on_progress=None) -> Path:
        """Refresh flow. Return the path to the freshly rendered EPUB."""
        self.fetch_latest(novel_id, on_progress=on_progress)
        art = self.latest_epub(novel_id)
        return self.download_artifact(art, dest_dir / art["file_name"])


def _progress(job: dict) -> None:
    sys.stderr.write(
        f"\r  job {job['id'][:8]} {STATUS_NAME.get(job.get('status'), '?'):8} "
        f"{job.get('progress', 0):3}%  {str(job.get('job_title', ''))[:60]:<60}"
    )
    sys.stderr.flush()
    if job.get("is_done"):
        sys.stderr.write("\n")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="lncrawl reference client")
    p.add_argument("url", nargs="?", help="novel source URL to crawl into an EPUB")
    p.add_argument("--refresh", metavar="NOVEL_ID", help="refresh an existing novel instead")
    p.add_argument("--base", required=True, help="e.g. https://lncrawler.pve.lan")
    p.add_argument("--email", default="admin")
    p.add_argument("--password", default="admin")
    p.add_argument("--out", default=".", help="output directory for the EPUB")
    p.add_argument("--insecure", action="store_true", help="skip TLS verification (self-signed)")
    args = p.parse_args(argv)

    if not args.url and not args.refresh:
        p.error("give a novel URL, or --refresh NOVEL_ID")

    client = LncrawlClient(args.base, verify_tls=not args.insecure)
    user = client.login(args.email, args.password)
    print(f"logged in as {user.get('email')}")

    out = Path(args.out)
    try:
        if args.refresh:
            path = client.refresh_to_epub(args.refresh, out, on_progress=_progress)
            print(f"refreshed -> {path}")
        else:
            novel_id, path = client.novel_to_epub(args.url, out, on_progress=_progress)
            print(f"novel_id={novel_id}")
            print(f"epub -> {path}")
    except LncrawlError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
