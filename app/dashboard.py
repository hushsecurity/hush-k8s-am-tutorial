import base64
import binascii
import hmac
import json
import logging
import os
import signal
import sys
import ssl
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)

# The page, its status and its actions; and, apart, the apps' reports, so that
# exposing the page never exposes the reports.
LISTEN_PORT = int(os.getenv("LISTEN_PORT", "8080"))
REPORT_PORT = int(os.getenv("REPORT_PORT", "8081"))
POLL_INTERVAL_SECONDS = int(os.getenv("POLL_INTERVAL_SECONDS", "15"))
# A pod that missed this many reports in a row is treated as gone.
STALE_AFTER_CYCLES = int(os.getenv("STALE_AFTER_CYCLES", "3"))
MAX_REQUEST_BYTES = 64 * 1024
HUSH_ROLE_PREFIX = "_hush_"
# Names the page needs for the commands and UI values it shows (set by the chart).
TUTORIAL_CONFIG = json.loads(os.getenv("TUTORIAL_CONFIG") or "{}")
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
SERVICE_ACCOUNT_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"
# The page is reached through kubectl port-forward, or under the host names in
# ALLOWED_HOSTS; refusing other Host names keeps a DNS-rebound site from posting
# actions as if it were the page.
LOCAL_HOSTS = ("localhost", "127.0.0.1", "[::1]")
EXTRA_HOSTS = tuple(
    host.strip().lower() for host in os.getenv("ALLOWED_HOSTS", "").split(",") if host.strip()
)
MAX_REPLICAS = 2
# When set, the page and its actions ask for this username and password (HTTP
# Basic). The apps' reports never do: they come from inside the cluster.
BASIC_AUTH = "BASIC_AUTH_USERNAME" in os.environ or "BASIC_AUTH_PASSWORD" in os.environ
BASIC_AUTH_CREDENTIALS = "{}:{}".format(
    os.getenv("BASIC_AUTH_USERNAME", ""), os.getenv("BASIC_AUTH_PASSWORD", "")
).encode("utf-8")
# For a page several people share: each sees that other browsers use it. A
# browser is told of while one of its pages (tabs) checked in lately and it was
# used within the hour.
PRESENCE = os.getenv("PRESENCE") == "true"
PRESENCE_OPEN = 3 * 60
PRESENCE_KEPT = 60 * 60
MAX_ID_LENGTH = 64


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def parse_hush_role(role: str) -> dict:
    """Hush names the roles it mints _hush_<policy id>_<revision>."""
    policy_id, _, revision = role[len(HUSH_ROLE_PREFIX):].rpartition("_")
    return {
        "policyId": policy_id or None,
        "revision": int(revision) if revision.isdigit() else None,
    }


class State:
    """What the apps last reported, and the Hush roles seen in Postgres.

    Held in memory only: a dashboard restart starts empty and refills within
    one report cycle, forgetting roles already removed.
    """

    def __init__(self):
        self.lock = threading.Lock()
        self.pods = {}
        self.roles = {}

    def _expire(self) -> None:
        deadline = time.monotonic() - STALE_AFTER_CYCLES * POLL_INTERVAL_SECONDS
        for pod, entry in list(self.pods.items()):
            if entry["lastSeen"] < deadline:
                del self.pods[pod]

    def _track_roles(self, hush_roles: list) -> None:
        current = set(hush_roles)
        for role in current:
            self.roles[role] = {"retiredAt": None}
        # A role gone from pg_roles was removed by Hush; keep it, marked as such.
        for role, info in self.roles.items():
            if role not in current and not info["retiredAt"]:
                info["retiredAt"] = now_iso()

    def report(self, report: dict) -> None:
        pod = report.get("pod")
        if not pod:
            raise ValueError("report without pod")

        with self.lock:
            self.pods[pod] = {"report": report, "lastSeen": time.monotonic()}
            if report.get("hushRoles") is not None:
                self._track_roles(report["hushRoles"])

    def goodbye(self, pod: str) -> None:
        with self.lock:
            self.pods.pop(pod, None)

    def clear(self) -> None:
        """Forget everything, as a restart would: the pods report again within a cycle."""
        with self.lock:
            self.pods.clear()
            self.roles.clear()

    def snapshot(self) -> dict:
        with self.lock:
            self._expire()
            monotonic_now = time.monotonic()

            pods = []
            in_use = {}
            for pod, entry in sorted(
                self.pods.items(), key=lambda item: (item[1]["report"].get("app") or "", item[0])
            ):
                report = entry["report"]
                pods.append(
                    {**report, "secondsSinceReport": round(monotonic_now - entry["lastSeen"], 1)}
                )
                username = (report.get("credential") or {}).get("username")
                if username:
                    in_use.setdefault(username, []).append(
                        {"pod": pod, "app": report.get("app")}
                    )

            roles = [
                {"name": role, **parse_hush_role(role), **info, "inUseBy": in_use.get(role, [])}
                for role, info in sorted(self.roles.items())
            ]

            return {
                "now": now_iso(),
                "tutorial": TUTORIAL_CONFIG,
                "pollIntervalSeconds": POLL_INTERVAL_SECONDS,
                "pods": pods,
                "roles": roles,
            }


