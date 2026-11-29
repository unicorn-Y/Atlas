"""Declarative model configuration rules (model-config-rules / CO27-I024).

Atlas used to derive every model capability from models.dev plus five manually
editable booleans. ZCode layers ordered rule sets instead: built-in provider
templates, per-provider rules, regex model rules, and user-editable personal
rules that can override or clear inherited values.

This module implements the data layer (not the vendor's 561-row built-in
table)::

    {
      "modelRules": [...],               # regex modelMatch
      "modelApiRules": [...],            # regex apiType
      "providerSiteRules": [...],        # provider site defaults
      "templateModelRules": [...],       # match a provider template id
      "builtinProviderModelRules": [...],
      "personalProviderModelRules": [...],
      "manualProviderModelRules": [...]  # highest precedence, may clear
    }

Every rule is a JSON object with optional match keys (``provider``,
``providerMatch``, ``modelMatch``, ``apiType``, ``baseUrl``, ``template``) and
a ``properties`` object using the canonical ZCode field names:

``requiresMfjsToolSchema``, ``contextWindow``, ``maxOutputTokens``,
``inputFormat`` (text/image/video/audio/pdf), ``outputFormat``,
``supportsToolCall``, ``supportsJsonSchemaOutput``,
``supportsNativeWebSearch``, ``supportsMidConversationSystem`` and
``optionSpecs`` (``reasoningLevel`` / ``maxOutputTokens`` values and maps).

Rules are applied from generic to specific; personal rules come last so a user
override always wins. ``clear`` removes inherited properties: a list of field
names or ``"*"`` for everything.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from atlas.models.option_map import OptionMapError, compile_option_map

INPUT_FORMATS = ("text", "image", "video", "audio", "pdf")
OUTPUT_FORMATS = ("text",)
_BOOL_FIELDS = (
    "requires_mfjs_tool_schema",
    "supports_tool_call",
    "supports_json_schema_output",
    "supports_native_web_search",
    "supports_mid_conversation_system",
    "supports_reasoning",
)
_INT_FIELDS = ("context_window", "max_output_tokens", "max_input_tokens")
_FORMAT_FIELDS = ("input_format", "output_format")

_FIELD_ALIASES: dict[str, str] = {
    "requiresMfjsToolSchema": "requires_mfjs_tool_schema",
    "requires_mfjs_tool_schema": "requires_mfjs_tool_schema",
    "contextWindow": "context_window",
    "context_window": "context_window",
    "maxOutputTokens": "max_output_tokens",
    "max_output_tokens": "max_output_tokens",
    "maxInputTokens": "max_input_tokens",
    "max_input_tokens": "max_input_tokens",
    "inputFormat": "input_format",
    "input_format": "input_format",
    "outputFormat": "output_format",
    "output_format": "output_format",
    "supportsToolCall": "supports_tool_call",
    "supports_tool_call": "supports_tool_call",
    "supportsJsonSchemaOutput": "supports_json_schema_output",
    "supports_json_schema_output": "supports_json_schema_output",
    "supportsNativeWebSearch": "supports_native_web_search",
    "supports_native_web_search": "supports_native_web_search",
    "supportsMidConversationSystem": "supports_mid_conversation_system",
    "supports_mid_conversation_system": "supports_mid_conversation_system",
    "supportsReasoning": "supports_reasoning",
    "supports_reasoning": "supports_reasoning",
    "optionSpecs": "option_specs",
    "option_specs": "option_specs",
}

_RULE_CATEGORIES = (
    "modelApiRules",
    "modelRules",
    "providerSiteRules",
    "templateModelRules",
    "builtinProviderModelRules",
    "personalProviderModelRules",
    "manualProviderModelRules",
)

#: Built-in rule rows shipped with Atlas. Capability fields are intentionally
#: absent here: models.dev remains the capability source of truth, while these
#: rows supply declaration-driven option maps for families that need a wire
#: shape different from the generic OpenAI-compatible default.
BUILTIN_MODEL_RULES: dict[str, list[dict[str, Any]]] = {
    "modelApiRules": [
        {
            "id": "builtin-api-anthropic-thinking",
            "apiType": "^anthropic_messages$",
            "properties": {
                "optionSpecs": {
                    "reasoningLevel": {
                        "values": ["low", "medium", "high", "max"],
                        "map": {
                            "thinking": {
                                "type": "enabled",
                                "budget_tokens": {
                                    "expr": "reasoningLevel == 'max' ? 32000 : reasoningLevel == 'high' ? 16000 : 8000"
                                },
                            }
                        },
                    }
                }
            },
        },
        {
            "id": "builtin-api-openai-reasoning",
            "apiType": "^(openai|chat_completions|codex_responses)$",
            "properties": {
                "optionSpecs": {
                    "reasoningLevel": {
                        "values": ["minimal", "low", "medium", "high"],
                        "map": {"reasoning_effort": {"expr": "reasoningLevel"}},
                    },
                    "maxOutputTokens": {
                        "map": {"max_output_tokens": {"expr": "maxOutputTokens"}},
                    },
                }
            },
        },
    ],
    "templateModelRules": [
        {
            "id": "builtin-template-gemini-thinking",
            "template": "gemini",
            "properties": {
                "optionSpecs": {
                    "reasoningLevel": {
                        "values": ["low", "high"],
                        "map": {
                            "extra_body": {
                                "google": {
                                    "thinking_config": {
                                        "thinking_budget": {
                                            "expr": "reasoningLevel == 'high' ? 24576 : 1024"
                                        }
                                    }
                                }
                            }
                        },
                    }
                }
            },
        }
    ],
}


@dataclass
class ModelConfigIssue:
    code: str
    message: str
    field: str | None = None
    severity: str = "error"

    def to_dict(self) -> dict[str, Any]:
        payload = {"code": self.code, "message": self.message, "severity": self.severity}
        if self.field:
            payload["field"] = self.field
        return payload


@dataclass
class ModelProperties:
    """Canonical model properties; ``None`` means "not declared"."""

    requires_mfjs_tool_schema: bool | None = None
    context_window: int | None = None
    max_output_tokens: int | None = None
    max_input_tokens: int | None = None
    input_format: frozenset[str] | None = None
    output_format: frozenset[str] | None = None
    supports_tool_call: bool | None = None
    supports_json_schema_output: bool | None = None
    supports_native_web_search: bool | None = None
    supports_mid_conversation_system: bool | None = None
    supports_reasoning: bool | None = None
    option_specs: dict[str, Any] = field(default_factory=dict)

    def copy(self) -> "ModelProperties":
        return ModelProperties(
            requires_mfjs_tool_schema=self.requires_mfjs_tool_schema,
            context_window=self.context_window,
            max_output_tokens=self.max_output_tokens,
            max_input_tokens=self.max_input_tokens,
            input_format=self.input_format,
            output_format=self.output_format,
            supports_tool_call=self.supports_tool_call,
            supports_json_schema_output=self.supports_json_schema_output,
            supports_native_web_search=self.supports_native_web_search,
            supports_mid_conversation_system=self.supports_mid_conversation_system,
            supports_reasoning=self.supports_reasoning,
            option_specs=_deep_copy(self.option_specs),
        )

    def merge(self, patch: "ModelProperties") -> "ModelProperties":
        """Return a new value with every declared field from *patch* applied."""
        result = self.copy()
        for name in (
            "requires_mfjs_tool_schema", "context_window", "max_output_tokens",
            "max_input_tokens", "input_format", "output_format", "supports_tool_call",
            "supports_json_schema_output", "supports_native_web_search",
            "supports_mid_conversation_system", "supports_reasoning",
        ):
            value = getattr(patch, name)
            if value is not None:
                setattr(result, name, value)
        if patch.option_specs:
            merged_specs = _deep_copy(result.option_specs)
            for option_name, spec in patch.option_specs.items():
                merged_specs[option_name] = {
                    **_deep_copy(merged_specs.get(option_name) or {}),
                    **_deep_copy(spec),
                }
            result.option_specs = merged_specs
        return result

    def clear(self, fields: Iterable[str] | str | None) -> "ModelProperties":
        """Reset selected properties (``"*"`` = all)."""
        result = self.copy()
        if fields == "*":
            return ModelProperties()
        for name in fields or ():
            canonical = _FIELD_ALIASES.get(str(name), str(name))
            if canonical == "option_specs":
                result.option_specs = {}
            elif canonical in _BOOL_FIELDS or canonical in _INT_FIELDS or canonical in _FORMAT_FIELDS:
                setattr(result, canonical, None)
        return result

    def to_dict(self, *, include_none: bool = False) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for name in (
            "requires_mfjs_tool_schema", "context_window", "max_output_tokens",
            "max_input_tokens", "input_format", "output_format", "supports_tool_call",
            "supports_json_schema_output", "supports_native_web_search",
            "supports_mid_conversation_system", "supports_reasoning",
        ):
            value = getattr(self, name)
            if value is None:
                if include_none:
                    result[name] = None
                continue
            if isinstance(value, frozenset):
                result[name] = sorted(value, key=INPUT_FORMATS.index if name == "input_format" else OUTPUT_FORMATS.index)
            else:
                result[name] = value
        if self.option_specs:
            result["option_specs"] = _deep_copy(self.option_specs)
        return result

    def capabilities(self) -> dict[str, Any]:
        """Legacy ``ModelManager`` capability keys derived from this config."""
        caps: dict[str, Any] = {}
        if self.context_window is not None:
            caps["context_window"] = self.context_window
        if self.max_output_tokens is not None:
            caps["max_output_tokens"] = self.max_output_tokens
        if self.supports_tool_call is not None:
            caps["supports_tools"] = self.supports_tool_call
        if self.supports_reasoning is not None:
            caps["supports_reasoning"] = self.supports_reasoning
        if self.input_format is not None:
            caps["input_modalities"] = sorted(
                self.input_format, key=lambda item: INPUT_FORMATS.index(item) if item in INPUT_FORMATS else len(INPUT_FORMATS)
            )
            if "image" in self.input_format:
                caps["supports_vision"] = True
            if "pdf" in self.input_format:
                caps["supports_pdf"] = True
            if "audio" in self.input_format:
                caps["supports_audio"] = True
            if "video" in self.input_format:
                caps["supports_video"] = True
        if self.output_format is not None:
            caps["output_modalities"] = sorted(self.output_format)
        if self.supports_json_schema_output is not None:
            caps["supports_json_schema_output"] = self.supports_json_schema_output
        if self.supports_native_web_search is not None:
            caps["supports_native_web_search"] = self.supports_native_web_search
        if self.supports_mid_conversation_system is not None:
            caps["supports_mid_conversation_system"] = self.supports_mid_conversation_system
        if self.requires_mfjs_tool_schema is not None:
            caps["requires_mfjs_tool_schema"] = self.requires_mfjs_tool_schema
        return caps


@dataclass
class ModelRule:
    id: str
    category: str
    layer: str
    provider: str | None = None
    provider_pattern: str | None = None
    model_pattern: str | None = None
    api_pattern: str | None = None
    base_url_pattern: str | None = None
    template: str | None = None
    properties: ModelProperties = field(default_factory=ModelProperties)
    clear: tuple[str, ...] = ()
    enabled: bool = True
    _provider_re: re.Pattern[str] | None = field(default=None, repr=False)
    _model_re: re.Pattern[str] | None = field(default=None, repr=False)
    _api_re: re.Pattern[str] | None = field(default=None, repr=False)
    _base_url_re: re.Pattern[str] | None = field(default=None, repr=False)

    def matches(self, *, provider: str, model: str, api_mode: str, base_url: str, template: str) -> bool:
        if not self.enabled:
            return False
        if self.provider and self.provider.casefold() != provider.casefold():
            return False
        if self._provider_re is not None and not self._provider_re.search(provider):
            return False
        if self._model_re is not None and not self._model_re.search(model):
            return False
        if self._api_re is not None and not self._api_re.search(api_mode):
            return False
        if self._base_url_re is not None and not self._base_url_re.search(base_url):
            return False
        if self.template and self.template.casefold() != str(template or "").casefold():
            return False
        return True


@dataclass
class ResolvedModelConfig:
    provider: str
    model: str
    properties: ModelProperties
    applied_rules: list[str] = field(default_factory=list)
    issues: list[ModelConfigIssue] = field(default_factory=list)

    def capabilities(self) -> dict[str, Any]:
        return self.properties.capabilities()

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "model": self.model,
            "properties": self.properties.to_dict(),
            "applied_rules": list(self.applied_rules),
            "issues": [issue.to_dict() for issue in self.issues],
        }


def _deep_copy(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _deep_copy(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_deep_copy(item) for item in value]
    return value


def _compile_pattern(pattern: Any, field_name: str, issues: list[ModelConfigIssue]) -> re.Pattern[str] | None:
    if pattern is None or pattern == "":
        return None
    if not isinstance(pattern, str):
        issues.append(ModelConfigIssue("invalid-pattern", f"{field_name} must be a string", field_name))
        return None
    try:
        return re.compile(pattern)
    except re.error as exc:
        issues.append(ModelConfigIssue("invalid-pattern", f"{field_name} is not a valid regex: {exc}", field_name))
        return None


def normalize_properties(raw: Any) -> tuple[ModelProperties, list[ModelConfigIssue]]:
    """Normalize a rule ``properties`` object into :class:`ModelProperties`."""
    properties = ModelProperties()
    issues: list[ModelConfigIssue] = []
    if raw is None:
        return properties, issues
    if not isinstance(raw, Mapping):
        issues.append(ModelConfigIssue("invalid-properties", "properties must be an object"))
        return properties, issues

    for raw_name, value in raw.items():
        name = _FIELD_ALIASES.get(str(raw_name))
        if name is None:
            issues.append(ModelConfigIssue("unknown-field", f"unknown model property: {raw_name}", str(raw_name)))
            continue
        if name in _BOOL_FIELDS:
            if not isinstance(value, bool):
                issues.append(ModelConfigIssue("invalid-value", f"{raw_name} must be a boolean", str(raw_name)))
            else:
                setattr(properties, name, value)
            continue
        if name in _INT_FIELDS:
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                issues.append(ModelConfigIssue("invalid-value", f"{raw_name} must be a positive integer", str(raw_name)))
            else:
                setattr(properties, name, value)
            continue
        if name in _FORMAT_FIELDS:
            allowed = INPUT_FORMATS if name == "input_format" else OUTPUT_FORMATS
            formats = _normalize_formats(value, allowed, raw_name, issues)
            if formats is not None:
                setattr(properties, name, formats)
            continue
        if name == "option_specs":
            specs, spec_issues = _normalize_option_specs(value)
            issues.extend(spec_issues)
            properties.option_specs = specs
    return properties, issues


def _normalize_formats(
    value: Any, allowed: tuple[str, ...], field_name: str, issues: list[ModelConfigIssue],
) -> frozenset[str] | None:
    if isinstance(value, Mapping):
        prefix = "supports"
        formats = {
            key[len(prefix):].lower()
            for key, enabled in value.items()
            if isinstance(key, str) and key.startswith(prefix) and enabled is True
        }
        unknown = [item for item in formats if item not in allowed]
        if unknown:
            issues.append(ModelConfigIssue("invalid-value", f"{field_name} has unknown formats: {', '.join(sorted(unknown))}", field_name))
        return frozenset(item for item in formats if item in allowed)
    if isinstance(value, str):
        value = [item.strip() for item in value.split(",") if item.strip()]
    if isinstance(value, (list, tuple, set, frozenset)):
        formats = {str(item).strip().lower() for item in value if str(item).strip()}
        unknown = formats.difference(allowed)
        if unknown:
            issues.append(ModelConfigIssue("invalid-value", f"{field_name} has unknown formats: {', '.join(sorted(unknown))}", field_name))
        return frozenset(item for item in formats if item in allowed)
    issues.append(ModelConfigIssue("invalid-value", f"{field_name} must be a list or object", field_name))
    return None


def _normalize_option_specs(value: Any) -> tuple[dict[str, Any], list[ModelConfigIssue]]:
    issues: list[ModelConfigIssue] = []
    if not isinstance(value, Mapping):
        return {}, [ModelConfigIssue("invalid-value", "optionSpecs must be an object", "optionSpecs")]
    specs: dict[str, Any] = {}
    for option_name, spec in value.items():
        if not isinstance(spec, Mapping):
            issues.append(ModelConfigIssue("invalid-value", f"optionSpecs.{option_name} must be an object", "optionSpecs"))
            continue
        normalized: dict[str, Any] = {}
        values = spec.get("values")
        if values is not None:
            if not isinstance(values, list) or not all(isinstance(item, str) and item for item in values):
                issues.append(ModelConfigIssue("invalid-value", f"optionSpecs.{option_name}.values must be a string list", "optionSpecs"))
            else:
                normalized["values"] = [item.strip().lower() for item in values]
        max_value = spec.get("max")
        if max_value is not None:
            if isinstance(max_value, bool) or not isinstance(max_value, int) or max_value <= 0:
                issues.append(ModelConfigIssue("invalid-value", f"optionSpecs.{option_name}.max must be a positive integer", "optionSpecs"))
            else:
                normalized["max"] = max_value
        option_map = spec.get("map", spec.get("optionMap"))
        if option_map is not None:
            try:
                compile_option_map(option_map)
            except OptionMapError as exc:
                issues.append(ModelConfigIssue("invalid-option-map", f"optionSpecs.{option_name}.map: {exc}", "optionSpecs"))
            else:
                normalized["map"] = _deep_copy(option_map)
        specs[str(option_name)] = normalized
    return specs, issues


def compile_rule(raw: Any, *, category: str, layer: str) -> tuple[ModelRule | None, list[ModelConfigIssue]]:
    """Validate one JSON rule row."""
    if not isinstance(raw, Mapping):
        return None, [ModelConfigIssue("invalid-rule", f"{category} rule must be an object")]
    rule_id = str(raw.get("id") or "").strip()
    if not rule_id:
        return None, [ModelConfigIssue("missing-id", f"{category} rule is missing id")]
    properties, issues = normalize_properties(raw.get("properties"))
    clear_raw = raw.get("clear")
    clear: tuple[str, ...] = ()
    if clear_raw == "*":
        clear = ("*",)
    elif isinstance(clear_raw, list):
        clear = tuple(str(item) for item in clear_raw if str(item).strip())
    elif clear_raw is not None:
        issues.append(ModelConfigIssue("invalid-value", "clear must be '*' or a list of field names", "clear"))
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        issues.append(ModelConfigIssue("invalid-value", "enabled must be a boolean", "enabled"))
        enabled = True
    rule = ModelRule(
        id=rule_id,
        category=category,
        layer=layer,
        provider=str(raw.get("provider") or "").strip() or None,
        provider_pattern=str(raw.get("providerMatch") or "").strip() or None,
        model_pattern=str(raw.get("modelMatch") or "").strip() or None,
        api_pattern=str(raw.get("apiType") or "").strip() or None,
        base_url_pattern=str(raw.get("baseUrl") or "").strip() or None,
        template=str(raw.get("template") or "").strip() or None,
        properties=properties,
        clear=clear,
        enabled=enabled,
        _provider_re=_compile_pattern(raw.get("providerMatch"), "providerMatch", issues),
        _model_re=_compile_pattern(raw.get("modelMatch"), "modelMatch", issues),
        _api_re=_compile_pattern(raw.get("apiType"), "apiType", issues),
        _base_url_re=_compile_pattern(raw.get("baseUrl"), "baseUrl", issues),
    )
    if issues:
        return None, issues
    return rule, []


def _rule_rows(value: Any) -> list[Any]:
    """Accept a rule list or an id-keyed rule object map."""
    if isinstance(value, list):
        return value
    if isinstance(value, Mapping):
        return [
            {**item, "id": item.get("id") or str(key)}
            for key, item in value.items() if isinstance(item, Mapping)
        ]
    return []


def compile_rule_categories(
    categories: Mapping[str, Any], *, layer: str = "personal",
) -> tuple[dict[str, list[ModelRule]], list[ModelConfigIssue]]:
    """Compile rules grouped by category; malformed rows are skipped with issues."""
    compiled: dict[str, list[ModelRule]] = {}
    issues: list[ModelConfigIssue] = []
    for category in _RULE_CATEGORIES:
        rows = categories.get(category)
        if rows is None:
            continue
        if not isinstance(rows, (list, Mapping)):
            issues.append(ModelConfigIssue("invalid-rule", f"{category} must be a list"))
            continue
        for raw in _rule_rows(rows):
            rule, rule_issues = compile_rule(raw, category=category, layer=layer)
            if rule is not None:
                compiled.setdefault(category, []).append(rule)
            issues.extend(rule_issues)
    return compiled, issues


_BUILTIN_COMPILED_CACHE: dict[str, list[ModelRule]] | None = None


def _compiled_builtin_rules() -> dict[str, list[ModelRule]]:
    """Compile :data:`BUILTIN_MODEL_RULES` once (they are static and trusted)."""
    global _BUILTIN_COMPILED_CACHE
    if _BUILTIN_COMPILED_CACHE is None:
        compiled, _issues = compile_rule_categories(BUILTIN_MODEL_RULES, layer="builtin")
        _BUILTIN_COMPILED_CACHE = compiled
    return _BUILTIN_COMPILED_CACHE


def personal_rule_categories(settings: Mapping[str, Any] | None) -> dict[str, Any]:
    """Extract user-editable rules from ``user-settings.json``.

    Accepted shapes::

        {"model_config_rules": {"personalProviderModelRules": [...]}}
        {"model_config_rules": {"rules": [...]}}       # all treated as personal
        {"model_config_rules": [...]}                  # shorthand list
    """
    if not isinstance(settings, Mapping):
        return {}
    raw = settings.get("model_config_rules")
    if isinstance(raw, list):
        return {"personalProviderModelRules": raw}
    if not isinstance(raw, Mapping):
        return {}
    categories: dict[str, Any] = {}
    for category in _RULE_CATEGORIES:
        rows = raw.get(category)
        if isinstance(rows, list):
            categories[category] = rows
    if isinstance(raw.get("rules"), list):
        categories["personalProviderModelRules"] = raw["rules"]
    return categories


def _template_for(provider: str) -> str:
    try:
        from atlas.models.providers.registry import profile_for_catalog_id

        profile = profile_for_catalog_id(provider)
        return profile.id if profile is not None else "custom"
    except Exception:
        return "custom"


def resolve_model_config(
    provider: str,
    model: str,
    *,
    api_mode: str = "",
    base_url: str = "",
    template: str | None = None,
    settings: Mapping[str, Any] | None = None,
    rules: Mapping[str, list[ModelRule]] | None = None,
    base: ModelProperties | None = None,
) -> ResolvedModelConfig:
    """Resolve the effective model properties for one provider/model route.

    Personal rules from *settings* are merged over the built-in rule set.
    """
    provider_id = str(provider or "").strip()
    model_id = str(model or "").strip()
    template_id = str(template or _template_for(provider_id))
    categories: dict[str, list[ModelRule]] = {
        category: list(rows) for category, rows in _compiled_builtin_rules().items()
    }
    issues: list[ModelConfigIssue] = []
    if rules:
        for category, rows in rules.items():
            categories.setdefault(category, []).extend(rows)
    personal = personal_rule_categories(settings)
    if personal:
        compiled, personal_issues = compile_rule_categories(personal, layer="personal")
        issues.extend(personal_issues)
        for category, rows in compiled.items():
            categories.setdefault(category, []).extend(rows)

    properties = (base or ModelProperties()).copy()
    applied: list[str] = []
    for category in _RULE_CATEGORIES:
        for rule in categories.get(category, ()):
            if not rule.matches(
                provider=provider_id, model=model_id, api_mode=str(api_mode or ""),
                base_url=str(base_url or ""), template=template_id,
            ):
                continue
            if rule.clear:
                properties = properties.clear(rule.clear)
            properties = properties.merge(rule.properties)
            applied.append(rule.id)
    return ResolvedModelConfig(
        provider=provider_id, model=model_id, properties=properties,
        applied_rules=applied, issues=issues,
    )


def validate_rule_document(document: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Validate a full user rule document before saving; returns stored payload and issues."""
    if isinstance(document, list):
        document = {"rules": document}
    if not isinstance(document, Mapping):
        return {}, [ModelConfigIssue("invalid-document", "model config rules must be an object").to_dict()]
    normalized: dict[str, Any] = {"version": 1}
    all_issues: list[ModelConfigIssue] = []
    for category in _RULE_CATEGORIES:
        rows = document.get(category)
        if rows is None:
            continue
        if not isinstance(rows, list):
            all_issues.append(ModelConfigIssue("invalid-rule", f"{category} must be a list"))
            continue
        normalized_rows: list[dict[str, Any]] = []
        for raw in rows:
            rule, issues = compile_rule(raw, category=category, layer="personal")
            all_issues.extend(issues)
            if rule is not None and isinstance(raw, Mapping):
                normalized_rows.append(dict(raw))
        normalized[category] = normalized_rows
    rules = document.get("rules")
    if rules is not None:
        if not isinstance(rules, list):
            all_issues.append(ModelConfigIssue("invalid-rule", "rules must be a list"))
        else:
            normalized_rows = []
            for raw in rules:
                rule, issues = compile_rule(raw, category="personalProviderModelRules", layer="personal")
                all_issues.extend(issues)
                if rule is not None and isinstance(raw, Mapping):
                    normalized_rows.append(dict(raw))
            normalized["rules"] = normalized_rows
    return normalized, [issue.to_dict() for issue in all_issues if issue.severity == "error"]


