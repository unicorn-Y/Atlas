"""Layered provider registry (provider-registry / CO6-F025).

ZCode resolves providers from three config layers — built-in catalog,
account connections and personal rules — and exposes a revisioned snapshot in
which every provider/model carries ``issues``, ``executable`` and
``selectable`` flags plus a ``validateSelection`` check.

Atlas has a flat catalog plus per-provider key slots.  This module adds the
resolution layer without moving credentials: the snapshot is derived from the
existing catalog, :class:`~atlas.models.ModelManager` model rows and the
provider configuration already stored in ``user-settings.json``.

Personal rules are read from::

    {
      "provider_config_rules": {
        "templateRules": [
          {"id": "corp", "template": "custom", "label": "Corp gateway",
           "api_mode": "anthropic_messages", "default_base_url": "https://..."}
        ],
        "providerRules": [
          {"id": "deepseek-cn", "provider": "deepseek",
           "base_url": "https://api.deepseek.com/v1", "enabled": true}
        ],
        "builtinModelIds": ["..."],
        "personalModelIds": ["..."],
        "modelOrder": ["..."]
      },
      "provider_accounts": {
        "anthropic": {"connected": true, "entitlement": "active", "current": true}
      }
    }
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping


@dataclass
class RegistryIssue:
    code: str
    message: str
    severity: str = "error"
    field: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload = {"code": self.code, "message": self.message, "severity": self.severity}
        if self.field:
            payload["field"] = self.field
        return payload


@dataclass
class ResolvedModel:
    id: str
    name: str
    provider_id: str
    executable: bool
    selectable: bool
    capabilities: dict[str, Any] = field(default_factory=dict)
    reasoning_efforts: list[str] = field(default_factory=list)
    issues: list[RegistryIssue] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "provider_id": self.provider_id,
            "executable": self.executable,
            "selectable": self.selectable,
            "capabilities": self.capabilities,
            "reasoning_efforts": list(self.reasoning_efforts),
            "issues": [issue.to_dict() for issue in self.issues],
        }


@dataclass
class ResolvedProvider:
    id: str
    label: str
    api_mode: str
    base_url: str
    template: str
    layers: list[str]
    configured: bool
    key_count: int
    executable: bool
    selectable: bool
    account: dict[str, Any] = field(default_factory=dict)
    issues: list[RegistryIssue] = field(default_factory=list)
    models: list[ResolvedModel] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "api_mode": self.api_mode,
            "base_url": self.base_url,
            "template": self.template,
            "layers": list(self.layers),
            "configured": self.configured,
            "key_count": self.key_count,
            "executable": self.executable,
            "selectable": self.selectable,
            "account": dict(self.account),
            "issues": [issue.to_dict() for issue in self.issues],
            "models": [model.to_dict() for model in self.models],
        }


@dataclass
class RegistrySnapshot:
    revision: str
    generated_at: str
    providers: list[ResolvedProvider]

    def provider(self, provider_id: str) -> ResolvedProvider | None:
        candidate = str(provider_id or "").strip().casefold()
        return next((item for item in self.providers if item.id.casefold() == candidate), None)

    def to_dict(self) -> dict[str, Any]:
        return {
            "revision": self.revision,
            "generated_at": self.generated_at,
            "providers": [provider.to_dict() for provider in self.providers],
            "stats": {
                "providers": len(self.providers),
                "executable": sum(1 for provider in self.providers if provider.executable),
                "models": sum(len(provider.models) for provider in self.providers),
            },
        }


_LOCAL_PROVIDERS = frozenset({"ollama", "lmstudio"})
_SUPPORTED_API_MODES = frozenset({
    "openai", "chat_completions", "anthropic_messages", "codex_responses",
    "bedrock_converse", "gemini_native", "generate_content",
})
_INACTIVE_ENTITLEMENTS = frozenset({"expired", "inactive", "suspended", "past_due", "disabled"})


def _catalog_provider_id(value: str) -> str:
    try:
        from atlas.models.catalog import resolve_catalog_id

        return resolve_catalog_id(value) or str(value or "").strip()
    except Exception:
        return str(value or "").strip()


def _template_for(provider_id: str) -> str:
    try:
        from atlas.models.providers.registry import profile_for_catalog_id

        profile = profile_for_catalog_id(provider_id)
        return profile.id if profile is not None else "custom"
    except Exception:
        return "custom"


def _matches(rule: Mapping[str, Any], provider_id: str) -> bool:
    exact = str(rule.get("provider") or "").strip()
    pattern = str(rule.get("providerMatch") or "").strip()
    provider_ids = rule.get("providerIds")
    if isinstance(provider_ids, list) and provider_ids:
        if provider_id not in {str(item) for item in provider_ids}:
            return False
    if exact and exact.casefold() != provider_id.casefold():
        return False
    if pattern:
        try:
            return re.search(pattern, provider_id) is not None
        except re.error:
            return False
    return True


def _personal_rules(settings: Mapping[str, Any] | None) -> Mapping[str, Any]:
    if not isinstance(settings, Mapping):
        return {}
    raw = settings.get("provider_config_rules")
    return raw if isinstance(raw, Mapping) else {}


def _account_states(settings: Mapping[str, Any] | None) -> Mapping[str, Any]:
    if not isinstance(settings, Mapping):
        return {}
    raw = settings.get("provider_accounts")
    return raw if isinstance(raw, Mapping) else {}


def _provider_models(
    models: Iterable[Mapping[str, Any]], provider_id: str,
) -> list[Mapping[str, Any]]:
    rows: list[Mapping[str, Any]] = []
    for model in models:
        if not isinstance(model, Mapping):
            continue
        raw_provider = str(model.get("atlas_provider") or model.get("provider") or "")
        resolved = _catalog_provider_id(raw_provider)
        if resolved == provider_id or raw_provider.casefold() == provider_id.casefold():
            rows.append(model)
    return rows


def _ordered_models(
    models: list[Mapping[str, Any]], rules: Mapping[str, Any],
) -> list[Mapping[str, Any]]:
    order_raw = rules.get("modelOrder")
    order = [str(item) for item in order_raw] if isinstance(order_raw, list) else []
    rank = {model_id: index for index, model_id in enumerate(order)}
    personal = {str(item) for item in rules.get("personalModelIds", []) if str(item)}
    builtin = {str(item) for item in rules.get("builtinModelIds", []) if str(item)}

    def sort_key(model: Mapping[str, Any]) -> tuple[int, int, int, str]:
        model_id = str(model.get("id") or "")
        return (
            0 if model_id in personal else 1,
            0 if model_id in builtin else 1,
            rank.get(model_id, len(rank)),
            model_id,
        )

    return sorted(models, key=sort_key)


def _model_entry(
    model: Mapping[str, Any], provider: ResolvedProvider,
) -> ResolvedModel:
    model_id = str(model.get("id") or "")
    capabilities = model.get("capabilities")
    caps = dict(capabilities) if isinstance(capabilities, Mapping) else {}
    efforts_raw = model.get("reasoning_efforts")
    efforts = [str(item) for item in efforts_raw] if isinstance(efforts_raw, list) else []
    issues: list[RegistryIssue] = []
    executable = provider.executable or bool(model.get("base_url"))
    if not executable:
        issues.append(RegistryIssue(
            "missing-credentials",
            f"服务商 {provider.label} 尚未配置可用密钥，模型不可执行。",
            severity="warning",
        ))
    if not model_id:
        issues.append(RegistryIssue("missing-model-id", "模型条目缺少 id。"))
    selectable = executable and not any(issue.severity == "error" for issue in issues)
    return ResolvedModel(
        id=model_id,
        name=str(model.get("name") or model_id),
        provider_id=provider.id,
        executable=executable,
        selectable=selectable,
        capabilities=caps,
        reasoning_efforts=efforts,
        issues=issues,
    )


def _rule_rows(value: Any) -> list[Mapping[str, Any]]:
    """Accept a list of rule objects or an id-keyed object map."""
    if isinstance(value, list):
        return [item for item in value if isinstance(item, Mapping)]
    if isinstance(value, Mapping):
        rows: list[Mapping[str, Any]] = []
        for key, item in value.items():
            if isinstance(item, Mapping):
                rows.append({**item, "id": item.get("id") or str(key)})
        return rows
    return []


def _provider_entry(
    catalog_entry: Mapping[str, Any],
    *,
    provider_config: Mapping[str, Any],
    rules: Mapping[str, Any],
    accounts: Mapping[str, Any],
    models: list[Mapping[str, Any]],
) -> ResolvedProvider:
    provider_id = str(catalog_entry.get("id") or "")
    label = str(catalog_entry.get("label") or provider_id)
    api_mode = str(catalog_entry.get("api_mode") or "openai")
    default_base_url = str(catalog_entry.get("default_base_url") or "")
    template = str(catalog_entry.get("template") or "").strip() or _template_for(provider_id)
    layers = ["builtin"]
    issues: list[RegistryIssue] = []
    disabled = False

    # Template overlay (user-defined provider family defaults).
    for rule in _rule_rows(rules.get("templateRules")):
        if not _matches(rule, provider_id):
            continue
        rule_template = str(rule.get("template") or rule.get("id") or "").strip()
        provider_ids = {str(item) for item in rule.get("providerIds", [])} \
            if isinstance(rule.get("providerIds"), list) else set()
        if rule_template and rule_template != template and provider_id not in provider_ids:
            continue
        label = str(rule.get("label") or label)
        api_mode = str(rule.get("api_mode") or api_mode)
        default_base_url = str(rule.get("default_base_url") or default_base_url)
        if rule_template:
            template = rule_template
        layers.append("template")

    # Personal provider overlay (highest precedence for endpoint fields).
    for rule in _rule_rows(rules.get("providerRules")):
        if not _matches(rule, provider_id):
            continue
        label = str(rule.get("label") or label)
        if rule.get("base_url") is not None:
            default_base_url = str(rule.get("base_url") or "")
        api_mode = str(rule.get("api_mode") or api_mode)
        if rule.get("template"):
            template = str(rule["template"])
        if rule.get("enabled") is False:
            disabled = True
            issues.append(RegistryIssue("provider-disabled", "服务商已被个人规则停用。"))
        layers.append("personal")

    config_base_url = provider_config.get("base_url")
    base_url = str(config_base_url or default_base_url or "").rstrip("/")
    config_api_mode = provider_config.get("api_mode_override")
    if config_api_mode:
        api_mode = str(config_api_mode)
    if api_mode == "auto":
        api_mode = str(catalog_entry.get("api_mode") or "openai")
    if api_mode not in _SUPPORTED_API_MODES:
        issues.append(RegistryIssue("unsupported-api-mode", f"不支持的 API 模式: {api_mode}", field="api_mode"))

    keys = provider_config.get("keys")
    key_count = len(keys) if isinstance(keys, list) else 0
    is_custom = bool(catalog_entry.get("custom")) or provider_id == "custom"
    configured = key_count > 0 or bool(config_base_url) or (is_custom and bool(default_base_url))
    executable = not disabled and (
        key_count > 0 or provider_id in _LOCAL_PROVIDERS
        or (is_custom and bool(config_base_url or default_base_url))
    )
    if not executable and not disabled:
        issues.append(RegistryIssue(
            "missing-credentials", "尚未配置可用密钥，服务商不可执行。", severity="warning",
        ))

    account_raw = accounts.get(provider_id) if isinstance(accounts, Mapping) else None
    account: dict[str, Any] = {"connected": False, "current": False, "entitlement": None}
    if isinstance(account_raw, Mapping):
        account = {
            "connected": bool(account_raw.get("connected")),
            "current": bool(account_raw.get("current")),
            "entitlement": account_raw.get("entitlement"),
            "label": account_raw.get("label"),
        }
        entitlement = str(account.get("entitlement") or "").lower()
        if account["connected"] and entitlement in _INACTIVE_ENTITLEMENTS:
            issues.append(RegistryIssue(
                "account-entitlement-inactive",
                f"账号连接状态为 {account.get('entitlement')}，当前不可选用。",
            ))
        if account["connected"]:
            layers.append("account")

    provider = ResolvedProvider(
        id=provider_id,
        label=label,
        api_mode=api_mode,
        base_url=base_url,
        template=template,
        layers=layers,
        configured=configured,
        key_count=key_count,
        executable=executable,
        selectable=executable and not any(issue.severity == "error" for issue in issues),
        account=account,
        issues=issues,
    )
    provider.models = [
        _model_entry(model, provider) for model in _ordered_models(models, rules)
    ]
    return provider


def build_registry_snapshot(
    catalog_providers: Iterable[Mapping[str, Any]],
    *,
    models: Iterable[Mapping[str, Any]] = (),
    provider_configs: Mapping[str, Mapping[str, Any]] | None = None,
    settings: Mapping[str, Any] | None = None,
) -> RegistrySnapshot:
    """Resolve the catalog + personal rules into a revisioned snapshot."""
    rules = _personal_rules(settings)
    accounts = _account_states(settings)
    configs = provider_configs if isinstance(provider_configs, Mapping) else {}
    model_rows = [model for model in models if isinstance(model, Mapping)]
    providers: list[ResolvedProvider] = []
    for catalog_entry in catalog_providers:
        if not isinstance(catalog_entry, Mapping) or not catalog_entry.get("id"):
            continue
        provider_id = str(catalog_entry["id"])
        provider_config = configs.get(provider_id)
        if not isinstance(provider_config, Mapping):
            provider_config = {}
        providers.append(_provider_entry(
            catalog_entry,
            provider_config=provider_config,
            rules=rules,
            accounts=accounts,
            models=_provider_models(model_rows, provider_id),
        ))

    revision_payload = {
        "providers": [provider.to_dict() for provider in providers],
        "rules": rules,
        "accounts": accounts,
    }
    digest = hashlib.sha256(
        json.dumps(revision_payload, sort_keys=True, default=str, ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:16]
    return RegistrySnapshot(
        revision=digest,
        generated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        providers=providers,
    )


def validate_selection(
    snapshot: RegistrySnapshot,
    *,
    provider_id: str,
    model_id: str,
    reasoning_level: str | None = None,
) -> dict[str, Any]:
    """Validate one provider+model(+reasoning level) selection without network I/O."""
    issues: list[RegistryIssue] = []
    if reasoning_level is not None and str(reasoning_level).strip().lower() in {
        "off", "none", "disabled", "false", "0",
    }:
        reasoning_level = None
    provider = snapshot.provider(provider_id)
    model: ResolvedModel | None = None
    if provider is None:
        issues.append(RegistryIssue("unknown-provider", f"未知服务商: {provider_id}", field="provider_id"))
    else:
        model = next((item for item in provider.models if item.id == str(model_id or "")), None)
        if model is None:
            issues.append(RegistryIssue("unknown-model", f"服务商 {provider.label} 下没有模型: {model_id}", field="model_id"))
        elif not provider.selectable:
            issues.append(RegistryIssue("provider-not-selectable", f"服务商 {provider.label} 当前不可选用。", field="provider_id"))
        elif not model.selectable:
            issues.append(RegistryIssue("model-not-selectable", f"模型 {model_id} 当前不可选用。", field="model_id"))
        if reasoning_level is not None and model is not None:
            level = str(reasoning_level).strip().lower()
            if level:
                capabilities = model.capabilities
                declared_flag = capabilities.get("supports_reasoning") if isinstance(capabilities, Mapping) else None
                efforts = model.reasoning_efforts
                if declared_flag is False:
                    issues.append(RegistryIssue(
                        "reasoning-level-not-supported",
                        f"模型 {model_id} 明确不支持推理，不能指定思考档 {level}。",
                        field="reasoning_level",
                    ))
                elif declared_flag is not True and not efforts:
                    issues.append(RegistryIssue(
                        "reasoning-level-missing",
                        f"模型 {model_id} 未声明推理能力，不能指定思考档 {level}。",
                        field="reasoning_level",
                    ))
                elif efforts and level not in efforts:
                    issues.append(RegistryIssue(
                        "reasoning-level-not-supported",
                        f"模型 {model_id} 不支持思考档 {level}；可选: {', '.join(efforts)}。",
                        field="reasoning_level",
                    ))
    return {
        "valid": not any(issue.severity == "error" for issue in issues),
        "provider_id": provider_id,
        "model_id": model_id,
        "reasoning_level": reasoning_level,
        "issues": [issue.to_dict() for issue in issues],
    }


#: Provider-level error issues that make a selection unsafe even though the
#: provider row itself may still be toggled in the settings UI.
_HARD_PROVIDER_ISSUE_CODES = frozenset({
    "provider-disabled",
    "unsupported-api-mode",
    "account-entitlement-inactive",
})


def selection_blockers(
    snapshot: RegistrySnapshot,
    *,
    provider_id: str,
    model_id: str,
    reasoning_level: str | None = None,
) -> list[dict[str, Any]]:
    """Hard errors that must reject a model selection.

    Missing credentials and unknown reasoning metadata stay non-blocking: the
    settings surface must allow selecting an entry before its key is entered,
    while a disabled provider or an unsupported API wire is a real error.
    """
    validation = validate_selection(
        snapshot, provider_id=provider_id, model_id=model_id,
        reasoning_level=(
            None if str(reasoning_level or "").strip().lower()
            in {"off", "none", "disabled", "false", "0"}
            else reasoning_level
        ),
    )
    provider = snapshot.provider(provider_id)
    blockers: list[dict[str, Any]] = []
    for issue in validation["issues"]:
        code = str(issue.get("code") or "")
        if code == "provider-not-selectable":
            if provider is not None:
                blockers.extend(
                    item.to_dict() for item in provider.issues
                    if item.severity == "error" and item.code in _HARD_PROVIDER_ISSUE_CODES
                )
            continue
        if code == "model-not-selectable":
            # Only model-level hard errors block; missing credentials do not.
            continue
        if code == "reasoning-level-missing":
            continue
        if issue.get("severity") == "error":
            blockers.append(issue)
    return blockers


__all__ = [
    "RegistryIssue",
    "RegistrySnapshot",
    "ResolvedModel",
    "ResolvedProvider",
    "build_registry_snapshot",
    "selection_blockers",
    "validate_selection",
]