class Presence:
    """The browsers on the page: when the reader last did something in each, and
    its pages open, each with when it last checked in. A page checks in with
    every status it asks for, and says when it closes."""

    def __init__(self):
        self.lock = threading.Lock()
        self.browsers = {}

    def check_in(self, browser: str, page: str, acted: bool = False) -> None:
        at = time.monotonic()
        with self.lock:
            entry = self.browsers.setdefault(browser, {"active": None, "pages": {}})
            entry["pages"] = {p: t for p, t in entry["pages"].items() if at - t <= PRESENCE_OPEN}
            entry["pages"][page] = at
            if acted:
                entry["active"] = at

    def gone(self, browser: str, page: str) -> None:
        with self.lock:
            entry = self.browsers.get(browser)
            if entry:
                entry["pages"].pop(page, None)

    def others(self, browser) -> list:
        """The other browsers open and used within the hour, most recent first:
        how many seconds ago. Closed and quiet ones are forgotten."""
        at = time.monotonic()
        with self.lock:
            found = []
            for key, entry in list(self.browsers.items()):
                is_open = any(at - t <= PRESENCE_OPEN for t in entry["pages"].values())
                recent = entry["active"] is not None and at - entry["active"] <= PRESENCE_KEPT
                if not is_open and not recent:
                    del self.browsers[key]
                elif is_open and recent and key != browser:
                    found.append({"ago": int(at - entry["active"])})
            return sorted(found, key=lambda other: other["ago"])


STATE = State()
PRESENCE_STATE = Presence()


def patch_deployment(name: str, subresource: str, patch: dict, content_type: str) -> None:
    """PATCH one of the tutorial's deployments, as the dashboard's service account."""
    namespace = TUTORIAL_CONFIG["namespace"]
    url = "https://{}:{}/apis/apps/v1/namespaces/{}/deployments/{}{}".format(
        os.environ["KUBERNETES_SERVICE_HOST"],
        os.environ["KUBERNETES_SERVICE_PORT"],
        namespace,
        name,
        subresource,
    )
    # The token is projected and refreshed by the kubelet; read it every time.
    with open(os.path.join(SERVICE_ACCOUNT_DIR, "token")) as token_file:
        token = token_file.read().strip()
    request = urllib.request.Request(
        url,
        data=json.dumps(patch).encode("utf-8"),
        method="PATCH",
        headers={"Authorization": f"Bearer {token}", "Content-Type": content_type},
    )
    context = ssl.create_default_context(cafile=os.path.join(SERVICE_ACCOUNT_DIR, "ca.crt"))
    with urllib.request.urlopen(request, context=context, timeout=10):
        pass


