"""The small structured envelope around each agent's human-readable message."""
import re


class Invalid(ValueError):
    pass


ROLES = {
    "design": "author", "implement": "author",
    "design_review": "reviewer", "code_review": "reviewer",
    "sceptic": "sceptic",
    "experiment": "experimenter", "help": "helper", "prorab": "prorab",
}
AGENT_ROLES = tuple(dict.fromkeys(ROLES.values()))
CHECK_OUTCOMES = ("passed", "failed", "blocked", "omitted")
REVIEW_KINDS = ("production", "test", "test_support")
REVIEW_BUDGET = 3
VERDICTS = ("block", "duplicate", "advisory", "reject")
MAX_REVIEW_FILES = 1000
MAX_CHECKS = 6
MAX_CHECK_NAME = 120
MAX_CHECK_DETAIL = 240
MODEL_FIELDS = {"models": "model", "reasoning_efforts": "reasoning_effort", "fast_modes": "fast_mode"}
ACTIONS = {
    "design": ["submit", "input", "experiment"],
    "implement": ["submit", "propose_design", "input", "experiment"],
    "design_review": ["approve", "changes", "input", "experiment"],
    "code_review": ["approve", "changes", "input", "experiment"],
    "sceptic": ["assess"],
    "experiment": ["pass", "fail", "inconclusive"],
    "help": ["reply"],
    "prorab": ["open", "inspect", "issues", "history", "experiment", "propose", "submit", "ask",
               "continue", "wait", "done"],
}


DRAFT_FIELDS = {"title": "string", "description": "string", "criteria": "string",
                "design": "boolean", "priority": "integer", "revision": "string", "experiments": "boolean",
                "branch": "string"}
BRANCH_SEGMENT_BYTES = 255
# Git's files backend appends ".lock" to the leaf when it writes a ref.
BRANCH_FEATURE_BYTES = BRANCH_SEGMENT_BYTES - len(".lock")


def draft_values(data, *, comparison=False):
    values = {}
    # Draft helpers cannot change operator approval or merge settings.
    settings = {"auto_merge": "boolean", "human_design_review": "boolean", "human_code_review": "boolean"}
    for key, kind in (DRAFT_FIELDS | settings).items():
        if key not in data:
            continue
        value = data[key]
        if comparison and kind == "string" and isinstance(value, dict):
            if (value.keys() != {"sha256"} or not isinstance(value["sha256"], str)
                    or not re.fullmatch(r"[0-9a-f]{64}", value["sha256"])):
                raise Invalid(f"Invalid comparison for {key}")
        elif key == "priority":
            if value is None or (isinstance(value, str) and not value.strip()):
                value = 0
            value = integer(value, key)
        elif kind == "boolean":
            if type(value) is not bool:
                raise Invalid(f"{key} must be a boolean")
        elif key in ("revision", "branch"):
            if value is not None and not isinstance(value, str):
                raise Invalid(f"{key} must be text")
            value = (value or "").strip() or None
            if key == "branch" and value is not None:
                parts = value.split("/")
                if len(parts) != 3 or not all(parts) or "\0" in value:
                    raise Invalid("Enter a branch name in the form area/component/feature")
                if any(len(part.encode()) > BRANCH_SEGMENT_BYTES for part in parts[:2]):
                    raise Invalid(f"Branch area and component must fit in {BRANCH_SEGMENT_BYTES} UTF-8 bytes each")
                if len(parts[-1].encode()) > BRANCH_FEATURE_BYTES:
                    raise Invalid(f"Branch feature must fit in {BRANCH_FEATURE_BYTES} UTF-8 bytes")
        elif not isinstance(value, str):
            raise Invalid(f"{key} must be text")
        values[key] = value
    return values


def allows_repository(resource, repository):
    return not resource["repositories"] or repository in resource["repositories"]


def labels(values):
    if not isinstance(values, list):
        raise Invalid("Cluster labels must be an array")
    names = {nonempty(value, "label") for value in values}
    if any(not name.isprintable() or len(name) > 64 or "," in name for name in names):
        raise Invalid("Use printable labels up to 64 characters without commas")
    return sorted(names)


DEPLOYMENTS = ("ydb",)