def reasoning_option_patch(config: ResolvedModelConfig, level: str | None) -> tuple[dict[str, Any], list[str]]:
    """Map a reasoning level through ``optionSpecs.reasoningLevel``.

    Returns ``(request_patch, issues)``. A level outside the declared vocabulary
    is rejected with a ``reasoning-level-not-supported`` issue; an unknown level
    with no declared vocabulary returns an empty patch.
    """
    if not level:
        return {}, []
    spec = config.properties.option_specs.get("reasoningLevel") or {}
    values = [str(item) for item in (spec.get("values") or [])]
    normalized = str(level).strip().lower()
    if values and normalized not in values:
        return {}, [f"reasoning-level-not-supported: {normalized} not in {values}"]
    option_map = spec.get("map")
    if not option_map:
        return {}, []
    from atlas.models.option_map import apply_option_map

    try:
        patch = apply_option_map(option_map, {"reasoningLevel": normalized, "maxOutputTokens": config.properties.max_output_tokens})
    except OptionMapError as exc:
        return {}, [f"invalid-option-map: {exc}"]
    return patch, []


__all__ = [
    "BUILTIN_MODEL_RULES",
    "INPUT_FORMATS",
    "ModelConfigIssue",
    "ModelProperties",
    "ModelRule",
    "OUTPUT_FORMATS",
    "ResolvedModelConfig",
    "compile_rule",
    "compile_rule_categories",
    "normalize_properties",
    "personal_rule_categories",
    "reasoning_option_patch",
    "resolve_model_config",
    "validate_rule_document",
]
