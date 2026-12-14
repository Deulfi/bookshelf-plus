#!/usr/bin/env bash
# lncrawl-flaresolverr.sh: let lightnovel-crawler (lncrawl) use FlareSolverr for Cloudflare.
#
# For lncrawl running as an OCI-image container on Proxmox VE. Run it on the Proxmox host.
# An image update replaces the container's root filesystem, so the patch is installed from
# outside and put back after updates by a hookscript. Details: the Bookshelf wiki page
# https://github.com/Deulfi/bookshelf-plus/wiki/lncrawl-and-FlareSolverr
#
# Usage:
#   lncrawl-flaresolverr.sh install  --vmid ID --url URL [--impersonate auto|chrome|firefox]
#                                    [--data-dir /data] [--no-restart]
#   lncrawl-flaresolverr.sh status   --vmid ID
#   lncrawl-flaresolverr.sh test     --vmid ID [--site https://example.com/]
#   lncrawl-flaresolverr.sh remove   --vmid ID [--no-restart]
#   lncrawl-flaresolverr.sh hook-on  --vmid ID   # re-install after image updates
#   lncrawl-flaresolverr.sh hook-off --vmid ID
#
#   --url          the FlareSolverr endpoint, e.g. http://192.168.1.20:8191. Written to
#                  flaresolverr.json on the data volume; without --url, install keeps that
#                  file as it is (that is how the hook re-installs after an update)
#   --impersonate  the browser lncrawl's own requests pretend to be; must match the browser
#                  the solver drives. auto (default) asks the service: chrome for stock
#                  FlareSolverr, firefox for Camoufox-based ones such as Solverr
#   --data-dir     lncrawl's data volume inside the container (default /data); the settings
#                  file flaresolverr.json goes there
set -euo pipefail

VMID=""
FS_URL=""
DATA_DIR="/data"
IMPERSONATE="auto"
RESTART=1
TEST_SITE="https://nowsecure.nl/"
SNIPPET_STORAGE="local"
SNIPPET_DIR="/var/lib/vz/snippets"
SELF_NAME="lncrawl-flaresolverr.sh"
MODULE="lncrawl_flaresolverr"
LOG_TAG="lncrawl-flaresolverr"

log() { echo "[$LOG_TAG] $*"; logger -t "$LOG_TAG" -- "$*" 2>/dev/null || true; }
die() { log "error: $*"; exit 1; }

# ----------------------------------------------------------------------------- #
# The Python side
# ----------------------------------------------------------------------------- #

