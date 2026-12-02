import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


PORT = int(os.environ.get("PORT", "10000"))

GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")
GITHUB_REPOSITORY = os.environ.get("GITHUB_REPOSITORY", "")
GITHUB_REF = os.environ.get("GITHUB_REF", "main")
GITHUB_WORKFLOW = os.environ.get(
    "GITHUB_WORKFLOW",
    "collect.yml",
)

# Static SiteのURLを設定する。
# 例: https://example.onrender.com
ALLOWED_ORIGIN = os.environ.get("ALLOWED_ORIGIN", "").rstrip("/")

COOLDOWN_SECONDS = 300

trigger_lock = threading.Lock()
last_trigger_time = 0.0


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format_string, *args):
        print(
            f"{self.address_string()} - {format_string % args}",
            flush=True,
        )

    def origin_allowed(self):
        origin = self.headers.get("Origin")

        if not origin:
            return False

        return bool(ALLOWED_ORIGIN) and origin == ALLOWED_ORIGIN

    def send_json(self, status, payload):
        body = json.dumps(
            payload,
            ensure_ascii=False,
        ).encode("utf-8")

        self.send_response(status)
        self.send_header(
            "Content-Type",
            "application/json; charset=utf-8",
        )
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Vary", "Origin")

        if self.origin_allowed():
            self.send_header(
                "Access-Control-Allow-Origin",
                ALLOWED_ORIGIN,
            )
            self.send_header(
                "Access-Control-Allow-Methods",
                "GET, POST, OPTIONS",
            )
            self.send_header(
                "Access-Control-Allow-Headers",
                "Content-Type",
            )

        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        path = urllib.parse.urlparse(self.path).path

        if path != "/trigger":
            self.send_json(404, {"error": "Not found"})
            return

        if not self.origin_allowed():
            self.send_json(403, {"error": "Origin not allowed"})
            return

        self.send_response(204)
        self.send_header(
            "Access-Control-Allow-Origin",
            ALLOWED_ORIGIN,
        )
        self.send_header(
            "Access-Control-Allow-Methods",
            "POST, OPTIONS",
        )
        self.send_header(
            "Access-Control-Allow-Headers",
            "Content-Type",
        )
        self.send_header("Vary", "Origin")
        self.end_headers()

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path

        if path in ("/", "/health"):
            self.send_json(
                200,
                {
                    "service": "Render Monitor relay",
                    "status": "ok",
                    "trigger": "POST /trigger",
                },
            )
            return

        self.send_json(404, {"error": "Not found"})

    def do_POST(self):
        global last_trigger_time

        path = urllib.parse.urlparse(self.path).path

        if path != "/trigger":
            self.send_json(404, {"error": "Not found"})
            return

        if not self.origin_allowed():
            self.send_json(403, {"error": "Origin not allowed"})
            return

        if not GITHUB_TOKEN or not GITHUB_REPOSITORY:
            self.send_json(
                500,
                {"error": "Relay environment is not configured"},
            )
            return

        repository_parts = GITHUB_REPOSITORY.split("/")

        if len(repository_parts) != 2 or not all(repository_parts):
            self.send_json(
                500,
                {"error": "GITHUB_REPOSITORY must be owner/repository"},
            )
            return

        owner = urllib.parse.quote(repository_parts[0], safe="")
        repo = urllib.parse.quote(repository_parts[1], safe="")
        workflow = urllib.parse.quote(GITHUB_WORKFLOW, safe="")

        url = (
            f"https://api.github.com/repos/{owner}/{repo}"
            f"/actions/workflows/{workflow}/dispatches"
        )

        payload = json.dumps({
            "ref": GITHUB_REF,
        }).encode("utf-8")

        request = urllib.request.Request(
            url,
            data=payload,
            method="POST",
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {GITHUB_TOKEN}",
                "Content-Type": "application/json",
                "User-Agent": "Render-Monitor-Relay",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )

        # 同時に複数の依頼が来ても連続実行しない。
        with trigger_lock:
            now = time.monotonic()
            remaining = COOLDOWN_SECONDS - (now - last_trigger_time)

            if last_trigger_time and remaining > 0:
                self.send_json(
                    429,
                    {
                        "error": "Recently triggered",
                        "retry_after_seconds": int(remaining) + 1,
                    },
                )
                return

            try:
                with urllib.request.urlopen(
                    request,
                    timeout=30,
                ) as response:
                    github_status = response.status

                last_trigger_time = time.monotonic()

            except urllib.error.HTTPError as error:
                github_status = error.code
                error.close()

                self.send_json(
                    502,
                    {
                        "error": "GitHub workflow dispatch failed",
                        "github_status": github_status,
                    },
                )
                return

            except (urllib.error.URLError, TimeoutError):
                self.send_json(
                    502,
                    {"error": "Could not connect to GitHub"},
                )
                return

        self.send_json(
            200,
            {
                "status": "triggered",
                "github_status": github_status,
            },
        )


if __name__ == "__main__":
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)

    print(
        f"Render Monitor relay listening on port {PORT}",
        flush=True,
    )

    server.serve_forever()
