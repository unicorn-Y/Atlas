"""MCP elicitation: structured forms for server-requested user input.

An MCP server can ask the client for a small flat set of typed values through
``elicitation/create``. The server never receives raw UI state: this module
parses the server's ``requestedSchema`` into fields, validates the answered
values against the declared kinds/constraints, and returns an explicit
accept/decline/cancel action. Secret fields are marked so a UI can mask them,
and error messages name the field but never echo its value.
"""

from __future__ import annotations

import asyncio
import math
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

import structlog

log = structlog.get_logger()

__all__ = [
    "ELICITATION_FIELD_KINDS",
    "ElicitationBridge",
    "ElicitationError",
    "ElicitationField",
    "ElicitationResult",
    "ElicitationSchema",
    "parse_elicitation_schema",
    "validate_elicitation_response",
]

#: Field kinds this module can render and validate. MCP's "array" form input is
#: intentionally out of scope: elicitation is a flat, simple form.
ELICITATION_FIELD_KINDS = ("string", "integer", "number", "boolean", "enum")


class ElicitationError(ValueError):
    """The server's elicitation schema or the UI's answer is invalid."""


@dataclass(frozen=True, slots=True)
class ElicitationField:
    """One flat form field derived from the server's requested schema."""

    name: str
    kind: str
    title: str = ""
    description: str = ""
    required: bool = False
    default: Any = None
    choices: tuple[str, ...] | None = None
    minimum: float | None = None
    maximum: float | None = None
    pattern: str | None = None
    secret: bool = False


@dataclass(frozen=True, slots=True)
class ElicitationSchema:
    """A parsed ``elicitation/create`` request, with the raw schema retained."""

    message: str
    title: str
    fields: list[ElicitationField]
    requested_schema: dict[str, Any]


@dataclass(frozen=True, slots=True)
class ElicitationResult:
    """The action to send back to the server, plus validated content on accept."""

    action: Literal["accept", "decline", "cancel"]
    content: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.action not in ("accept", "decline", "cancel"):
            raise ValueError(f"unknown elicitation action: {self.action!r}")


def _enum_choices(name: str, raw: Any, label: str) -> tuple[str, ...]:
    if not isinstance(raw, list) or not raw:
        raise ElicitationError(f"elicitation field {name!r} has an empty {label} list")
    choices: list[str] = []
    for value in raw:
        if isinstance(value, (Mapping, list, tuple, set)):
            raise ElicitationError(f"elicitation field {name!r} has a non-scalar {label} value")
        choices.append(str(value))
    return tuple(choices)


def _field_kind(name: str, spec: Mapping[str, Any]) -> tuple[str, tuple[str, ...] | None]:
    if "enum" in spec:
        return "enum", _enum_choices(name, spec.get("enum"), "enum")
    if "oneOf" in spec:
        one_of = spec.get("oneOf")
        if not isinstance(one_of, list) or not one_of:
            raise ElicitationError(f"elicitation field {name!r} has an empty oneOf enum")
        constants: list[str] = []
        for item in one_of:
            if not isinstance(item, Mapping) or "const" not in item:
                raise ElicitationError(
                    f"elicitation field {name!r} has a oneOf entry without a const value"
                )
            constants.append(str(item["const"]))
        return "enum", tuple(constants)
    kind = spec.get("type")
    if not isinstance(kind, str) or kind not in ("string", "integer", "number", "boolean"):
        raise ElicitationError(
            f"elicitation field {name!r} has unsupported type {kind!r}"
        )
    return kind, None