python_module() {
cat <<'PYEOF'
"""FlareSolverr as lncrawl's Cloudflare solver. Installed by lncrawl-flaresolverr.sh.

Loaded at interpreter start by lncrawl_flaresolverr.pth. It does nothing until lncrawl
imports lncrawl.services.scraper, then replaces ScraperService._build_solver. Settings
come from flaresolverr.json in lncrawl's data directory ($LNCRAWL_DATA_PATH, /data in the
official image), overridden by the FLARESOLVERR_URL / FLARESOLVERR_ENABLED environment
variables.
"""
from __future__ import annotations

import importlib.abc
import importlib.machinery
import json
import logging
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

PATCH_VERSION = 2
TARGET = "lncrawl.services.scraper"
CONFIG_FILE = os.path.join(os.environ.get("LNCRAWL_DATA_PATH") or "/data", "flaresolverr.json")

logger = logging.getLogger("lncrawl.flaresolverr")


def load_settings() -> dict:
    # impersonation: which browser lncrawl's own requests pretend to be when they replay a
    # clearance. It must match the solver's browser: chrome for stock FlareSolverr,
    # firefox for Solverr/Byparr-style Camoufox services. "auto" asks the service.
    # managed: also use the service as lncrawl's last-resort "managed" tier, which takes
    # the page itself from the service. Needed for sites that challenge lncrawl's own
    # requests but let the service's browser straight through: then no clearance cookie
    # is ever issued, so there is nothing for the solver to hand back.
    settings = {
        "enabled": True,
        "url": "http://localhost:8191",
        "impersonation": "auto",
        "managed": True,
    }
    try:
        with open(CONFIG_FILE, encoding="utf-8") as fh:
            settings.update(json.load(fh))
    except FileNotFoundError:
        pass
    except Exception as exc:  # a broken file must not stop lncrawl from starting
        logger.warning("could not read %s: %s", CONFIG_FILE, exc)
    if os.environ.get("FLARESOLVERR_URL"):
        settings["url"] = os.environ["FLARESOLVERR_URL"]
    if os.environ.get("FLARESOLVERR_ENABLED"):
        settings["enabled"] = os.environ["FLARESOLVERR_ENABLED"].lower() in ("1", "true", "yes")
    settings["url"] = str(settings["url"]).rstrip("/")
    if not settings["url"].endswith("/v1"):
        settings["url"] += "/v1"
    return settings


def _proxy_arg(proxy):
    """FlareSolverr's proxy object: credentials go in their own fields."""
    if not proxy:
        return None
    parts = urllib.parse.urlsplit(proxy)
    if not parts.username:
        return {"url": proxy}
    host = parts.hostname or ""
    if parts.port:
        host = f"{host}:{parts.port}"
    return {
        "url": urllib.parse.urlunsplit((parts.scheme, host, parts.path, "", "")),
        "username": urllib.parse.unquote(parts.username),
        "password": urllib.parse.unquote(parts.password or ""),
    }


def _domain_matches(host: str, domain: str) -> bool:
    domain = (domain or "").lstrip(".").lower()
    host = host.lower()
    return not domain or host == domain or host.endswith("." + domain)


def _browser_of(user_agent: str) -> str:
    return "firefox" if "Firefox/" in user_agent else "chrome"


def detect_impersonation(url: str) -> str:
    """Ask the service which browser it drives; "" when it cannot tell."""
    base = url[: -len("/v1")] + "/"
    try:
        with urllib.request.urlopen(base, timeout=10) as resp:
            body = resp.read(200_000).decode("utf-8", "replace")
    except Exception as exc:
        logger.warning("could not ask %s which browser it drives: %s", base, exc)
        return ""
    try:
        # Stock FlareSolverr: {"msg": "FlareSolverr is ready!", "userAgent": "...Chrome/..."}
        user_agent = json.loads(body).get("userAgent") or ""
        if user_agent:
            return _browser_of(user_agent)
    except (ValueError, AttributeError):
        pass
    if "camoufox" in body.lower() or "firefox" in body.lower():
        return "firefox"
    return ""


class FlareSolverr:
    def __init__(self, url: str) -> None:
        self.url = url

    def _ask(self, target: str, proxy, timeout: float, *, force_browser: bool = False) -> dict:
        payload = {"cmd": "request.get", "url": target, "maxTimeout": int(timeout * 1000)}
        if force_browser:
            # Solverr answers from a curl tier first, which returns the page but never
            # a cf_clearance; a solve needs the cookie. Stock FlareSolverr ignores this.
            payload["forceBrowser"] = True
        proxy_arg = _proxy_arg(proxy)
        if proxy_arg:
            payload["proxy"] = proxy_arg
        request = urllib.request.Request(
            self.url,
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        started = time.monotonic()
        try:
            with urllib.request.urlopen(request, timeout=timeout + 30) as resp:
                data = json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            # FlareSolverr answers failures with a 500 and a JSON body that says why
            try:
                data = json.loads(exc.read())
            except Exception:
                raise self._error(f"FlareSolverr at {self.url} answered HTTP {exc.code}") from exc
        except (urllib.error.URLError, OSError) as exc:
            raise self._error(f"FlareSolverr at {self.url} is unreachable: {exc}") from exc
        if data.get("status") != "ok":
            raise self._error(f"FlareSolverr failed on {target}: {data.get('message') or data}")
        logger.info("FlareSolverr answered %s in %.1fs", target, time.monotonic() - started)
        return data["solution"]

    @staticmethod
    def _error(message: str):
        from scraper.browser import SolveError

        return SolveError(message)

    def solve(self, url, *, proxy=None, profile_dir=None, timeout=60.0):
        from scraper.browser import SolveResult, clearance_deadline

        solution = self._ask(url, proxy, timeout, force_browser=True)
        host = urllib.parse.urlsplit(solution.get("url") or url).hostname or ""
        cookies, expiries = {}, {}
        for cookie in solution.get("cookies") or []:
            if not _domain_matches(host, cookie.get("domain", "")):
                continue
            cookies[cookie["name"]] = cookie.get("value", "")
            expires = cookie.get("expires") or cookie.get("expiry") or 0
            if isinstance(expires, (int, float)) and expires > 0:
                expiries[cookie["name"]] = float(expires)
        user_agent = solution.get("userAgent") or ""
        if not user_agent:
            raise self._error("FlareSolverr returned no User-Agent")
        return SolveResult(
            cookies=cookies,
            user_agent=user_agent,
            expires_at=clearance_deadline(expiries),
        )

    def render(self, url, *, wait_for=None, proxy=None, profile_dir=None, timeout=60.0):
        from scraper.browser import RenderError

        html = self._ask(url, proxy, timeout).get("response") or ""
        if wait_for:
            from bs4 import BeautifulSoup

            if BeautifulSoup(html, "html.parser").select_one(wait_for) is None:
                raise RenderError(f"{wait_for!r} not found in FlareSolverr's page for {url}")
        return html


def build_solver():
    settings = load_settings()
    if not settings["enabled"]:
        return None
    from scraper.browser import CallableSolver

    class FlareSolverrSolver(CallableSolver):
        # A remote service: do not queue behind the local Firefox/Chromium browser slot
        engine = "flaresolverr"
        interactive = False

        def __init__(self, client: FlareSolverr, impersonation: str) -> None:
            super().__init__(self._solve, name="flaresolverr", renderer=client.render)
            self._client = client
            self._fixed = impersonation in ("chrome", "firefox")
            self.impersonation = impersonation if self._fixed else "chrome"
            if not self._fixed:
                detected = detect_impersonation(client.url)
                if detected:
                    self.impersonation = detected

        def _solve(self, url, **kwargs):
            result = self._client.solve(url, **kwargs)
            # lncrawl replays the clearance with this TLS fingerprint, which has to
            # match the browser that earned it; follow what the service actually used
            if not self._fixed:
                actual = _browser_of(result.user_agent)
                if actual != self.impersonation:
                    logger.info("the solver drives %s; lncrawl impersonates it from now on", actual)
                    self.impersonation = actual
            return result

    solver = FlareSolverrSolver(FlareSolverr(settings["url"]), str(settings["impersonation"]))
    logger.info(
        "Cloudflare challenges go to %s (lncrawl impersonates %s)",
        settings["url"],
        solver.impersonation,
    )
    return solver


def build_provider():
    """The managed-tier provider, or None when switched off."""
    settings = load_settings()
    if not (settings["enabled"] and settings.get("managed", True)):
        return None
    client = FlareSolverr(settings["url"])

    def provider(method, url, **options):
        import requests
        from scraper.exceptions import TierUnavailable

        if method.upper() != "GET":
            raise TierUnavailable("flaresolverr", f"only GET is forwarded, not {method}", url)
        timeout = options.get("timeout") or 60.0
        if isinstance(timeout, (tuple, list)):
            timeout = max(timeout)
        solution = client._ask(url, None, float(timeout))
        response = requests.Response()
        # The origin's own status, not FlareSolverr's: a 200 wrapping the site's 403
        # would read as a successful scrape of a block page
        response.status_code = int(solution.get("status") or 200)
        response.url = solution.get("url") or url
        headers = solution.get("headers") or {}
        if isinstance(headers, dict):
            response.headers.update({k: str(v) for k, v in headers.items()})
        # The body arrives decoded; drop headers that describe the wire encoding
        for name in ("content-encoding", "content-length", "transfer-encoding"):
            response.headers.pop(name, None)
        response._content = (solution.get("response") or "").encode("utf-8")
        response.encoding = "utf-8"
        response.reason = "OK" if response.status_code < 400 else "Error"
        return response

    return provider


def patch(module) -> None:
    service = getattr(module, "ScraperService", None)
    original = getattr(service, "_build_solver", None)
    if original is None:
        logger.warning("lncrawl-flaresolverr: ScraperService._build_solver not found; not patched")
        return
    if getattr(original, "_flaresolverr", False):
        return

    def _build_solver(self):
        try:
            solver = build_solver()
        except Exception:
            logger.exception("lncrawl-flaresolverr: falling back to the built-in browser solver")
            solver = None
        return solver if solver is not None else original(self)

    _build_solver._flaresolverr = True
    service._build_solver = _build_solver

    original_config = getattr(service, "_crawl_config", None)
    if original_config is None:
        logger.warning("lncrawl-flaresolverr: ScraperService._crawl_config not found; no managed tier")
        return

    def _crawl_config(self, *args, **kwargs):
        config = original_config(self, *args, **kwargs)
        # Probes ask one question of many sites at once (the search fan-out); sending
        # each of those through a browser would only cost the search its deadline
        if kwargs.get("probe") or getattr(config, "managed", None) is not None:
            return config
        try:
            config.managed = build_provider()
        except Exception:
            logger.exception("lncrawl-flaresolverr: no managed tier")
        return config

    service._crawl_config = _crawl_config


class _Loader(importlib.abc.Loader):
    def __init__(self, inner) -> None:
        self.inner = inner

    def create_module(self, spec):
        return self.inner.create_module(spec)

    def exec_module(self, module) -> None:
        self.inner.exec_module(module)
        try:
            patch(module)
        except Exception:
            logger.exception("lncrawl-flaresolverr: patch failed")


class _Finder(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name != TARGET:
            return None
        spec = importlib.machinery.PathFinder.find_spec(name, path)
        if spec is not None and spec.loader is not None:
            spec.loader = _Loader(spec.loader)
        return spec


def install() -> None:
    if TARGET in sys.modules:
        patch(sys.modules[TARGET])
    elif not any(isinstance(f, _Finder) for f in sys.meta_path):
        sys.meta_path.insert(0, _Finder())
PYEOF
}

# Prints JSON: whether the patch is active in a fresh interpreter, and the solver it builds
python_status() {
cat <<'PYEOF'
import json, os, sys
out = {"python": sys.version.split()[0]}
try:
    import lncrawl_flaresolverr as m
    out["module"] = True
    out["patch_version"] = m.PATCH_VERSION
    out["settings"] = m.load_settings()
except ImportError:
    out["module"] = False
try:
    from lncrawl.services import scraper as s
    out["patched"] = bool(getattr(s.ScraperService._build_solver, "_flaresolverr", False))
except Exception as exc:
    out["patched"] = False
    out["import_error"] = repr(exc)
try:
    out["lncrawl_version"] = open("/app/lncrawl/VERSION").read().strip()
except OSError:
    pass
print(json.dumps(out))
PYEOF
}

# Asks FlareSolverr for a clearance through the patched solver, the way lncrawl would
python_test() {
cat <<'PYEOF'
import sys, time
import lncrawl_flaresolverr as m
solver = m.build_solver()
if solver is None:
    sys.exit(f"FlareSolverr is disabled in {m.CONFIG_FILE}")
site = sys.argv[1]
start = time.time()
result = solver.solve(site, timeout=60)
print(f"site:        {site}")
print(f"took:        {time.time() - start:.1f}s")
print(f"user agent:  {result.user_agent}")
print(f"impersonate: {solver.impersonation}")
print(f"cookies:     {', '.join(sorted(result.cookies)) or '(none)'}")
print(f"clearance:   {'yes' if result.cleared else 'no (site had no challenge, or it failed)'}")
if result.expires_at:
    print(f"valid for:   {result.expires_at - time.time():.0f}s")
PYEOF
}

# ----------------------------------------------------------------------------- #
# Container helpers
# ----------------------------------------------------------------------------- #

PY=/app/.venv/bin/python

running() { pct status "$VMID" 2>/dev/null | grep -q running; }

cexec() { pct exec "$VMID" -- "$@"; }

# Runs a Python script the way the app sees packages. lncrawl is importable only from
# /app: the app starts there with `python -m lncrawl`, which puts its working directory
# on sys.path, and the editable install's own finder does not find it. A script run
# from /tmp gets /tmp on sys.path instead, hence PYTHONPATH.
cpy() { cexec env -C /app PYTHONPATH=/app "$PY" "$@"; }

wait_running() {
    local i
    for i in $(seq 1 60); do
        if running && cexec true 2>/dev/null; then return 0; fi
        sleep 2
    done
    die "container $VMID is not running"
}

site_packages() {
    cexec "$PY" -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])'
}