def restart_deployment(name: str) -> None:
    """What kubectl rollout restart does: a new pod template, so new pods."""
    patch_deployment(
        name,
        "",
        {"spec": {"template": {"metadata": {"annotations": {
            "kubectl.kubernetes.io/restartedAt": now_iso()}}}}},
        "application/strategic-merge-patch+json",
    )


def start_over() -> str:
    """Bring every app back as installed, with new pods, and forget what was seen.

    New pods start on their policy's latest credential revision, so a rotation
    done before starting over is not taken for one done after.
    """
    for app in TUTORIAL_CONFIG.get("apps", []):
        replicas = app.get("replicas", 1)
        patch_deployment(
            app["deployment"],
            "/scale",
            {"spec": {"replicas": replicas}},
            "application/merge-patch+json",
        )
        if replicas:
            restart_deployment(app["deployment"])
    STATE.clear()
    return "started over"


def run_action(payload: dict) -> str:
    """Scale or restart a tutorial app, or start over, for the page's buttons."""
    if payload.get("action") == "start-over":
        return start_over()

    apps = {app["name"]: app for app in TUTORIAL_CONFIG.get("apps", [])}
    app = apps.get(payload.get("app"))
    if not app:
        raise ValueError("unknown app")
    deployment = app["deployment"]

    if payload.get("action") == "scale":
        replicas = payload.get("replicas")
        if type(replicas) is not int or not 0 <= replicas <= MAX_REPLICAS:
            raise ValueError(f"replicas must be 0 to {MAX_REPLICAS}")
        patch_deployment(
            deployment, "/scale", {"spec": {"replicas": replicas}}, "application/merge-patch+json"
        )
        return f"scaled {deployment} to {replicas}"

    if payload.get("action") == "restart":
        restart_deployment(deployment)
        return f"restarted {deployment}"

    raise ValueError("unknown action")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        # Every app reports every few seconds; access logs would drown the rest.
        pass

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, payload) -> None:
        self._send(status, json.dumps(payload).encode("utf-8"), "application/json")

    def _read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_REQUEST_BYTES:
            raise ValueError("missing or oversized body")
        return json.loads(self.rfile.read(length))


