"""Start the local Zavod HTTP server and event-driven scheduler."""
import argparse
from contextlib import ExitStack
import fcntl
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import signal
import sys

from .protocol import Invalid
from .runner import Runner
from .service import Service, ShuttingDown
from .store import Store
from .workspace import Workspace

DEFAULT_STATE = Path.home() / ".local" / "state" / "zavod"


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


class ApiServer(ThreadingHTTPServer):
    daemon_threads = False

    def __init__(self, address, service, token):
        self.service = service
        self.token = token
        self.restart_requested = False
        super().__init__(address, Handler)


class Handler(BaseHTTPRequestHandler):
    timeout = 15

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; "
                         "object-src 'none'; base-uri 'none'; form-action 'self'")
        super().end_headers()

    def do_GET(self):
        assets = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
                  "/app.css": ("app.css", "text/css"), "/mark.svg": ("mark.svg", "image/svg+xml"),
                  "/fonts/barlow-condensed-800.woff2": ("fonts/barlow-condensed-800.woff2", "font/woff2")}
        asset = assets.get(self.path.partition("?")[0])
        if not asset:
            self.respond(404, {"error": "Unknown endpoint"})
            return
        filename, mime = asset
        content = (Path(__file__).with_name("web") / filename).read_bytes()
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
        auth = self.headers.get("Authorization", "").encode()
        if not hmac.compare_digest(auth, f"Bearer {self.server.token}".encode()):
            self.respond(401, {"error": "Valid bearer token required"})
            return
        if not self.path.startswith("/api/"):
            self.respond(404, {"error": "Unknown endpoint"})
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 1024 * 1024:
                raise Invalid("Request must be between 1 byte and 1 MiB")
            data = json.loads(self.rfile.read(size))
            if not isinstance(data, dict):
                raise Invalid("Request must be a JSON object")
            if self.path == "/api/view":
                result = self.server.service.view(data)
            elif self.path == "/api/restart":
                self.server.restart_requested = True
                self.server.shutdown()
                self.respond(202, {"restarting": True})
                return
            else:
                result = self.server.service.command(self.path[5:], data)
        except ShuttingDown as error:
            self.respond(503, {"error": str(error)})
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