push_text() { # push_text <content-producing function> <dest path>
    local tmp
    tmp=$(mktemp)
    "$1" >"$tmp"
    pct push "$VMID" "$tmp" "$2" --perms 0644
    rm -f "$tmp"
}

is_patched() {
    local sp
    sp=$(site_packages) || return 1
    cexec test -f "$sp/$MODULE.pth" -a -f "$sp/$MODULE.py"
}

restart_container() {
    log "restarting container $VMID"
    pct reboot "$VMID"
}

# ----------------------------------------------------------------------------- #
# Commands
# ----------------------------------------------------------------------------- #

cmd_install() {
    wait_running
    cexec test -x "$PY" || die "$PY not found in container $VMID; is this the lncrawl image?"
    if [[ -z $FS_URL ]] && ! cexec test -f "$DATA_DIR/flaresolverr.json"; then
        die "no $DATA_DIR/flaresolverr.json yet: give the FlareSolverr address with --url"
    fi
    local sp
    sp=$(site_packages)

    push_text python_module "$sp/$MODULE.py"
    printf 'import %s; %s.install()\n' "$MODULE" "$MODULE" >"/tmp/$MODULE.pth.$$"
    pct push "$VMID" "/tmp/$MODULE.pth.$$" "$sp/$MODULE.pth" --perms 0644
    rm -f "/tmp/$MODULE.pth.$$"

    # The settings live on the data volume, which an image update keeps. Written only when
    # --url is given, so a re-install after an update keeps any edits made to the file.
    if [[ -n $FS_URL ]]; then
        printf '{\n  "enabled": true,\n  "url": "%s",\n  "impersonation": "%s",\n  "managed": true\n}\n' \
            "$FS_URL" "$IMPERSONATE" >"/tmp/$MODULE.json.$$"
        pct push "$VMID" "/tmp/$MODULE.json.$$" "$DATA_DIR/flaresolverr.json" --perms 0644
        rm -f "/tmp/$MODULE.json.$$"
    fi

    log "patch installed in $sp (settings: $DATA_DIR/flaresolverr.json)"
    cmd_status_quiet || die "patch is in place but lncrawl does not pick it up; run '$0 status'"
    if [[ $RESTART == 1 ]]; then restart_container; else log "not restarted; lncrawl uses it after the next restart"; fi
}

