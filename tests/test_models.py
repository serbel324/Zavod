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

    def test_older_catalog_without_config_and_repeated_cursor(self):
        calls = []

        def request(method, params):
            calls.append(method)
            if method == "config/read":
                return None
            return {"data": [None, {"model": "hidden", "hidden": True},
                             {"model": "visible", "isDefault": True, "additionalSpeedTiers": ["fast"],
                              "supportedReasoningEfforts": [{"reasoningEffort": 'Custom "Deep"'}]}],
                    "nextCursor": "repeated"}

        catalog = read_catalog(request)
        self.assertEqual(calls, ["config/read", "model/list", "model/list"])
        self.assertEqual(catalog["defaults"], {"model": "visible", "reasoning_effort": None, "service_tier": None})
        model, = catalog["models"]
        self.assertTrue(model["supports_fast_mode"])
        self.assertEqual(model["name"], "visible")
        self.assertEqual(model["reasoning_efforts"], ['Custom "Deep"'])

    def test_model_capabilities_and_atomic_partial_updates(self):
        store = Store(":memory:")
        self.addCleanup(store.db.close)
        service = Service(store, SimpleNamespace(codex=FAKE), None, 0)
        catalog = service.command("model-catalog", {})
        self.assertTrue(catalog["models"])
        configured = service.command("config", {"reasoning_efforts": {"author": "high"}, "fast_modes": {"author": True}})
        self.assertIsNone(configured["models"]["author"])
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
                configured = service.command("config", {"reasoning_efforts": {"author": 'Custom "Deep"'},
                                                        "fast_modes": {"author": True}})
                self.assertEqual(configured["reasoning_efforts"]["author"], 'Custom "Deep"')
            finally:
                store.db.close()
            reopened = Store(path)
            try:
                self.assertEqual(reopened.config(), configured)
            finally:
                reopened.db.close()
