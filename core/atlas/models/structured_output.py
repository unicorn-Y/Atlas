"""Structured-output request shaping (model-reasoning / supportsJsonSchemaOutput).

Atlas only used ``response_format``/``response_schema`` for auxiliary calls
(``aux_executor``).  This module provides the pure decision logic for main-turn
structured output:

* ``json_schema`` when the model explicitly advertises JSON-schema output;
* ``json_object`` as the conservative fallback when support is unknown;
* no ``response_format`` (with an issue) when the model explicitly says it
  cannot produce structured output.

It also accepts the ZCode-style ``responseJsonSchema`` alias so callers do not
need to agree on one spelling.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping


@dataclass
class StructuredOutputDecision:
    supported: bool
    mode: str = "none"
    kwargs: dict[str, Any] = field(default_factory=dict)
    issues: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "supported": self.supported,
            "mode": self.mode,
            "kwargs": self.kwargs,
            "issues": self.issues,
        }


def build_response_format(
    schema: Mapping[str, Any] | None,
    *,
    name: str = "atlas_response",
    strict: bool = True,
) -> dict[str, Any]:
    """Build an OpenAI-compatible ``response_format`` object."""
    if schema is not None:
        if not isinstance(schema, Mapping):
            raise ValueError("response schema must be an object")
        return {
            "type": "json_schema",
            "json_schema": {
                "name": str(name or "atlas_response"),
                "schema": dict(schema),
                "strict": bool(strict),
            },
        }
    return {"type": "json_object"}


def resolve_structured_output(
    capabilities: Mapping[str, Any] | None,
    schema: Mapping[str, Any] | None = None,
    *,
    response_json_schema: Mapping[str, Any] | None = None,
    mode: str = "auto",
    name: str = "atlas_response",
    strict: bool = True,
) -> StructuredOutputDecision:
    """Decide the structured-output kwargs for one model request.

    ``mode`` is ``auto``, ``json_schema``, ``json_object`` or ``none``.
    ``response_json_schema`` is accepted as an alias for ``schema``.
    """
    requested_schema = schema if schema is not None else response_json_schema
    requested_mode = str(mode or "auto").strip().lower()
    if requested_mode not in {"auto", "json_schema", "json_object", "none"}:
        return StructuredOutputDecision(
            supported=False, mode="none",
            issues=[{"code": "invalid-mode", "message": f"未知结构化输出模式: {mode}"}],
        )
    if requested_mode == "none":
        return StructuredOutputDecision(supported=True, mode="none")

    caps = capabilities if isinstance(capabilities, Mapping) else {}
    supports_schema = caps.get("supports_json_schema_output")
    if supports_schema is None:
        supports_schema = caps.get("supports_json_schema")

    if requested_mode == "json_schema" or (requested_mode == "auto" and supports_schema is True):
        if supports_schema is False:
            return StructuredOutputDecision(
                supported=False, mode="none",
                issues=[{
                    "code": "json-schema-not-supported",
                    "message": "该模型未声明支持 JSON Schema 结构化输出。",
                }],
            )
        if requested_schema is None:
            return StructuredOutputDecision(
                supported=False, mode="none",
                issues=[{"code": "missing-schema", "message": "结构化输出缺少 responseJsonSchema。"}],
            )
        try:
            response_format = build_response_format(requested_schema, name=name, strict=strict)
        except ValueError as exc:
            return StructuredOutputDecision(
                supported=False, mode="none",
                issues=[{"code": "invalid-schema", "message": str(exc)}],
            )
        return StructuredOutputDecision(
            supported=True, mode="json_schema",
            kwargs={"response_format": response_format},
        )

    if requested_mode == "json_object":
        if supports_schema is False:
            return StructuredOutputDecision(
                supported=False, mode="none",
                issues=[{
                    "code": "structured-output-not-supported",
                    "message": "该模型未声明支持结构化输出。",
                }],
            )
        return StructuredOutputDecision(
            supported=True, mode="json_object",
            kwargs={"response_format": {"type": "json_object"}},
        )

    # auto + unknown/false support: only ask for a JSON object when the caller
    # supplied a schema; otherwise stay silent.
    if requested_schema is None:
        return StructuredOutputDecision(supported=True, mode="none")
    if supports_schema is False:
        return StructuredOutputDecision(
            supported=False, mode="none",
            issues=[{
                "code": "json-schema-not-supported",
                "message": "该模型未声明支持 JSON Schema 结构化输出；已忽略 responseJsonSchema。",
            }],
        )
    return StructuredOutputDecision(
        supported=True, mode="json_object",
        kwargs={"response_format": {"type": "json_object"}},
        issues=[{
            "code": "json-schema-unverified",
            "message": "模型未声明 JSON Schema 支持，已回退到 json_object 模式。",
            "severity": "warning",
        }],
    )


__all__ = [
    "StructuredOutputDecision",
    "build_response_format",
    "resolve_structured_output",
]
