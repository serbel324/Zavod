#!/usr/bin/env python3
"""Deterministic stand-in for the Codex CLI, exercised in real Git worktrees."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys


def app_server():
    assert sys.argv[2:] == ["--listen", "stdio://"]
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
        if "cwd" in request["params"]:
            assert Path(request["params"]["cwd"]) == Path.cwd()
            checkout_model = Path(".fake-codex-model")
            if checkout_model.is_file():
                config["model"] = checkout_model.read_text().strip() or None
                config["model_provider"] = "checkout-provider"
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
            request = json.loads(sys.stdin.readline())
            assert request["method"] == "model/list" and request["params"].get("cursor") == cursor
            assert request["params"]["includeHidden"] is False
            assert request["params"].get("modelProvider") == config.get("model_provider")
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
    if model_log:
        options = [arg for arg in sys.argv[2:] if arg.startswith("--model")]
        options.extend(value for flag, value in zip(sys.argv, sys.argv[1:]) if flag == "-c")
        with open(model_log, "a") as log:
            print(json.dumps([job["id"], options]), file=log)
    schema = json.loads(Path(sys.argv[sys.argv.index("--output-schema") + 1]).read_text())
    fields = schema["properties"]
    result = {key: "" for key in ("pass_condition", "followup_scenario") if key in fields}
    if "input_options" in fields:
        result["input_options"] = []
    if stage == "help":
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
    elif stage == "experiment":
        revision = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
        assert revision == job["revision"]
        Path("experiment-artifact").write_text("only in build checkout")
        action, message = "pass", f"Verified {job['pass_condition']} at {revision}"
    elif stage == "implement":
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
            target = subprocess.check_output(["git", "rev-parse", "MERGE_HEAD"], text=True).strip()
            assert target == job["merge_target"]
            assert subprocess.check_output(["git", "ls-files", "--unmerged"])
            keep_both = any(msg["speaker"] == "user" and msg["body"] == "keep both" for msg in context["thread"])
            if title == "conflict" and job["attempts"] == 1:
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
    else:
        result.update(open_issues=[], resolve_issues=[], dismiss_issues=[])
        if stage == "code_review" and title == "cycle" and not context["issues"]:
            action, message = "changes", "Please cover the boundary case."
            result["open_issues"] = ["Boundary case"]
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
            result["resolve_issues"] = [i["id"] for i in context["issues"] if i["state"] == "open"]
            if title == "cycle" and "followup_scenario" in fields:
                result.update(followup_scenario="Re-run after delivery", pass_condition="passes again")
    result.update(action=action, message=message)
    output = Path(sys.argv[sys.argv.index("-o") + 1])
    assert set(result) == set(schema["required"])
    output.write_text(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
