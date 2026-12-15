import os
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from zavod.models import ModelCatalog, read_catalog
from zavod.protocol import Invalid
from zavod.service import Service
from zavod.store import Store


FAKE = str(Path(__file__).with_name("fake_codex.py").resolve())


class ModelSettingsTest(unittest.TestCase):
    def test_reads_all_model_pages_and_only_exposes_model_defaults(self):
        catalog = ModelCatalog(FAKE)
        with patch.object(catalog, "query", wraps=catalog.query) as query:
            result = catalog.read()
            self.assertEqual(catalog.read(), result)
            query.assert_called_once_with()
        self.assertEqual(result["defaults"], {"model": "listed-fast", "reasoning_effort": "high",
                                              "service_tier": "priority"})
        first, second = result["models"]
        self.assertEqual(first, {"id": "listed-fast", "name": "Listed Fast", "description": "First listed model",
                                 "reasoning_efforts": ["low", "high"], "default_reasoning_effort": "low",
                                 "default_service_tier": None, "supports_fast_mode": True})
        self.assertEqual(second["id"], "listed-standard")
        self.assertIs(second["supports_fast_mode"], False)

    def test_catalog_hints_follow_the_selected_legacy_profile(self):
        config = {"model": "root-model", "profile": "local", "service_tier": "fast",
                  "model_reasoning_effort": "low", "features": {"fast_mode": True},
                  "profiles": {"local": {"model": "checkout-model", "model_reasoning_effort": "high",
                                         "features": {"fast_mode": False}}}}
        replies = iter([{"config": config}, {"data": [{"model": "catalog-default", "isDefault": True}]}])
        catalog = read_catalog(lambda method, params: next(replies))
        self.assertEqual(catalog["defaults"], {"model": "checkout-model", "reasoning_effort": "high",
                                              "service_tier": "default"})

    def test_failed_continuation_preserves_last_complete_catalog(self):
        catalog = ModelCatalog(FAKE)
        with patch("zavod.codex_rpc.CACHE_SECONDS", 0):
            with patch.dict(os.environ, {"ZAVOD_TEST_MODEL_LIST": "error"}):
                self.assertEqual(catalog.read()["models"], [])
            complete = catalog.read()
            self.assertEqual([model["id"] for model in complete["models"]], ["listed-fast", "listed-standard"])
            for failure in ("error", "timeout"):
                with self.subTest(failure=failure), patch.dict(os.environ, {"ZAVOD_TEST_MODEL_LIST": failure}), \
                     patch("zavod.codex_rpc.QUERY_TIMEOUT", 0.25):
                    self.assertEqual(catalog.read(), complete)

    def test_older_catalog_without_config(self):
        calls = []

        def request(method, params):
            calls.append(method)
            if method == "config/read":
                return None
            return {"data": [None, {"model": "hidden", "hidden": True},
                             {"model": "visible", "isDefault": True, "additionalSpeedTiers": ["fast"],
                              "supportedReasoningEfforts": [{"reasoningEffort": 'Custom "Deep"'}]}],
                    "nextCursor": None}

        catalog = read_catalog(request)
        self.assertEqual(calls, ["config/read", "model/list"])
        self.assertEqual(catalog["defaults"], {"model": "visible", "reasoning_effort": None, "service_tier": None})
        model, = catalog["models"]
        self.assertTrue(model["supports_fast_mode"])
        self.assertEqual(model["name"], "visible")
        self.assertEqual(model["reasoning_efforts"], ['Custom "Deep"'])

    def test_repeated_continuation_does_not_publish_partial_models(self):
        pages = iter([None, {"data": [{"model": "visible"}], "nextCursor": "repeated"},
                      {"data": [], "nextCursor": "repeated"}])
        self.assertIsNone(read_catalog(lambda method, params: next(pages)))

    def test_model_capabilities_and_atomic_partial_updates(self):
        store = Store(":memory:")
        self.addCleanup(store.db.close)
        service = Service(store, SimpleNamespace(codex=FAKE), None, 0)
        catalog = service.command("model-catalog", {})
        self.assertTrue(catalog["models"])
        configured = service.command("config", {"models": {"author": "listed-fast"},
                                                "reasoning_efforts": {"author": "high"}, "fast_modes": {"author": True}})
        for update in ({"models": {"author": "listed-standard"}}, {"reasoning_efforts": {"author": "medium"}},
                       {"reasoning_efforts": {"author": "two\nlevels"}}, {"fast_modes": {"author": 1}},
                       {"fast_modes": {"implement": False}}, {"reasoning_efforts": []}):
            with self.subTest(update=update), self.assertRaises(Invalid):
                service.command("config", {"limit": 2, **update})
            self.assertEqual(service.command("config", {}), configured)
        standard = service.command("config", {"models": {"author": "listed-standard"},
                                              "reasoning_efforts": {"author": "low"}, "fast_modes": {"author": False}})
        self.assertIs(standard["fast_modes"]["author"], False)
        with self.assertRaises(Invalid):
            service.command("config", {"fast_modes": {"author": True}})
        # A saved effort can disappear from the catalog between settings edits.
        with patch.object(service.model_catalog, "read", return_value={"models": [
                {**catalog["models"][1], "reasoning_efforts": []}], "defaults": catalog["defaults"]}):
            service.command("config", {"fast_modes": {"author": None}})
        config = service.command("config", {"reasoning_efforts": {"author": None}})
        self.assertIsNone(config["reasoning_efforts"]["author"])
        self.assertIsNone(config["fast_modes"]["author"])
        self.assertEqual(config["models"]["author"], "listed-standard")

    def test_inherited_model_allows_overrides_unsupported_by_the_server_default(self):
        store = Store(":memory:")
        self.addCleanup(store.db.close)
        service = Service(store, SimpleNamespace(codex=FAKE), None, 0)
        catalog = service.command("model-catalog", {})
        catalog = {**catalog, "defaults": {**catalog["defaults"], "model": "listed-standard"}}
        with patch.object(service.model_catalog, "read", return_value=catalog):
            service.command("config", {"reasoning_efforts": {"author": "high"}})
            settings = service.command("config", {"fast_modes": {"author": True}})
            self.assertIsNone(settings["models"]["author"])
            self.assertEqual(settings["reasoning_efforts"]["author"], "high")
            self.assertIs(settings["fast_modes"]["author"], True)
            with self.assertRaises(Invalid):
                service.command("config", {"models": {"author": "listed-standard"}})
            self.assertEqual(settings, service.command("config", {}))
            service.command("config", {"models": {"author": "listed-fast"}})
            self.assertEqual(settings, service.command("config", {"models": {"author": None}}))

    def test_legacy_cli_rejects_custom_efforts_before_saving_any_settings(self):
        store = Store(":memory:")
        self.addCleanup(store.db.close)
        service = Service(store, SimpleNamespace(codex=FAKE), None, 0)
        with patch.dict(os.environ, {"ZAVOD_TEST_LEGACY_CODEX": "1"}):
            before = service.command("config", {"reasoning_efforts": {"helper": "xhigh"}})
            for model in (None, "private/model"):
                with self.subTest(model=model), self.assertRaisesRegex(Invalid, "Could not verify reasoning effort"):
                    service.command("config", {"limit": 2, "models": {"helper": model},
                                               "reasoning_efforts": {"helper": "private-level"}})
                self.assertEqual(service.command("config", {}), before)
            self.assertIsNone(before["models"]["helper"])
            self.assertEqual(before["reasoning_efforts"]["helper"], "xhigh")

    def test_cli_can_verify_custom_efforts_even_when_the_model_list_fails(self):
        store = Store(":memory:")
        self.addCleanup(store.db.close)
        service = Service(store, SimpleNamespace(codex=FAKE), None, 0)
        with patch.dict(os.environ, {"ZAVOD_TEST_MODEL_LIST": "error"}):
            effort = 'Custom "Deep"'
            configured = service.command("config", {"reasoning_efforts": {"helper": effort}})
            self.assertEqual(configured["reasoning_efforts"]["helper"], effort)
            self.assertIsNone(configured["models"]["helper"])
            self.assertFalse(service.command("model-catalog", {})["models"])

    def test_legacy_models_migrate_and_custom_choices_survive_without_catalog(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.db"
            db = sqlite3.connect(path)
            db.executescript("""CREATE TABLE agent_models(role TEXT PRIMARY KEY NOT NULL, model TEXT NOT NULL);
                                INSERT INTO agent_models VALUES('author','private/model');""")
            db.close()
            store = Store(path)
            try:
                service = Service(store, SimpleNamespace(codex=str(path.parent / "missing-codex")), None, 0)
                self.assertEqual(service.command("model-catalog", {})["models"], [])
                config = service.command("config", {})
                self.assertEqual(config["models"]["author"], "private/model")
                self.assertIsNone(config["reasoning_efforts"]["author"])
                self.assertIsNone(config["fast_modes"]["author"])
                configured = service.command("config", {"reasoning_efforts": {"author": "high"},
                                                        "fast_modes": {"author": True}})
                self.assertEqual(configured["reasoning_efforts"]["author"], "high")
                settings = store.config()
                self.assertEqual(configured, settings | service.server_info | {
                    "build_slots": 0, "active_experiments": 0, "queued_experiments": 0,
                })
            finally:
                store.db.close()
            reopened = Store(path)
            try:
                self.assertEqual(reopened.config(), settings)
            finally:
                reopened.db.close()