def deployment(value):
    mode = value.get("deployment")
    if mode not in DEPLOYMENTS:
        raise Invalid("Specify ydb deployment for a dedicated YDB cluster")
    return mode


def validate_slice_name(value):
    slice_name = nonempty(value, "YDB slice name")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", slice_name):
        raise Invalid("Use a YDB slice name of up to 64 letters, digits, underscores or hyphens")
    return slice_name


def cluster_request(value):
    if not isinstance(value, dict) or set(value) - {"slice"} != {"deployment", "min_hosts", "labels"}:
        raise Invalid("Specify deployment, min_hosts and labels for a YDB experiment")
    count = integer(value["min_hosts"], "minimum hosts")
    if count < 1:
        raise Invalid("A YDB experiment requires at least one host")
    request = {"deployment": deployment(value), "min_hosts": count, "labels": labels(value["labels"])}
    if "slice" in value:
        request["slice"] = validate_slice_name(value["slice"])
    return request


def result_schema(stage, *, editable_draft=False, experiments=True, resolve_conflicts=False, clusters=False,
                  redesign=False):
    actions = [action for action in ACTIONS[stage] if experiments or action != "experiment"]
    if redesign:
        # A mandatory design discussion must progress without user input or a build slot.
        actions = [action for action in actions if action not in ("input", "experiment")]
    fields = {
        "action": {"type": "string", "enum": actions},
        "message": {"type": "string"},
    }
    if stage == "prorab":
        def optional_object(fields):
            return {"type": ["object", "null"], "properties": fields, "required": list(fields),
                    "additionalProperties": False}

        text = {"type": "string"}
        fields.update(argument=text, memory={"type": ["string", "null"]},
                      finding=optional_object({**{key: text for key in ("title", "description", "criteria", "impact", "evidence")},
                                               "priority": {"type": "integer"},
                                               **{key: {"type": "boolean"} for key in
                                                  ("design", "human_design_review", "human_code_review",
                                                   "experiments", "auto_merge")}}))
    if "input" in actions:
        fields["input_options"] = {"type": "array", "items": {"type": "string"}}
    if stage == "implement":
        fields["review_files"] = {"type": "array", "items": {
            "type": "object", "properties": {
                "path": {"type": "string"}, "kind": {"type": "string", "enum": list(REVIEW_KINDS)}},
            "required": ["path", "kind"], "additionalProperties": False}}
        fields["author_checks"] = {"type": "array", "items": {
            "type": "object", "properties": {
                "check": {"type": "string"},
                "outcome": {"type": "string", "enum": list(CHECK_OUTCOMES)},
                "detail": {"type": "string"}},
            "required": ["check", "outcome", "detail"], "additionalProperties": False}}
    if "experiment" in actions:
        fields["pass_condition"] = {"type": "string"}
        if clusters:
            fields["cluster"] = {
                "type": ["object", "null"],
                "properties": {"deployment": {"type": "string", "enum": list(DEPLOYMENTS)},
                               "min_hosts": {"type": "integer", "minimum": 1},
                               "labels": {"type": "array", "items": {"type": "string"}}},
                "required": ["deployment", "min_hosts", "labels"], "additionalProperties": False,
            }
    if resolve_conflicts:
        fields["resolved_conflicts"] = {"type": "array", "items": {"type": "string"}}
    if ROLES[stage] == "reviewer":
        for key in ("open_issues", "blocking_issues", "resolve_issues", "dismiss_issues"):
            fields[key] = {"type": "array", "items": {
                "type": "string" if key == "open_issues" else "integer"}}
    if stage == "sceptic":
        fields["verdicts"] = {"type": "array", "items": {
            "type": "object", "properties": {
                "candidate": {"type": "integer"}, "decision": {"type": "string", "enum": list(VERDICTS)},
                "issue": {"type": ["integer", "null"]}, "reason": {"type": "string"}},
            "required": ["candidate", "decision", "issue", "reason"], "additionalProperties": False}}
    if stage == "code_review" and experiments:
        fields["followup_scenario"] = {"type": "string"}
    if stage == "help" and editable_draft:
        fields["action"]["enum"] = ["reply", "edit_draft"]
        fields["draft_changes"] = {
            "type": ["object", "null"],
            "properties": {key: {"type": [kind, "null"]} for key, kind in DRAFT_FIELDS.items()},
            "required": list(DRAFT_FIELDS), "additionalProperties": False,
        }
    return {"type": "object", "properties": fields, "required": list(fields),
            "additionalProperties": False}


