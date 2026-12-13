"""Read the account quota windows reported by the configured Codex CLI."""
from .codex_rpc import CachedCodexQuery, query_codex


def read_codex_limits(codex):
    return query_codex(codex, lambda request: request("account/rateLimits/read")) or {}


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


class ProviderQuotas(CachedCodexQuery):
    def query(self):
        return {"providers": [{"name": "Codex", "buckets": quota_buckets(read_codex_limits(self.codex))}]}
