#!/usr/bin/env python3
"""Deterministic stand-in for the Codex CLI, exercised in real Git worktrees."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys


LEGACY_EFFORTS = {"none", "minimal", "low", "medium", "high", "xhigh"}
PARSER_REGRESSION = "parse() now raises on empty input, which previously returned an empty list."


def app_server():
    assert sys.argv[2:4] == ["--listen", "stdio://"]
    effort_override = None
    if sys.argv[4:]:
        flag, override = sys.argv[4:]
        assert flag == "-c" and override.startswith("model_reasoning_effort=")
        effort_override = json.loads(override.split("=", 1)[1])
        if os.environ.get("ZAVOD_TEST_LEGACY_CODEX") and effort_override not in LEGACY_EFFORTS:
            return 1
    initialize = json.loads(sys.stdin.readline())
    assert initialize["method"] == "initialize"
    if os.environ.get("ZAVOD_TEST_QUOTA") == "timeout":
        # A readable pipe with an incomplete response must still obey the deadline.
        print('{"id":', end="", flush=True)
        signal.pause()
    print(json.dumps({"id": initialize["id"], "result": {}}), flush=True)
    assert json.loads(sys.stdin.readline()) == {"method": "initialized"}
    request = json.loads(sys.stdin.readline())
    if request["method"] == "config/read":
        config = {"model": "listed-fast", "model_reasoning_effort": "high", "service_tier": "priority",
                  "instructions": "private instructions"}
        legacy = Path(".fake-codex-legacy-profile")
        if legacy.is_file():
            config.update(json.loads(legacy.read_text()))
        if effort_override is not None:
            config["model_reasoning_effort"] = effort_override
        if "cwd" in request["params"]:
            assert Path(request["params"]["cwd"]) == Path.cwd()
            if started := os.environ.get("ZAVOD_TEST_STALLED_CONFIG"):
                Path(started).write_text(str(os.getpid()))
                signal.pause()
        print(json.dumps({"id": request["id"], "result": {"config": config}}), flush=True)
        for cursor, next_cursor, model in (
            (None, "second-page", {"model": "listed-fast", "displayName": "Listed Fast",
                                   "description": "First listed model",
                                   "defaultReasoningEffort": "low", "supportedReasoningEfforts": [
                                       {"reasoningEffort": "low"}, {"reasoningEffort": "high"}],
                                   "serviceTiers": [{"id": "priority"}]}),
            ("second-page", None, {"model": "listed-standard", "displayName": "Listed Standard",
                                  "isDefault": True, "defaultReasoningEffort": "low",
                                  "supportedReasoningEfforts": [{"reasoningEffort": "low"}], "serviceTiers": []}),
        ):
            line = sys.stdin.readline()
            if not line:
                return 0
            request = json.loads(line)
            assert request["method"] == "model/list" and request["params"].get("cursor") == cursor
            assert request["params"]["includeHidden"] is False
            assert set(request["params"]) <= {"includeHidden", "cursor"}
            if cursor:
                failure = os.environ.get("ZAVOD_TEST_MODEL_LIST")
                if failure == "timeout":
                    signal.pause()
                if failure == "error":
                    error = {"code": -32603, "message": "List failed"}
                    print(json.dumps({"id": request["id"], "error": error}), flush=True)
                    return 0
            result = {"data": [model], "nextCursor": next_cursor}
            print(json.dumps({"id": request["id"], "result": result}), flush=True)
        return 0
    assert request["method"] == "account/rateLimits/read"
    limits = {"limitId": "codex", "primary": {"usedPercent": 24, "windowDurationMins": 300, "resetsAt": 1893463200},
              "secondary": {"usedPercent": 68, "windowDurationMins": 10080, "resetsAt": 1893808800}}
    extra = {"limitName": "Extra model", "primary": {"usedPercent": 0, "windowDurationMins": 300}}
    print(json.dumps({"method": "account/rateLimits/updated", "params": {"rateLimits": limits}}), flush=True)
    response = {"rateLimits": limits, "rateLimitsByLimitId": {"extra": extra, "codex": limits}}
    print(json.dumps({"id": request["id"], "result": response}), flush=True)
    return 0


def report_exec_settings(options):
    legacy = Path(".fake-codex-legacy-profile")
    checkout_model = Path(".fake-codex-model")
    if os.environ.get("ZAVOD_TEST_NO_MODEL_REPORT"):
        return
    settings = {}
    if legacy.is_file():
        root = json.loads(legacy.read_text())
        name = root["profile"]
        profile = root["profiles"][name]
        for arg in options:
            if arg.startswith("--model="):
                continue
            key, value = arg.split("=", 1)
            if key == "profiles":
                # The fixture uses simple tokens for the role's override values.
                prefix = "{ " + json.dumps(name) + "={ "
                assert value.startswith(prefix) and value.endswith(" } }")
                for field in value[len(prefix):-4].split(", "):
                    field_name, field_value = field.split("=", 1)
                    profile[field_name] = json.loads(field_value)
            else:
                root[key] = json.loads(value)
        settings = {**root, **profile}
        assert root["service_tier"] in ("fast", "flex")
        assert settings["service_tier"] in ("fast", "flex")
        # A profile-level feature flag takes precedence over the root flag.
        root_features = root.get("features", {})
        profile_features = profile.get("features", {})
        fast_enabled = profile.get("features.fast_mode", profile_features.get(
            "fast_mode", root.get("features.fast_mode", root_features.get("fast_mode", True))))
        tier = settings["service_tier"].capitalize()
        tier = f"Some({tier})" if tier != "Fast" or fast_enabled else "None"
    else:
        # The catalog uses a saved login. Exec can select another default with an API key.
        model = "listed-fast"
        if os.environ.get("CODEX_API_KEY") == "test-key":
            model = "api-default"
        if checkout_model.is_file():
            model = checkout_model.read_text().strip() or "listed-standard"
        settings["model"] = model
        tier = 'Some("priority")' if 'service_tier="fast"' in options else "None"

    model = next((arg.split("=", 1)[1] for arg in options if arg.startswith("--model=")), settings["model"])
    effort = settings.get("model_reasoning_effort")
    if legacy.is_file():
        assert effort is None or effort in LEGACY_EFFORTS
    effort = f"Some({effort.capitalize()})" if effort else "None"
    print("2026-01-01T10:00:00Z INFO codex.exec{}: codex_exec: Codex initialized with event: "
          f"SessionConfiguredEvent {{ thread_name: None, model: {json.dumps(model)}, "
          f'model_provider_id: "fixture", service_tier: {tier}, cwd: "/fixture", '
          f"reasoning_effort: {effort}, rollout_path: None }}",
          file=sys.stderr)


def main():
    if sys.argv[1] == "app-server":
        return app_server()
    prompt = sys.stdin.read()
    context = json.loads(prompt.rsplit("\n", 1)[-1])
    job = context["turn"]
    task = context["task"] or {}
    title = task.get("title", "")
    stage = job["stage"]
    if title == "echoing Codex":
        assert "--json" in sys.argv
        attempt = job["attempts"]
        (Path(os.environ["ZAVOD_TEST_PROMPT_DIR"]) / f"{stage}-{attempt}").write_text(prompt)
        if stage == "implement" and attempt <= 2:
            if attempt == 2:
                print("Error loading config.toml:", file=sys.stderr)
            print(prompt, file=sys.stderr)
            print(json.dumps({"type": "item.completed", "item": {
                "type": "command_execution", "aggregated_output": "private command transcript",
            }}))
            if attempt == 1:
                message = "Model temporarily unavailable\nprivate command transcript"
                print(json.dumps({"type": "turn.failed", "error": {"message": message}}))
                return 23
            return 29
        if stage == "implement" and attempt == 3:
            # The quoted config line is larger than the runner's stderr tail.
            print("Error loading config.toml:",
                  "/test/codex/config.toml:23:7: invalid type: integer, expected a string at " + "parent." * 70 + "model",
                  "   |", "23 | model=123 # private config source " + "x" * 70_000, "   |       ^^^",
                  prompt, sep="\n", file=sys.stderr)
            return 1
        if stage == "implement" and attempt == 4:
            print("Error loading rules:",
                  "failed to read rules file /test/codex/rules/default.rules: Permission denied (os error 13)",
                  "private command transcript", prompt, sep="\n", file=sys.stderr)
            return 1
    model_log = os.environ.get("ZAVOD_TEST_MODEL_LOG")
    options = [arg for arg in sys.argv[2:] if arg.startswith("--model=")]
    options.extend(value for flag, value in zip(sys.argv, sys.argv[1:]) if flag == "-c")
    if model_log:
        with open(model_log, "a") as log:
            print(json.dumps([job["id"], options]), file=log)
    if job["model_info"]["model"] is None or Path(".fake-codex-legacy-profile").is_file():
        report_exec_settings(options)
    schema = json.loads(Path(sys.argv[sys.argv.index("--output-schema") + 1]).read_text())
    fields = schema["properties"]
    result = {key: "" for key in ("pass_condition", "followup_scenario") if key in fields}
    if "cluster" in fields:
        result["cluster"] = None
    if "input_options" in fields:
        result["input_options"] = []
    if stage == "prorab":
        assert sys.argv[sys.argv.index("--sandbox") + 1] == "read-only"
        assert "--ignore-user-config" in sys.argv and "--strict-config" in sys.argv
        assert {"shell_tool", "view_image", "plugins", "multi_agent"}.issubset(sys.argv)
        assert not list(Path.cwd().iterdir())
        assert job["revision"] and not task
        result.update(argument="", memory=None, finding=None)
        policy = context["policy"]
        if context["findings"]:
            action, message = "wait", "Watch for new commits"
            result["argument"] = "commit"
        elif not context["investigation"]["exploration"] and policy["local_experiments"] and not any(
                entry["speaker"] == "experimenter" for entry in context["thread"]):
            action, message = "experiment", "Exercise the empty input case"
            result["pass_condition"] = "Returns an empty list"
        elif context["investigation"]["exploration"] and policy["local_experiments"]:
            action, message = "open", "Investigate the empty input case"
            result["argument"] = "Empty input"
        else:
            action, message = ("submit" if policy["submit"] else "propose"), "Handle empty input"
            result["finding"] = dict(title="Empty input", description="Handle an empty list", criteria="Return an empty list",
                                     evidence="Empty input case", impact="Avoid a crash", design=False,
                                     human_design_review=False, human_code_review=False, priority=0,
                                     experiments=False, auto_merge=policy["auto_merge"])
    elif stage == "help":
        assert Path.cwd() == Path(job["repository"])
        action, message = "reply", f"Suggested criteria for {title or 'the instance'}"
        if "draft_changes" in fields:
            result["draft_changes"] = None
            if job["request"] == "Add an empty-input criterion":
                action, message = "edit_draft", "Added the empty-input criterion."
                changes = dict.fromkeys(fields["draft_changes"]["required"])
                changes["criteria"] = task["criteria"] + "\nEmpty input returns an empty list."
                result["draft_changes"] = changes
    elif stage == "design":
        action, message = "submit", "Proposed design covering repository interfaces"
    elif stage == "sceptic":
        assert sys.argv[sys.argv.index("--sandbox") + 1] == "read-only"
        assert subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip() == job["revision"]
        action, message = "assess", "Assessed the review findings."
        result["verdicts"] = []
        for number, candidate in enumerate(job["review_batch"]["candidates"], 1):
            decision, reason = "reject", "The requested behavior is independent of this cleanup."
            if candidate == PARSER_REGRESSION:
                decision, reason = "block", "On empty input parse() now reads tokens[0] and raises instead of returning []."
            result["verdicts"].append({"candidate": number, "decision": decision, "issue": None, "reason": reason})
    elif stage == "experiment":
        revision = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
        assert revision == job["revision"]
        if job.get("cluster"):
            assert sys.argv[sys.argv.index("--sandbox") + 1] == "read-only"
            assert job["cluster"]["deployment"] == job["assignment"]["deployment"] == "ydb"
            assert job["assignment"]["revision"] == revision
            assert isinstance(context["distributed_evidence"]["query"]["output"], str)
        else:
            Path("experiment-artifact").write_text("only in build checkout")
        action, message = "pass", f"Verified {job['pass_condition']} at {revision}"
    elif stage == "implement":
        if title == "Run Python checks":
            subprocess.check_call([sys.executable, "-c", "import task_module"])
        if title == "pause" and job["attempts"] == 1:
            Path("partial").write_text("saved")
            Path(os.environ["ZAVOD_TEST_PIPE"]).write_text("started\n")
            signal.pause()
        if title == "broken" and job["attempts"] == 1:
            print("simulated failure", file=sys.stderr)
            return 7
        answered = any(msg["speaker"] == "user" and msg["body"] == "use blue" for msg in context["thread"])
        if job["merge_target"]:
            result["resolved_conflicts"] = []
            target = job["merge_target"]
            pending = subprocess.run(["git", "rev-parse", "--verify", "--quiet", "MERGE_HEAD"],
                                     text=True, stdout=subprocess.PIPE)
            if pending.returncode == 1:
                subprocess.check_call(["git", "merge-base", "--is-ancestor", target, "HEAD"])
            else:
                assert pending.returncode == 0 and pending.stdout.strip() == target
            unmerged = subprocess.check_output(["git", "ls-files", "--unmerged"])
            keep_both = any(msg["speaker"] == "user" and msg["body"] == "keep both" for msg in context["thread"])
            if not unmerged:
                action, message = "submit", "Verified the clean merge result"
            elif title == "conflict" and job["attempts"] == 1:
                result["resolved_conflicts"] = ["feature"]
                action, message = "submit", "Forgot to resolve the conflict"
            elif title == "conflict" and not keep_both:
                Path("feature").write_text("partial resolution\n")
                action, message = "input", "Which changes should be kept? Both edits change the same line."
                result["input_options"] = ["keep both", "keep the incoming change"]
            else:
                if title == "conflict":
                    assert Path("feature").read_text() == "partial resolution\n"
                ours = subprocess.check_output(["git", "show", "HEAD:feature"], text=True)
                theirs = subprocess.check_output(["git", "show", f"{target}:feature"], text=True)
                Path("feature").write_text(ours.rstrip("\n") + "\n" + theirs.rstrip("\n") + "\n")
                result["resolved_conflicts"] = ["feature"]
                action, message = "submit", "Resolved the conflict and preserved both changes"
        elif title == "question" and not answered:
            action, message = "input", "Which color should the button use? Blue follows the theme. Green matches the logo."
            result["input_options"] = ["use blue", "use green"]
        else:
            findings = any(issue["state"] == "open" for issue in context["issues"])
            Path("feature").write_text("revised\n" if findings else "implemented\n")
            action, message = "submit", "Implementation ready for review"
        result["review_files"] = []
        result["author_checks"] = []
        if action == "submit":
            result["review_files"] = [{"path": "feature", "kind": "production"}]
            checks = result["author_checks"]
            if job["merge_target"]:
                checks.append({"check": "Inspect merge", "outcome": "passed", "detail": ""})
            elif title != "blocked checks":
                checks.append({"check": "Inspect feature", "outcome": "passed", "detail": ""})
            if title == "cycle" and (prior := context["previous_author_report"]):
                assert prior["revision"] == job["revision"]
                checks.append({"check": "Focused tests", "outcome": "omitted", "detail": "libc++ still missing"})
            elif title in ("recover", "cycle", "blocked checks"):
                checks.append({"check": "Focused tests", "outcome": "blocked", "detail": "Missing libc++"})
    else:
        result.update(open_issues=[], blocking_issues=[], resolve_issues=[], dismiss_issues=[])
        if stage == "code_review" and title == "redesign" and not task["redesign_count"]:
            action, message = "changes", "Empty input still fails"
            if context["issues"]:
                result["blocking_issues"] = [context["issues"][0]["id"]]
            else:
                result["open_issues"] = [PARSER_REGRESSION]
        elif stage == "code_review" and title == "cycle" and not context["issues"]:
            action, message = "changes", "Empty input regressed. A module rename could also clarify the API."
            result["open_issues"] = ["Rename the parser module", PARSER_REGRESSION]
        elif "experiment" in fields["action"]["enum"] and stage == "code_review" and title == "cycle" and not any(
            msg["speaker"] == "experimenter" for msg in context["thread"]
        ):
            action, message = "experiment", "Exercise the boundary case"
            result["pass_condition"] = "case passes"
        else:
            if title == "recover":
                author = [m for m in context["thread"] if m["speaker"] == "author"]
                assert author[-1]["revision"] == job["revision"]
                assert author[-1]["body"].endswith("Implementation ready for review")
            action, message = "approve", "Reviewed the revision and verified the fixes"
            result["resolve_issues"] = [i["id"] for i in context["issues"]
                                        if i["state"] == "open" and i["scope"] == stage.removesuffix("_review")]
            if title == "cycle" and "followup_scenario" in fields:
                result.update(followup_scenario="Re-run after delivery", pass_condition="passes again")
    result.update(action=action, message=message)
    output = Path(sys.argv[sys.argv.index("-o") + 1])
    assert set(result) == set(schema["required"])
    output.write_text(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