def nonempty(value, name):
    if not isinstance(value, str) or not value.strip():
        raise Invalid(f"{name} must contain text")
    return value.strip()


def integer(value, name):
    if type(value) is not int or not -(2**63) <= value < 2**63:
        raise Invalid(f"{name} must be a signed 64-bit integer")
    return value


def validate_review_files(files, action):
    if not isinstance(files, list) or len(files) > MAX_REVIEW_FILES:
        raise Invalid(f"Provide an array of at most {MAX_REVIEW_FILES} review files")
    if files and action != "submit":
        raise Invalid("Review files belong to implementation submissions only")
    for entry in files:
        if not isinstance(entry, dict) or set(entry) != {"path", "kind"} or entry["kind"] not in REVIEW_KINDS:
            raise Invalid("Invalid review file")
        path = entry["path"]
        if (not isinstance(path, str) or "\0" in path or re.search(r"[\ud800-\udfff]", path)
                or len(path.encode()) > 4096 or any(part in ("", ".", "..") for part in path.split("/"))):
            raise Invalid("Expected a repository-relative review path")


def validate_author_checks(checks, action):
    if not isinstance(checks, list) or len(checks) > MAX_CHECKS:
        raise Invalid(f"Provide an array of at most {MAX_CHECKS} author checks")
    if bool(checks) != (action == "submit"):
        raise Invalid("Report checks or verification gaps on implementation submission only")
    for entry in checks:
        if not isinstance(entry, dict) or set(entry) != {"check", "outcome", "detail"}:
            raise Invalid("Invalid author check fields")
        nonempty(entry["check"], "check")
        if entry["outcome"] not in CHECK_OUTCOMES:
            raise Invalid("Invalid author check outcome")
        if not isinstance(entry["detail"], str):
            raise Invalid("Check detail must be text")
        if len(entry["check"]) > MAX_CHECK_NAME or len(entry["detail"]) > MAX_CHECK_DETAIL:
            raise Invalid("Author check or detail is too long")
        if entry["outcome"] in ("blocked", "omitted"):
            nonempty(entry["detail"], "reason for the verification gap")


