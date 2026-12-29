"""Start the local Zavod HTTP server and event-driven scheduler."""
import argparse
from contextlib import ExitStack
import fcntl
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import signal
import sys
import threading
from time import monotonic
from types import MappingProxyType

from .protocol import DRAFT_FIELDS, Invalid
from .runner import Runner
from .service import Service, ShuttingDown
from .store import DraftConflict, Store, draft_text_guard
from .workspace import Workspace

DEFAULT_STATE = Path.home() / ".local" / "state" / "zavod"
JS_MAX_SAFE_INTEGER = 2**53 - 1

# Serve the client that matches this API until the process actually restarts.
ASSETS = MappingProxyType({
    route: ((Path(__file__).with_name("web") / filename).read_bytes(), mime)
    for route, filename, mime in (
        ("/", "index.html", "text/html"),
        ("/app.js", "app.js", "text/javascript"),
        ("/highlight.min.js", "highlight.min.js", "text/javascript"),
        ("/app.css", "app.css", "text/css"),
        ("/mark.svg", "mark.svg", "image/svg+xml"),
        ("/fonts/barlow-condensed-800.woff2", "fonts/barlow-condensed-800.woff2", "font/woff2"),
    )
})


def token_at(path):
    if not path.exists():
        with open(path, "x", opener=private_open) as file:
            file.write(secrets.token_urlsafe(32) + "\n")
    token = path.read_text().strip()
    if not token or not token.isascii():
        raise Invalid("The token file must contain an ASCII bearer token")
    return token


def private_open(path, flags):
    return os.open(path, flags, 0o600)


def encode_draft_priority(fields):
    # JSON numbers outside JavaScript's safe range can alias a different CLI priority.
    if "priority" in fields and abs(fields["priority"]) > JS_MAX_SAFE_INTEGER:
        return {**fields, "priority": str(fields["priority"])}
    return fields


def draft_guards(fields):
    # Separate edits (or a helper) can accumulate more text than one request can carry.
    # Even JSON-escaped, the remaining short originals fit in the extra MiB.
    return {key: draft_text_guard(fields[key]) for key, kind in DRAFT_FIELDS.items()
            if kind == "string" and isinstance(fields.get(key), str) and len(fields[key]) > 16 * 1024}


def decode_draft_priority(fields):
    if not isinstance(fields, dict):
        return
    priority = fields.get("priority")
    if isinstance(priority, str) and re.fullmatch(r"-?[0-9]{1,19}", priority):
        fields["priority"] = int(priority)  # draft_values checks the signed 64-bit range.
    elif type(priority) is int and abs(priority) > JS_MAX_SAFE_INTEGER:
        # A tab opened before a server upgrade may already have rounded the original.
        raise Invalid("Cannot verify this priority. Reload the page and reopen the draft.")


class ApiServer(ThreadingHTTPServer):
    daemon_threads = False

    def __init__(self, address, service, token):
        self.service = service
        self.token = token
        self.restart_lock = threading.Lock()
        self.restart_requested = False
        super().__init__(address, Handler)