cmd_status_quiet() {
    local tmp out
    tmp=$(mktemp)
    python_status >"$tmp"
    pct push "$VMID" "$tmp" /tmp/lncrawl_flaresolverr_status.py
    rm -f "$tmp"
    out=$(cpy /tmp/lncrawl_flaresolverr_status.py)
    echo "$out"
    grep -q '"patched": true' <<<"$out"
}

cmd_status() {
    running || die "container $VMID is not running"
    if cmd_status_quiet; then log "patched"; else log "NOT patched"; return 1; fi
    if pct config "$VMID" | grep -q "hookscript:.*$SELF_NAME"; then
        log "hookscript is on: the patch is re-applied after updates"
    else
        log "hookscript is off"
    fi
}

cmd_test() {
    running || die "container $VMID is not running"
    local tmp
    tmp=$(mktemp)
    python_test >"$tmp"
    pct push "$VMID" "$tmp" /tmp/lncrawl_flaresolverr_test.py
    rm -f "$tmp"
    cpy /tmp/lncrawl_flaresolverr_test.py "$TEST_SITE"
}

cmd_remove() {
    wait_running
    local sp
    sp=$(site_packages)
    cexec rm -f "$sp/$MODULE.py" "$sp/$MODULE.pth"
    cexec rm -rf "$sp/__pycache__/$MODULE".*
    log "patch removed (kept $DATA_DIR/flaresolverr.json)"
    if [[ $RESTART == 1 ]]; then restart_container; fi
}

