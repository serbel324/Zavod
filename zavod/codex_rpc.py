"""Short-lived read-only queries against the configured Codex app-server."""
from contextlib import nullcontext
import json
import os
import selectors
import subprocess
import threading
import time


QUERY_TIMEOUT = 8
CACHE_SECONDS = 45


def rpc_messages(selector, stream):
    deadline = time.monotonic() + QUERY_TIMEOUT
    pending = b""
    while (remaining := deadline - time.monotonic()) > 0 and selector.select(remaining):
        chunk = os.read(stream.fileno(), 65536)
        if not chunk:
            return
        lines = (pending + chunk).split(b"\n")
        pending = lines.pop()
        for line in lines:
            message = json.loads(line)
            if isinstance(message, dict):
                yield message


def query_codex(codex, query, *, cwd=None, guard=None, overrides=()):
    env = {key: value for key, value in os.environ.items() if key != "ZAVOD_TOKEN"}
    args = [codex, "app-server", "--listen", "stdio://"]
    for override in overrides:
        args.extend(("-c", override))
    command = guard(args) if guard else nullcontext((args, (), None))
    try:
        with command as (args, pass_fds, cancel), subprocess.Popen(
            args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=env, cwd=cwd, pass_fds=pass_fds, start_new_session=cancel is not None,
        ) as process:
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(process.stdout, selectors.EVENT_READ)
                    messages = rpc_messages(selector, process.stdout)
                    request_id = 0

                    def request(method, params=None):
                        nonlocal request_id
                        request_id += 1
                        body = {"id": request_id, "method": method}
                        if params is not None:
                            body["params"] = params
                        process.stdin.write(json.dumps(body).encode() + b"\n")
                        process.stdin.flush()
                        reply = next((message for message in messages if message.get("id") == request_id), {})
                        result = reply.get("result")
                        return result if isinstance(result, dict) else None

                    if request("initialize", {"clientInfo": {"name": "zavod", "title": "Zavod",
                                                             "version": "0.1.0"}}) is not None:
                        process.stdin.write(b'{"method":"initialized"}\n')
                        return query(request)
            finally:
                if cancel is None:
                    process.kill()
                else:
                    cancel.close()
    except (OSError, ValueError):
        # Older CLIs, unsupported sign-in modes and transient failures can lack provider data.
        pass
    return None


class CachedCodexQuery:
    """Keep the last result when a refresh returns None."""

    def __init__(self, codex, initial_result=None):
        self.codex = codex
        self.lock = threading.Lock()
        self.expires = 0
        self.result = initial_result

    def read(self):
        # Share the refresh across clients without holding the scheduler's lock.
        with self.lock:
            if time.monotonic() >= self.expires:
                result = self.query()
                if result is not None:
                    self.result = result
                self.expires = time.monotonic() + CACHE_SECONDS
            return self.result