class Handler(BaseHTTPRequestHandler):
    timeout = 15
    command_started = None

    def send_response(self, code, message=None):
        if getattr(self, "path", "").startswith("/api/"):
            # Include rejected requests, but never mix long polls into command latency.
            duration = None
            if self.command_started is not None and self.path != "/api/view":
                duration = monotonic() - self.command_started
            self.server.service.api_activity.record(code, duration)
        super().send_response(code, message)

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; "
                         "object-src 'none'; base-uri 'none'; form-action 'self'")
        super().end_headers()

    def do_GET(self):
        asset = ASSETS.get(self.path.partition("?")[0])
        if not asset:
            self.respond(404, {"error": "Unknown endpoint"})
            return
        content, mime = asset
        self.send_response(200)
        self.send_header("Content-Type", f"{mime}; charset=utf-8" if mime.startswith("text/") else mime)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def respond(self, code, payload):
        encoded = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        try:
            self.wfile.write(encoded)
        except (BrokenPipeError, ConnectionResetError):
            pass  # The browser can leave an outstanding long poll during navigation.

    def do_POST(self):
        self.command_started = monotonic()
        auth = self.headers.get("Authorization", "").encode()
        if not hmac.compare_digest(auth, f"Bearer {self.server.token}".encode()):
            self.respond(401, {"error": "Valid bearer token required"})
            return
        if not self.path.startswith("/api/"):
            self.respond(404, {"error": "Unknown endpoint"})
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            # A guarded save carries the replacements and bounded comparison values.
            limit_mib = 2 if self.path == "/api/edit-draft" else 1
            if not 0 < size <= limit_mib * 1024 * 1024:
                raise Invalid(f"Request must be between 1 byte and {limit_mib} MiB")
            data = json.loads(self.rfile.read(size))
            if not isinstance(data, dict):
                raise Invalid("Request must be a JSON object")
            # Old tabs reconnect after a restart. CLI requests to the same routes
            # lack the browser-supplied fetch headers.
            browser = any(name in self.headers for name in ("Origin", "Sec-Fetch-Site", "Sec-Fetch-Mode"))
            if self.path == "/api/view":
                result = self.server.service.view(data)
                if result.get("detail") and result["detail"]["state"] == "draft":
                    detail = encode_draft_priority(result["detail"])
                    result["detail"] = {**detail, "draft_guards": draft_guards(detail)}
            elif self.path == "/api/edit-draft":
                decode_draft_priority(data)
                decode_draft_priority(data.get("expected"))
                result = encode_draft_priority(self.server.service.command("edit-draft", data))
            elif self.path == "/api/edit" and browser:
                raise Invalid("This editor is out of date. Copy your unsaved changes, reload the page, "
                              "then reopen the draft and compare before saving.")
            elif (self.path == "/api/delete" and browser
                  and "expected_draft_version" not in data and "expected_submitted" not in data):
                # The task may have been submitted since the old tab opened its dialog.
                raise Invalid("This confirmation is out of date. Close the dialog, reload the page, "
                              "and review the current task before choosing Delete task again.")
            elif self.path in ("/api/restart", "/api/update-server"):
                if not self.server.restart_lock.acquire(blocking=False):
                    raise Invalid("A server update or restart is already in progress.")
                try:
                    if self.server.restart_requested:
                        raise ShuttingDown("Server is restarting")
                    result = {"restarting": True}
                    if self.path == "/api/update-server":
                        result["revision"] = self.server.service.update_server(data)
                    self.server.restart_requested = True
                    self.server.shutdown()
                    self.respond(202, result)
                finally:
                    self.server.restart_lock.release()
                return
            else:
                result = self.server.service.command(self.path[5:], data)
        except ShuttingDown as error:
            self.respond(503, {"error": str(error)})
        except DraftConflict as error:
            self.respond(409, {"error": str(error), "conflicts": encode_draft_priority(error.conflicts),
                               "draft_guards": draft_guards(error.conflicts)})
        except (ValueError, UnicodeError) as error:
            self.respond(400, {"error": str(error)})
        except Exception:
            self.log_error("Internal error serving %s", self.path)
            self.respond(500, {"error": "Internal server error"})
            raise
        else:
            self.respond(200, result)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", default=DEFAULT_STATE, type=Path)
    parser.add_argument("--host", default="127.0.0.1", help="IPv4 address to listen on")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--codex", default="codex", help="Codex CLI executable")
    parser.add_argument("--build-slots", type=int, default=0,
                        help="Allow this many concurrent experimenters on this host")
    args = parser.parse_args(argv)
    if args.build_slots < 0:
        parser.error("--build-slots must be nonnegative")
    try:
        workspace = Workspace(args.state)
        workspace.state.mkdir(mode=0o700, parents=True, exist_ok=True)
        with ExitStack() as stack:
            lock = stack.enter_context((workspace.state / "server.lock").open("a"))
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Invalid("A server already owns this state directory") from None
            store = Store(workspace.state / "state.db")
            stack.callback(store.db.close)
            service = Service(store, Runner(workspace, args.codex), workspace, args.build_slots)
            token_file = workspace.state / "token"
            http = stack.enter_context(ApiServer((args.host, args.port), service, token_at(token_file)))
            service.start()
            stack.callback(service.close)
            print(f"Serving http://{http.server_address[0]}:{http.server_port} (token file {token_file})", flush=True)
            signal.signal(signal.SIGTERM, terminate)
            try:
                http.serve_forever()
            except KeyboardInterrupt:
                return 0
        if http.restart_requested:
            arguments = sys.orig_argv[1:] if argv is None else ["-m", "zavod.server", *argv]
            if args.port == 0:
                # Clients must reconnect to the port assigned at the first launch.
                arguments = [*arguments, "--port", str(http.server_port)]
            os.execv(sys.executable, [sys.executable, *arguments])
    except (OSError, Invalid) as error:
        print(f"zavod: {error}", file=sys.stderr)
        return 1
    return 0


def terminate(signum, frame):
    raise KeyboardInterrupt


if __name__ == "__main__":
    sys.exit(main())