cmd_hook_on() {
    [[ -d $SNIPPET_DIR ]] || die "$SNIPPET_DIR does not exist; enable 'Snippets' on storage '$SNIPPET_STORAGE'"
    local self
    self=$(readlink -f "$0")
    if [[ $self != "$SNIPPET_DIR/$SELF_NAME" ]]; then
        install -m 0755 "$self" "$SNIPPET_DIR/$SELF_NAME"
    fi
    # Proxmox calls the hook with only the container ID, so it reads this from its own copy
    sed -i "s|^DATA_DIR=.*|DATA_DIR=\"$DATA_DIR\"|" "$SNIPPET_DIR/$SELF_NAME"
    pct set "$VMID" --hookscript "$SNIPPET_STORAGE:snippets/$SELF_NAME"
    log "hookscript set on $VMID: $SNIPPET_STORAGE:snippets/$SELF_NAME"
    if running && ! is_patched; then cmd_install; fi
}

cmd_hook_off() {
    pct set "$VMID" --delete hookscript
    log "hookscript removed from $VMID (the patch stays until the next update)"
}

# Called by Proxmox as: <script> <vmid> <phase>
hook() {
    VMID=$1
    [[ $2 == post-start ]] || exit 0
    # Hooks run while Proxmox holds the container lock, so pct exec / pct reboot from here
    # would deadlock. Detach and do the work once the start has finished.
    setsid bash -c "sleep 5; '$0' auto --vmid '$VMID'" </dev/null >/dev/null 2>&1 &
    exit 0
}

