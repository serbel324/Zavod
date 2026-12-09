from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import unittest
from unittest.mock import patch

from zavod.__main__ import main


LEGACY_CONFIG = {"parallelism": 1, "halted": 0}


class CliConfigTest(unittest.TestCase):
    def run_cli(self, *args, responses):
        stdout, stderr = StringIO(), StringIO()
        with (patch.dict("os.environ", {"ZAVOD_TOKEN": "test-token"}),
              patch("zavod.__main__.urllib.request.urlopen",
                    side_effect=[StringIO(json.dumps(result)) for result in responses]) as urlopen,
              redirect_stdout(stdout), redirect_stderr(stderr)):
            code = main(args)
        bodies = [json.loads(call.args[0].data) for call in urlopen.call_args_list]
        return code, stdout.getvalue(), stderr.getvalue(), bodies

    def test_legacy_config_read_and_limit_update(self):
        code, stdout, stderr, bodies = self.run_cli("config", responses=[LEGACY_CONFIG])
        self.assertEqual((code, stderr, bodies), (0, "", [{}]))
        self.assertEqual(stdout, "Parallel agent limit 1, scheduling enabled\n")

        updated = {**LEGACY_CONFIG, "parallelism": 2}
        code, stdout, stderr, bodies = self.run_cli("--json", "config", "--limit", "2", responses=[updated])
        self.assertEqual((code, stderr, bodies), (0, "", [{"limit": 2}]))
        self.assertEqual(json.loads(stdout), updated)

    def test_cli_reports_unsupported_model_writes_in_both_output_modes(self):
        for options, model in (([], "test-model"), (["--json"], "test-model"), (["--json"], "")):
            with self.subTest(options=options, model=model):
                code, stdout, stderr, bodies = self.run_cli(
                    *options, "config", "--author-model", model, responses=[LEGACY_CONFIG])
                self.assertEqual((code, stdout), (1, ""))
                self.assertIn("Restart the Zavod server", stderr)
                self.assertEqual(bodies, [{"models": {"author": model}}])

    def test_legacy_server_keeps_limit_when_combined_model_write_fails(self):
        code, stdout, stderr, bodies = self.run_cli(
            "config", "--limit", "2", "--author-model", "test-model", responses=[LEGACY_CONFIG])
        self.assertEqual((code, stdout, bodies), (1, "", [{}]))
        self.assertIn("Restart the Zavod server", stderr)

    def test_current_server_accepts_combined_update(self):
        before = {**LEGACY_CONFIG, "models": dict.fromkeys(("author", "reviewer", "experimenter", "helper"))}
        models = {**before["models"], "author": "test-model"}
        after = {**before, "parallelism": 2, "models": models}
        code, stdout, stderr, bodies = self.run_cli(
            "--json", "config", "--limit", "2", "--author-model", "test-model", responses=[before, after])
        self.assertEqual((code, stderr, bodies), (0, "", [{}, {"limit": 2, "models": {"author": "test-model"}}]))
        self.assertEqual(json.loads(stdout), after)

    def test_cli_sends_and_displays_automatic_conflict_resolution_setting(self):
        for enabled, flag in ((True, "--auto-resolve-conflicts"), (False, "--no-auto-resolve-conflicts")):
            with self.subTest(enabled=enabled):
                settings = {"auto_resolve_conflicts": enabled}
                code, stdout, stderr, bodies = self.run_cli("config", flag, responses=[{**LEGACY_CONFIG, **settings}])
                self.assertEqual((code, stderr, bodies), (0, "", [settings]))
                self.assertIn(f"Automatic conflict resolution after merges {'enabled' if enabled else 'disabled'}", stdout)