def validate_result(stage, result, *, editable_draft=False, experiments=True, resolve_conflicts=False,
                    issues=(), candidates=(), clusters=False, redesign=False, review_stage=None):
    schema = result_schema(stage, editable_draft=editable_draft, experiments=experiments,
                           resolve_conflicts=resolve_conflicts, clusters=clusters, redesign=redesign)
    if not isinstance(result, dict) or set(result) != set(schema["required"]):
        raise Invalid("Agent response fields do not match the turn schema")
    if result["action"] not in schema["properties"]["action"]["enum"]:
        raise Invalid("Invalid action for this role")
    nonempty(result["message"], "message")
    if stage == "prorab":
        action = result["action"]
        if not isinstance(result["argument"], str) or (result["memory"] is not None and not isinstance(result["memory"], str)):
            raise Invalid("Invalid Prorab argument or memory")
        if action in ("open", "inspect", "issues", "history", "wait"):
            nonempty(result["argument"], "argument")
        elif result["argument"]:
            raise Invalid("Unexpected argument")
        if action in ("propose", "submit"):
            fields = schema["properties"]["finding"]["properties"]
            if not isinstance(result["finding"], dict) or result["finding"].keys() != fields.keys():
                raise Invalid("Expected complete finding")
            for key, field in fields.items():
                if field["type"] == "string":
                    nonempty(result["finding"][key], key)
            draft_values(result["finding"])
        elif result["finding"] is not None:
            raise Invalid("Unexpected finding")
        if action != "experiment" and result["pass_condition"]:
            raise Invalid("Unexpected pass condition")
    if stage == "implement":
        validate_review_files(result["review_files"], result["action"])
        validate_author_checks(result["author_checks"], result["action"])
    if "input_options" in result:
        options = result["input_options"]
        if not isinstance(options, list):
            raise Invalid("input_options must be an array")
        if result["action"] == "input":
            if not 2 <= len(options) <= 3:
                raise Invalid("An input request needs two or three suggested answers")
            if len({nonempty(option, "suggested answer").casefold() for option in options}) != len(options):
                raise Invalid("Suggested answers must be distinct")
        elif options:
            raise Invalid("Suggested answers belong to an input request")
    if result["action"] == "edit_draft":
        changes = result["draft_changes"]
        if not isinstance(changes, dict) or set(changes) != set(DRAFT_FIELDS):
            raise Invalid("Invalid draft edit fields")
        if not draft_values({key: value for key, value in changes.items() if value is not None}):
            raise Invalid("An edit must specify at least one draft field")
    elif result.get("draft_changes") is not None:
        raise Invalid("A reply cannot modify a draft")
    if "pass_condition" in result:
        if not isinstance(result["pass_condition"], str):
            raise Invalid("pass_condition must be a string")
        if result["action"] == "experiment":
            nonempty(result["pass_condition"], "experiment pass condition")
    if resolve_conflicts:
        paths = result["resolved_conflicts"]
        if not isinstance(paths, list) or any(not isinstance(path, str) or not path for path in paths):
            raise Invalid("resolved_conflicts must be an array of nonempty paths")
    if "followup_scenario" in result:
        if not isinstance(result["followup_scenario"], str):
            raise Invalid("followup_scenario must be a string")
        if result["followup_scenario"]:
            if result["action"] != "approve":
                raise Invalid("A follow-up scenario belongs to an approved review")
            nonempty(result["followup_scenario"], "follow-up scenario")
            nonempty(result["pass_condition"], "follow-up pass condition")
    if result.get("cluster") is not None:
        if result["action"] != "experiment" and not result.get("followup_scenario"):
            raise Invalid("Cluster requirements belong to an experiment")
        request = cluster_request(result["cluster"])
        if set(request) != set(schema["properties"]["cluster"]["required"]):
            raise Invalid("Agent cluster requests must use capabilities")
    seen = set()
    for key in ("open_issues", "blocking_issues", "resolve_issues", "dismiss_issues"):
        if key not in result:
            continue
        if not isinstance(result[key], list):
            raise Invalid(f"{key} must be an array")
        for value in result[key]:
            if key == "open_issues":
                nonempty(value, "issue")
            else:
                integer(value, "issue id")
                if value in seen:
                    raise Invalid("A finding can have only one disposition per review")
                seen.add(value)
    if ROLES[stage] == "reviewer":
        blockers = result["blocking_issues"]
        if result["action"] == "changes":
            if not (result["open_issues"] or blockers):
                raise Invalid("A changes request must cite at least one new or existing blocker")
        elif result["open_issues"] or blockers:
            raise Invalid("Propose or cite blockers only in a changes request")
        if seen - {issue["id"] for issue in issues
                   if issue["state"] == "open" and issue["scope"] == stage.removesuffix("_review")}:
            raise Invalid("Review decisions must reference open issues in the current review scope")
    if stage == "sceptic":
        scope = (review_stage or "code_review").removesuffix("_review")
        open_issues = {issue["id"] for issue in issues if issue["state"] == "open" and issue["scope"] == scope}
        verdicts = result["verdicts"]
        if not isinstance(verdicts, list) or len(verdicts) != len(candidates):
            raise Invalid("Return one verdict per proposed blocker")
        for number, verdict in enumerate(verdicts, 1):
            if not isinstance(verdict, dict) or set(verdict) != {"candidate", "decision", "issue", "reason"}:
                raise Invalid("Invalid sceptic verdict fields")
            if integer(verdict["candidate"], "candidate") != number or verdict["decision"] not in VERDICTS:
                raise Invalid("Return a valid verdict for each candidate in numbered order")
            if verdict["decision"] == "duplicate":
                if integer(verdict["issue"], "issue") not in open_issues:
                    raise Invalid("Duplicate must reference an open issue in the current review scope")
            elif verdict["issue"] is not None:
                raise Invalid("Only a duplicate references an existing issue")
            nonempty(verdict["reason"], "verdict reason")