cmd_auto() {
    wait_running
    if ! is_patched; then
        log "container $VMID started without the patch (image updated?); re-applying"
        cmd_install
    fi
}

# ----------------------------------------------------------------------------- #

if [[ $# -ge 2 && $1 =~ ^[0-9]+$ ]]; then hook "$@"; fi

command -v pct >/dev/null || die "run this on the Proxmox host (pct not found)"

CMD=${1:-}
shift || true
while [[ $# -gt 0 ]]; do
    case $1 in
        --vmid) VMID=$2; shift 2 ;;
        --url) FS_URL=$2; shift 2 ;;
        --site) TEST_SITE=$2; shift 2 ;;
        --impersonate) IMPERSONATE=$2; shift 2 ;;
        --no-restart) RESTART=0; shift ;;
        --data-dir) DATA_DIR=$2; shift 2 ;;
        *) die "unknown option $1" ;;
    esac
done

if [[ -n $CMD && -z $VMID ]]; then
    die "--vmid is required (the ID of the lncrawl container)"
fi

case $CMD in
    install) cmd_install ;;
    status) cmd_status ;;
    test) cmd_test ;;
    remove) cmd_remove ;;
    hook-on) cmd_hook_on ;;
    hook-off) cmd_hook_off ;;
    auto) cmd_auto ;;
    *) sed -n '2,25p' "$0" | sed 's/^# \{0,1\}//'; exit 1 ;;
esac
