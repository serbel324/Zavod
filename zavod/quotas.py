"""Read the account quota windows reported by the configured Codex CLI."""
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


def read_codex_limits(codex):
    initialize = {"id": 1, "method": "initialize", "params": {
        "clientInfo": {"name": "zavod", "title": "Zavod", "version": "0.1.0"},
    }}
    env = {key: value for key, value in os.environ.items() if key != "ZAVOD_TOKEN"}
    try:
        with subprocess.Popen([codex, "app-server", "--listen", "stdio://"], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env) as process:
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(process.stdout, selectors.EVENT_READ)
                    messages = rpc_messages(selector, process.stdout)
                    process.stdin.write(json.dumps(initialize).encode() + b"\n")
                    process.stdin.flush()
                    reply = next((message for message in messages if message.get("id") == 1), {})
                    if "result" not in reply:
                        return {}
                    process.stdin.write(b'{"method":"initialized"}\n'
                                        b'{"id":2,"method":"account/rateLimits/read"}\n')
                    process.stdin.flush()
                    reply = next((message for message in messages if message.get("id") == 2), {})
                    result = reply.get("result")
                    return result if isinstance(result, dict) else {}
            finally:
                process.kill()
    except (OSError, ValueError):
        # Older CLIs, unsupported sign-in modes and transient failures can lack quota data.
        return {}


def quota_buckets(limits):
    buckets = limits.get("rateLimitsByLimitId")
    if not isinstance(buckets, dict) or not buckets:
        basic = limits.get("rateLimits")
        if not isinstance(basic, dict):
            return []
        limit_id = basic.get("limitId")
        buckets = {limit_id if isinstance(limit_id, str) else "codex": basic}

    result = []
    for limit_id in sorted(buckets, key=lambda value: (value != "codex", value)):
        bucket = buckets[limit_id]
        if not isinstance(bucket, dict):
            continue
        windows = []
        for field in ("primary", "secondary"):
            window = bucket.get(field)
            if not isinstance(window, dict):
                continue
            used = window.get("usedPercent")
            if type(used) is not int or used < 0:
                continue
            minutes = window.get("windowDurationMins")
            resets_at = window.get("resetsAt")
            windows.append({"used_percent": used,
                            "minutes": minutes if type(minutes) is int and minutes > 0 else None,
                            "resets_at": resets_at if type(resets_at) is int and resets_at > 0 else None,
                            "kind": field})
        if windows:
            name = bucket.get("limitName")
            if not isinstance(name, str) or not name:
                name = "" if limit_id == "codex" else limit_id
            result.append({"name": name, "windows": windows})
    return result


class ProviderQuotas:
    def __init__(self, codex):
        self.codex = codex
        self.lock = threading.Lock()
        self.expires = 0
        self.buckets = []

    def read(self):
        # Share the refresh across browser tabs without holding the scheduler's lock.
        with self.lock:
            if time.monotonic() >= self.expires:
                self.buckets = quota_buckets(read_codex_limits(self.codex))
                self.expires = time.monotonic() + CACHE_SECONDS
            return {"providers": [{"name": "Codex", "buckets": self.buckets}]}
