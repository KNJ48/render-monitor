import json
import os
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

PORT = int(os.environ.get("PORT", "10000"))

GITHUB_TOKEN = os.environ["GITHUB_TOKEN"]
GITHUB_REPOSITORY = os.environ["GITHUB_REPOSITORY"]
GITHUB_BRANCH = os.environ.get("GITHUB_BRANCH", "main")
WORKFLOW_FILE = os.environ.get("WORKFLOW_FILE", "collect.yml")

# ブラウザからのアクセスを許可する監視サイトのURL
# 例: https://render-monitor.onrender.com
ALLOWED_ORIGIN = os.environ["ALLOWED_ORIGIN"].rstrip("/")

# このプロセス内での起動間隔
COOLDOWN_SECONDS = 300

last_triggered = 0.0
lock = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    def send_json(self, status, data):
        body = json.dumps(data).encode("utf-8")

        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")

        if self.headers.get("Origin") == ALLOWED_ORIGIN:
            self.send_header("Access-Control-Allow-Origin", ALLOWED_ORIGIN)
            self.send_header("Vary", "Origin")

        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        if self.headers.get("Origin") != ALLOWED_ORIGIN:
            self.send_json(403, {"error": "Origin not allowed"})
            return

        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", ALLOWED_ORIGIN)
        self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Vary", "Origin")
        self.end_headers()

    def do_GET(self):
        if self.path == "/health":
            self.send_json(200, {"status": "ok"})
        else:
            self.send_json(404, {"error": "Not found"})

    def do_POST(self):
        global last_triggered

        if self.path != "/trigger":
            self.send_json(404, {"error": "Not found"})
            return

        if self.headers.get("Origin") != ALLOWED_ORIGIN:
            self.send_json(403, {"error": "Origin not allowed"})
            return

        with lock:
            now = time.monotonic()
            remaining = COOLDOWN_SECONDS - (now - last_triggered)

            if last_triggered and remaining > 0:
                self.send_json(429, {
                    "status": "cooldown",
                    "retry_after_seconds": int(remaining) + 1,
                })
                return

            url = (
                f"https://api.github.com/repos/{GITHUB_REPOSITORY}"
                f"/actions/workflows/{WORKFLOW_FILE}/dispatches"
            )

            body = json.dumps({"ref": GITHUB_BRANCH}).encode("utf-8")

            request = urllib.request.Request(
                url,
                data=body,
                method="POST",
                headers={
                    "Accept": "application/vnd.github+json",
                    "Authorization": f"Bearer {GITHUB_TOKEN}",
                    "Content-Type": "application/json",
                    "X-GitHub-Api-Version": "2022-11-28",
                    "User-Agent": "render-monitor-relay",
                },
            )

            try:
                with urllib.request.urlopen(request, timeout=30) as response:
                    status = response.status

                if status not in (200, 201, 204):
                    self.send_json(502, {
                        "error": "GitHub did not accept the request"
                    })
                    return

                last_triggered = time.monotonic()
                self.send_json(202, {"status": "triggered"})

            except urllib.error.HTTPError as error:
                print(f"GitHub API error: HTTP {error.code}", flush=True)
                self.send_json(502, {
                    "error": "GitHub API request failed",
                    "github_status": error.code,
                })

            except Exception as error:
                print(
                    f"Trigger failed: {type(error).__name__}",
                    flush=True,
                )
                self.send_json(502, {"error": "Trigger failed"})


if __name__ == "__main__":
    print(f"Relay listening on port {PORT}", flush=True)
    HTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