class PageHandler(Handler):
    """The page, its status and its buttons."""

    def _signed_in(self) -> bool:
        """Whether the request carries the page's username and password, when it has one."""
        if not BASIC_AUTH:
            return True
        scheme, _, encoded = (self.headers.get("Authorization") or "").partition(" ")
        if scheme.lower() != "basic":
            return False
        try:
            given = base64.b64decode(encoded.strip(), validate=True)
        except (binascii.Error, ValueError):
            return False
        return hmac.compare_digest(given, BASIC_AUTH_CREDENTIALS)

    def _ask_to_sign_in(self) -> None:
        body = b"sign in needed\n"
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="Hush tutorial", charset="UTF-8"')
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path in ("/status", "/", "/index.html") and not self._signed_in():
            self._ask_to_sign_in()
            return
        if self.path == "/status":
            snapshot = STATE.snapshot()
            if PRESENCE:
                ids = self._page_ids()
                if ids:
                    PRESENCE_STATE.check_in(*ids)
                snapshot["others"] = PRESENCE_STATE.others(ids[0] if ids else None)
            self._send_json(200, snapshot)
        elif self.path == "/healthz":
            self._send(200, b"ok", "text/plain")
        elif self.path in ("/", "/index.html"):
            with open(os.path.join(STATIC_DIR, "index.html"), "rb") as page:
                self._send(200, page.read(), "text/html; charset=utf-8")
        else:
            self._send(404, b"not found", "text/plain")

    def _from_page(self) -> bool:
        """Whether a request could only have come from the page itself.

        Other sites the browser visits can post to localhost too. They cannot
        send a JSON body without the browser first asking permission (a CORS
        preflight), which this server never grants; the Host check stops a
        site that rebinds its own name to 127.0.0.1.
        """
        host = (self.headers.get("Host") or "").strip().lower()
        # Without its port: after the "]" of an IPv6 address, or else after the first ":".
        host = host[: host.find("]") + 1] if host.startswith("[") else host.partition(":")[0]
        content_type = (self.headers.get("Content-Type") or "").split(";")[0].strip()
        return host in LOCAL_HOSTS + EXTRA_HOSTS and content_type == "application/json"

    def _page_ids(self):
        """The browser and the page (tab) in it that sent a request, if it says."""
        browser = self.headers.get("X-Tutorial-Browser") or ""
        page = self.headers.get("X-Tutorial-Page") or ""
        if browser and page and len(browser) <= MAX_ID_LENGTH and len(page) <= MAX_ID_LENGTH:
            return browser, page
        return None

    def _refuse_unless_from_page(self) -> bool:
        if self._from_page():
            return False
        where = "its usual address" if EXTRA_HOSTS else "localhost"
        self._send_json(403, {"error": f"open the page through {where} to use its buttons"})
        return True

    def _presence(self) -> None:
        """The page says the reader did something on it, or that it's closing."""
        # The body says nothing more; read, so that it isn't left on the connection.
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self._send_json(400, {"error": "bad Content-Length"})
            return
        self.rfile.read(max(0, min(length, MAX_REQUEST_BYTES)))
        if self._refuse_unless_from_page():
            return
        ids = self._page_ids()
        if PRESENCE and ids:
            if self.path == "/active":
                PRESENCE_STATE.check_in(*ids, acted=True)
            else:
                PRESENCE_STATE.gone(*ids)
        self._send_json(200, {"enabled": PRESENCE})

    def _action(self) -> None:
        if self._refuse_unless_from_page():
            return
        try:
            done = run_action(self._read_json())
        except (ValueError, AttributeError) as exc:
            self._send_json(400, {"error": str(exc)})
            return
        except urllib.error.HTTPError as exc:
            reason = "not deployed" if exc.code == 404 else f"Kubernetes API answered {exc.code}"
            self._send_json(502, {"error": reason})
            return
        except (OSError, KeyError) as exc:
            logging.warning("Action failed: %s", exc)
            self._send_json(502, {"error": "Kubernetes API unreachable"})
            return
        logging.info("Action: %s", done)
        self._send_json(200, {"ok": True})

    def do_POST(self):
        if self.path not in ("/action", "/active", "/gone"):
            self._send(404, b"not found", "text/plain")
            return
        if not self._signed_in():
            self._ask_to_sign_in()
            return
        if self.path == "/action":
            self._action()
        else:
            self._presence()


class ReportHandler(Handler):
    """The apps' reports, from inside the cluster."""

    def do_GET(self):
        if self.path == "/healthz":
            self._send(200, b"ok", "text/plain")
        else:
            self._send(404, b"not found", "text/plain")

    def do_POST(self):
        try:
            payload = self._read_json()
            if self.path == "/report":
                STATE.report(payload)
            elif self.path == "/goodbye":
                STATE.goodbye(payload.get("pod"))
            else:
                self._send(404, b"not found", "text/plain")
                return
        except (ValueError, AttributeError) as exc:
            self._send_json(400, {"error": str(exc)})
            return

        self._send_json(200, {"ok": True})


def main() -> None:
    # As PID 1 the process ignores SIGTERM unless it installs a handler.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    # A Secret with an empty key would otherwise leave the page open, or locked to everyone.
    if BASIC_AUTH and not (os.getenv("BASIC_AUTH_USERNAME") and os.getenv("BASIC_AUTH_PASSWORD")):
        logging.error("BASIC_AUTH_USERNAME and BASIC_AUTH_PASSWORD must both be set and non-empty")
        sys.exit(1)

    reports = ThreadingHTTPServer(("", REPORT_PORT), ReportHandler)
    threading.Thread(target=reports.serve_forever, daemon=True).start()
    page = ThreadingHTTPServer(("", LISTEN_PORT), PageHandler)
    logging.info("Dashboard listening on port %s, reports on port %s", LISTEN_PORT, REPORT_PORT)
    page.serve_forever()


if __name__ == "__main__":
    main()
