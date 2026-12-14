"""Discover the model choices offered by Codex and validate per-role overrides."""
import json

from .codex_rpc import CachedCodexQuery, query_codex
from .protocol import AGENT_ROLES, MODEL_FIELDS, Invalid


# These identifiers are accepted by the closed reasoning enum on older Codex CLIs.
STANDARD_REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh")


def printable_choice(value):
    return isinstance(value, str) and bool(value.strip()) and value.isprintable()


def valid_model_id(value):
    return printable_choice(value) and not any(char.isspace() for char in value)


def role_overrides(data):
    for field, column in MODEL_FIELDS.items():
        if field not in data:
            continue
        overrides = data[field]
        if not isinstance(overrides, dict):
            raise Invalid(f"{field} must be an object keyed by agent role")
        for role, value in overrides.items():
            if role not in AGENT_ROLES:
                raise Invalid("Choose an agent role: " + ", ".join(AGENT_ROLES))
            if isinstance(value, str) and column != "fast_mode":
                value = value.strip() or None
            if value is not None:
                if column == "model" and not valid_model_id(value):
                    raise Invalid(f"Model for {role} must be a single model ID or null")
                if column == "reasoning_effort" and not printable_choice(value):
                    raise Invalid(f"Reasoning effort for {role} must be an effort ID or null")
                if column == "fast_mode" and type(value) is not bool:
                    raise Invalid(f"Fast mode for {role} must be a boolean or null")
            yield role, column, value


def catalog_model(row):
    if not isinstance(row, dict) or row.get("hidden"):
        return None
    identifier = row.get("model") or row.get("id")
    if not valid_model_id(identifier):
        return None
    efforts = []
    options = row.get("supportedReasoningEfforts")
    if isinstance(options, list):
        efforts = [item["reasoningEffort"] for item in options
                   if isinstance(item, dict) and printable_choice(item.get("reasoningEffort"))]
    tiers = row.get("serviceTiers")
    if isinstance(tiers, list) and tiers:
        fast = any(isinstance(tier, dict) and tier.get("id") in ("priority", "fast") for tier in tiers)
    else:
        speeds = row.get("additionalSpeedTiers")
        fast = isinstance(speeds, list) and "fast" in speeds
    name = row.get("displayName")
    description = row.get("description")
    effort = row.get("defaultReasoningEffort")
    tier = row.get("defaultServiceTier")
    return {"id": identifier, "name": name if isinstance(name, str) and name else identifier,
            "description": description if isinstance(description, str) else "",
            "reasoning_efforts": efforts, "default_reasoning_effort": effort if printable_choice(effort) else None,
            "default_service_tier": tier if isinstance(tier, str) else None, "supports_fast_mode": fast}


def empty_catalog():
    return {"models": [], "reasoning_efforts": STANDARD_REASONING_EFFORTS,
            "defaults": {"model": None, "reasoning_effort": None, "service_tier": None}}


def read_config(request, cwd=None):
    params = {} if cwd is None else {"cwd": str(cwd)}
    config = (request("config/read", params) or {}).get("config")
    return config if isinstance(config, dict) else {}


def active_profile(config):
    name = config.get("profile")
    return name if isinstance(name, str) else None


def read_catalog(request):
    catalog = empty_catalog()
    # config/read can include credentials and instructions. Only expose these display fields.
    config = read_config(request)
    profiles = config.get("profiles")
    profile = profiles.get(active_profile(config)) if isinstance(profiles, dict) else None
    profile = profile if isinstance(profile, dict) else {}
    defaults = catalog["defaults"]
    for field, key in (("model", "model"), ("reasoning_effort", "model_reasoning_effort"),
                       ("service_tier", "service_tier")):
        value = profile.get(key)
        if value is None:
            value = config.get(key)
        if isinstance(value, str) and value:
            defaults[field] = value
    for layer in (profile, config):
        features = layer.get("features")
        if isinstance(features, dict) and "fast_mode" in features:
            if features["fast_mode"] is False and defaults["service_tier"] in ("priority", "fast"):
                defaults["service_tier"] = "default"
            break
    return read_model_pages(request, catalog)


def read_model_pages(request, catalog):
    params = {"includeHidden": False}
    cursors = set()
    seen = set()
    while True:
        page = request("model/list", params) or {}
        rows = page.get("data")
        if not isinstance(rows, list):
            return None
        for row in rows:
            model = catalog_model(row)
            if model and model["id"] not in seen:
                seen.add(model["id"])
                catalog["models"].append(model)
                if row.get("isDefault") and not catalog["defaults"]["model"]:
                    catalog["defaults"]["model"] = model["id"]
        cursor = page.get("nextCursor")
        if cursor is None or cursor == "":
            return catalog
        if not isinstance(cursor, str) or cursor in cursors:
            return None
        cursors.add(cursor)
        params = {**params, "cursor": cursor}


class ModelCatalog(CachedCodexQuery):
    def __init__(self, codex):
        super().__init__(codex, empty_catalog())

    def query(self):
        return query_codex(self.codex, read_catalog)

    def validate_reasoning_overrides(self, data):
        checked = set(STANDARD_REASONING_EFFORTS)
        for role, column, effort in role_overrides(data):
            if column != "reasoning_effort" or effort is None or effort in checked:
                continue
            # Ask the configured binary to decode the same setting we pass to exec.
            # A catalog can be unavailable or describe a different model from the turn.
            override = "model_reasoning_effort=" + json.dumps(effort, ensure_ascii=False)
            settings = query_codex(self.codex, read_config, overrides=(override,)) or {}
            if settings.get("model_reasoning_effort") != effort:
                raise Invalid(f"Could not verify reasoning effort {effort!r} for {role} with the configured Codex CLI. "
                              "Choose a standard level or use the Codex default.")
            checked.add(effort)


def validate_model_choices(data, config, catalog):
    models = {model["id"]: model for model in catalog["models"]}
    for role in AGENT_ROLES:
        identifier = config["models"][role]
        model = models.get(identifier)
        if model is None:
            # Each checkout resolves its own inherited model. Custom IDs may also be absent from model/list.
            continue
        model_changed = role in data.get("models", {})
        if model_changed or role in data.get("reasoning_efforts", {}):
            effort = config["reasoning_efforts"][role]
            if effort is not None and effort not in model["reasoning_efforts"]:
                raise Invalid(f"{identifier} does not offer reasoning effort {effort} for {role}")
        if model_changed or role in data.get("fast_modes", {}):
            if config["fast_modes"][role] and not model["supports_fast_mode"]:
                raise Invalid(f"{identifier} does not offer fast mode for {role}")
