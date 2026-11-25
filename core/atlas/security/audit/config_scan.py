"""Local configuration posture checks feeding the audit's findings list.

These checks are about *this machine's* configuration, not about packages: an
inline API key in a TOML file, a server bound to a world-reachable address, a CA
bundle path that no longer exists, an unreadable settings file. Evidence strings
never include the secret value itself — only the key that holds it — because the
report is printed, logged, and written to disk.

The finding identifiers and severities are the ones the shipped CLI already
renders and gates its exit code on (``high``/``error``/``medium``), so this module
is a straight port of the original behaviour with no new verdicts.
"""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Any

__all__ = ["CONFIG_PATHS", "SETTINGS_RELATIVE", "scan_config"]

#: Config files scanned, relative to the repository root.
CONFIG_PATHS: tuple[str, ...] = ("config/atlas.toml", "config/atlas.example.toml")
#: Local user settings, relative to the repository root.
SETTINGS_RELATIVE = "data/user-settings.json"
#: Keys whose presence as a non-empty string means an inline plaintext secret.
_SECRET_KEYS: tuple[str, ...] = ("models.gateway.api_key", "gateway.api_key")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def _at(mapping: Any, dotted: str) -> Any:
    """Walk ``dotted`` through nested mappings; ``None`` when a step is missing."""
    value = mapping
    for part in dotted.split("."):
        value = value.get(part) if isinstance(value, dict) else None
    return value


def _scan_config_file(path: Path, relative: str) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        findings.append(
            {
                "id": "ATLAS-CONFIG-PARSE",
                "severity": "error",
                "file": relative,
                "evidence": f"TOML 无法解析：{type(exc).__name__}",
                "recommendation": "修复配置语法后重跑审计。",
            }
        )
        return findings
    for key in _SECRET_KEYS:
        value = _at(data, key)
        if isinstance(value, str) and value.strip():
            findings.append(
                {
                    "id": "ATLAS-CONFIG-PLAINTEXT-SECRET",
                    "severity": "high",
                    "file": relative,
                    "evidence": f"{key} 存在非空内联密钥（值已隐藏）",
                    "recommendation": "清除配置文件中的密钥，将其存入本机凭据库或环境变量。",
                }
            )
    host = str(_at(data, "server.host") or "").strip().lower()
    if host and host not in _LOOPBACK_HOSTS:
        findings.append(
            {
                "id": "ATLAS-CONFIG-NONLOOPBACK-BIND",
                "severity": "medium",
                "file": relative,
                "evidence": f"server.host 配置为 {host}",
                "recommendation": "确认监听地址只暴露在可信网络；无需远程访问时绑定 127.0.0.1。",
            }
        )
    return findings


def _scan_settings(path: Path, relative: str) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
        network = settings.get("model_network", {}) if isinstance(settings, dict) else {}
        ca_path = network.get("ca_bundle_path") if isinstance(network, dict) else None
        wants_ca = isinstance(ca_path, str) and ca_path.strip()
        if wants_ca and not Path(ca_path).expanduser().is_file():
            return [
                {
                    "id": "ATLAS-CONFIG-CA-MISSING",
                    "severity": "medium",
                    "file": relative,
                    "evidence": "model_network.ca_bundle_path 指向不存在的文件",
                    "recommendation": "修复 CA 路径或清除自定义 CA 配置。",
                }
            ]
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return [
            {
                "id": "ATLAS-SETTINGS-PARSE",
                "severity": "medium",
                "file": relative,
                "evidence": "本机设置文件不可读或 JSON 无效",
                "recommendation": "备份后修复本机设置 JSON。",
            }
        ]
    return []


def scan_config(root: Path) -> list[dict[str, Any]]:
    """Configuration findings for ``root``, in the shipped report's shape."""
    root = Path(root)
    findings: list[dict[str, Any]] = []
    for relative in CONFIG_PATHS:
        path = root / relative
        if path.is_file():
            findings.extend(_scan_config_file(path, relative))
    findings.extend(_scan_settings(root / SETTINGS_RELATIVE, SETTINGS_RELATIVE))
    return findings