def _number_constraint(name: str, spec: Mapping[str, Any], key: str) -> float | None:
    if key not in spec or spec[key] is None:
        return None
    value = spec[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ElicitationError(f"elicitation field {name!r} has a non-numeric {key}")
    number = float(value)
    if not math.isfinite(number):
        raise ElicitationError(f"elicitation field {name!r} has a non-finite {key}")
    return number


def parse_elicitation_schema(params: Mapping[str, Any]) -> ElicitationSchema:
    """Parse an MCP ``elicitation/create`` request into typed fields."""
    if not isinstance(params, Mapping):
        raise ElicitationError("elicitation params must be an object")
    message = params.get("message")
    if not isinstance(message, str):
        raise ElicitationError("elicitation params require a string message")
    raw = params.get("requestedSchema", params.get("requested_schema"))
    if not isinstance(raw, Mapping):
        raise ElicitationError("elicitation requestedSchema must be an object")
    if raw.get("type") != "object":
        raise ElicitationError("elicitation requestedSchema must have type 'object'")
    properties = raw.get("properties", {})
    if not isinstance(properties, Mapping):
        raise ElicitationError("elicitation requestedSchema properties must be an object")
    required_raw = raw.get("required", [])
    if not isinstance(required_raw, list) or not all(
        isinstance(name, str) for name in required_raw
    ):
        raise ElicitationError("elicitation requestedSchema required must be a string array")
    for name in required_raw:
        if name not in properties:
            raise ElicitationError(f"elicitation required lists unknown field {name!r}")
    title = raw.get("title")
    title = title if isinstance(title, str) else ""
    required = set(required_raw)
    fields: list[ElicitationField] = []
    for raw_name, raw_spec in properties.items():
        if not isinstance(raw_name, str) or not raw_name:
            raise ElicitationError("elicitation field names must be non-empty strings")
        if not isinstance(raw_spec, Mapping):
            raise ElicitationError(f"elicitation field {raw_name!r} schema is not an object")
        kind, choices = _field_kind(raw_name, raw_spec)
        minimum = _number_constraint(raw_name, raw_spec, "minimum")
        maximum = _number_constraint(raw_name, raw_spec, "maximum")
        if minimum is not None and maximum is not None and minimum > maximum:
            raise ElicitationError(f"elicitation field {raw_name!r} has minimum > maximum")
        pattern = raw_spec.get("pattern")
        if pattern is not None:
            if not isinstance(pattern, str):
                raise ElicitationError(f"elicitation field {raw_name!r} has a non-string pattern")
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ElicitationError(
                    f"elicitation field {raw_name!r} has an invalid pattern"
                ) from exc
        field_title = raw_spec.get("title")
        description = raw_spec.get("description")
        fields.append(
            ElicitationField(
                name=raw_name,
                kind=kind,
                title=field_title if isinstance(field_title, str) else "",
                description=description if isinstance(description, str) else "",
                required=raw_name in required,
                default=raw_spec.get("default"),
                choices=choices,
                minimum=minimum,
                maximum=maximum,
                pattern=pattern,
                secret=raw_spec.get("format") == "password",
            )
        )
    return ElicitationSchema(
        message=message,
        title=title,
        fields=fields,
        requested_schema=dict(raw),
    )


def _clean_value(form_field: ElicitationField, value: Any) -> Any:
    name = form_field.name
    kind = form_field.kind
    if kind == "string":
        if not isinstance(value, str):
            raise ElicitationError(f"elicitation field {name!r} must be a string")
        if form_field.pattern is not None and re.search(form_field.pattern, value) is None:
            raise ElicitationError(
                f"elicitation field {name!r} does not match the required pattern"
            )
        return value
    if kind == "boolean":
        if not isinstance(value, bool):
            raise ElicitationError(f"elicitation field {name!r} must be a boolean")
        return value
    if kind == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ElicitationError(f"elicitation field {name!r} must be an integer")
        return _range_checked(form_field, value)
    if kind == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ElicitationError(f"elicitation field {name!r} must be a number")
        if not math.isfinite(float(value)):
            raise ElicitationError(f"elicitation field {name!r} must be a finite number")
        return _range_checked(form_field, value)
    if kind == "enum":
        if isinstance(value, (Mapping, list, tuple, set)):
            raise ElicitationError(f"elicitation field {name!r} must be a scalar choice")
        text = str(value)
        if text not in (form_field.choices or ()):
            raise ElicitationError(f"elicitation field {name!r} is not an allowed choice")
        return text
    raise ElicitationError(f"elicitation field {name!r} has unsupported kind {kind!r}")


def _range_checked(form_field: ElicitationField, value: int | float) -> int | float:
    if form_field.minimum is not None and value < form_field.minimum:
        raise ElicitationError(
            f"elicitation field {form_field.name!r} is below the minimum"
        )
    if form_field.maximum is not None and value > form_field.maximum:
        raise ElicitationError(
            f"elicitation field {form_field.name!r} is above the maximum"
        )
    return value


def validate_elicitation_response(
    schema: ElicitationSchema, values: Mapping[str, Any]
) -> dict[str, Any]:
    """Validate an answered form and return a cleaned content mapping.

    Unknown keys and missing required fields are rejected; optional fields that
    are absent are simply omitted. Error text never contains an answered value.
    """
    if not isinstance(values, Mapping):
        raise ElicitationError("elicitation response must be an object")
    known = {form_field.name: form_field for form_field in schema.fields}
    for name in values:
        if name not in known:
            raise ElicitationError(f"elicitation response has unknown field {str(name)[:64]!r}")
    cleaned: dict[str, Any] = {}
    for name, form_field in known.items():
        if name not in values or values[name] is None:
            if form_field.required:
                raise ElicitationError(f"elicitation field {name!r} is required")
            continue
        cleaned[name] = _clean_value(form_field, values[name])
    return cleaned


class _UiCallbackError(Exception):
    """Internal marker: the UI callback raised something other than TimeoutError."""

    def __init__(self, error_type: str) -> None:
        super().__init__(error_type)
        self.error_type = error_type


class ElicitationBridge:
    """Fail-closed bridge between an MCP elicitation request and a UI callback."""

    def __init__(
        self,
        *,
        request_ui: Callable[[ElicitationSchema], Awaitable[Mapping[str, Any] | None]],
        timeout: float = 300.0,
    ) -> None:
        if not callable(request_ui):
            raise ValueError(
                "ElicitationBridge requires a request_ui callback; refusing to auto-accept"
            )
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or timeout <= 0:
            raise ValueError("ElicitationBridge timeout must be a positive number")
        self._request_ui = request_ui
        self.timeout = float(timeout)

    async def elicit(self, params: Mapping[str, Any]) -> ElicitationResult:
        """Turn one elicitation request into accept/decline/cancel."""
        schema = parse_elicitation_schema(params)
        try:
            answer = await self._ask_ui(schema)
        except TimeoutError:
            log.info("mcp.elicitation_timed_out")
            return ElicitationResult("cancel")
        except _UiCallbackError as exc:
            # Never log or return UI-provided content; the type is enough to debug.
            log.warning("mcp.elicitation_ui_failed", error=exc.error_type)
            return ElicitationResult("cancel")
        if answer is None:
            return ElicitationResult("decline")
        if not isinstance(answer, Mapping):
            log.warning("mcp.elicitation_ui_returned_non_object")
            return ElicitationResult("cancel")
        return ElicitationResult("accept", validate_elicitation_response(schema, answer))

    async def _ask_ui(self, schema: ElicitationSchema) -> Mapping[str, Any] | None:
        try:
            return await asyncio.wait_for(self._request_ui(schema), timeout=self.timeout)
        except TimeoutError:
            raise
        except Exception as exc:  # noqa: BLE001 - re-raised as the internal marker
            raise _UiCallbackError(type(exc).__name__) from exc
