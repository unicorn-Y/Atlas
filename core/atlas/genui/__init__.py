"""Generative UI (``::visualize``) runtime for Atlas conversations."""

from .assets import (
    VisualizeAssetError,
    asset_manifest,
    assets_available,
    build_standalone_export,
    localize_vendor_scripts,
)
from .contract import (
    GEN_UI_CONTEXT_MAX_BYTES,
    GEN_UI_HTML_MAX_BYTES,
    GEN_UI_INLINE_DEFAULT_HEIGHT,
    GEN_UI_INLINE_MAX_HEIGHT,
    GEN_UI_STATE_MAX_BYTES,
    GEN_UI_STATE_MAX_ENTRIES,
    GenUiDocument,
    GenUiError,
    GenUiNotFoundError,
    GenUiPathError,
    GenUiReference,
    GenUiTooLargeError,
    validate_reference_payload,
)
from .documents import (
    assert_html_fragment,
    build_export_document,
    build_sandbox_document,
    export_filename,
    resolve_gen_ui_document,
)
from .references import (
    GenUiPart,
    collect_gen_ui_references,
    has_gen_ui_reference,
    project_gen_ui_references,
    project_to_dicts,
    strip_gen_ui_references,
)
from .runtime import GenUiRuntime, build_gen_ui_model_context, get_gen_ui_runtime
from .state import GenUiStateStore, validate_widget_state

__all__ = [
    "VisualizeAssetError",
    "asset_manifest",
    "assets_available",
    "build_standalone_export",
    "localize_vendor_scripts",
    "GEN_UI_CONTEXT_MAX_BYTES",
    "GEN_UI_HTML_MAX_BYTES",
    "GEN_UI_INLINE_DEFAULT_HEIGHT",
    "GEN_UI_INLINE_MAX_HEIGHT",
    "GEN_UI_STATE_MAX_BYTES",
    "GEN_UI_STATE_MAX_ENTRIES",
    "GenUiDocument",
    "GenUiError",
    "GenUiNotFoundError",
    "GenUiPart",
    "GenUiPathError",
    "GenUiReference",
    "GenUiRuntime",
    "GenUiStateStore",
    "GenUiTooLargeError",
    "assert_html_fragment",
    "build_export_document",
    "build_gen_ui_model_context",
    "build_sandbox_document",
    "collect_gen_ui_references",
    "export_filename",
    "get_gen_ui_runtime",
    "has_gen_ui_reference",
    "project_gen_ui_references",
    "project_to_dicts",
    "resolve_gen_ui_document",
    "strip_gen_ui_references",
    "validate_reference_payload",
    "validate_widget_state",
]
