import os
from pathlib import Path
import unittest
from unittest.mock import patch

from zavod.quotas import ProviderQuotas, quota_buckets, read_codex_limits


FAKE = str(Path(__file__).with_name("fake_codex.py").resolve())


class ProviderQuotasTest(unittest.TestCase):
    def test_reads_and_caches_all_reported_windows(self):
        quotas = ProviderQuotas(FAKE)
        with patch("zavod.quotas.read_codex_limits", wraps=read_codex_limits) as query:
            provider, = quotas.read()["providers"]
            self.assertEqual(quotas.read()["providers"], [provider])
            query.assert_called_once_with(FAKE)
        self.assertEqual(provider, {"name": "Codex", "buckets": [
            {"name": "", "windows": [
                {"kind": "primary", "used_percent": 24, "minutes": 300, "resets_at": 1893463200},
                {"kind": "secondary", "used_percent": 68, "minutes": 10080, "resets_at": 1893808800},
            ]},
            {"name": "Extra model", "windows": [
                {"kind": "primary", "used_percent": 0, "minutes": 300, "resets_at": None},
            ]},
        ]})

    def test_falls_back_to_single_bucket_and_preserves_missing_reset(self):
        buckets = quota_buckets({"rateLimitsByLimitId": None, "rateLimits": {
            "primary": {"usedPercent": 100, "windowDurationMins": None},
            "secondary": None,
        }})
        self.assertEqual(buckets, [{"name": "", "windows": [
            {"kind": "primary", "used_percent": 100, "minutes": None, "resets_at": None},
        ]}])

    def test_incomplete_response_times_out_and_next_refresh_recovers(self):
        quotas = ProviderQuotas(FAKE)
        with patch.dict(os.environ, {"ZAVOD_TEST_QUOTA": "timeout"}), \
             patch("zavod.codex_rpc.QUERY_TIMEOUT", 0.25), patch("zavod.codex_rpc.CACHE_SECONDS", 0):
            self.assertEqual(quotas.read(), {"providers": [{"name": "Codex", "buckets": []}]})
        self.assertTrue(quotas.read()["providers"][0]["buckets"])
