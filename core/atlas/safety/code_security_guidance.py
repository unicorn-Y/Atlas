"""Pattern-matched security guidance for content written by file tools.

The rule table below is ported pattern data from Anthropic's
``claude-plugins-official`` security-guidance hook (Apache-2.0, see
``THIRD_PARTY_NOTICES.md``); it is rewritten here as Atlas-native data with no
upstream telemetry, env reads or I/O. ``scan_write`` gates rules by file
extension, treats a write over 256 KiB as not worth scanning, and reports each
matching rule at most once. Defaults: warn (append a block to the tool result so
the model self-corrects); ``security_guidance.block`` or
``ATLAS_SECURITY_GUIDANCE_BLOCK=1`` refuses the write instead.
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

#: File-extension gates. Content rules are limited to the languages they are
#: written for so Python call syntax does not fire on JS and prose does not
#: fire at all.
JS_EXTS = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts", ".vue", ".svelte")
PY_EXTS = (".py", ".pyi", ".ipynb")
DOC_EXTS = (".md", ".mdx", ".txt", ".rst", ".json", ".yaml", ".yml")

def _js_only(path: str) -> bool:
    return path.endswith(JS_EXTS)


def _py_only(path: str) -> bool:
    return path.endswith(PY_EXTS)


def _not_docs(path: str) -> bool:
    return not path.endswith(DOC_EXTS)


def _go_only(path: str) -> bool:
    return path.endswith(".go")


_JS_ONLY: Callable[[str], bool] = _js_only
_PY_ONLY: Callable[[str], bool] = _py_only
_NOT_DOCS: Callable[[str], bool] = _not_docs
_GO_ONLY: Callable[[str], bool] = _go_only


def _rule(name: str, reminder: str, **triggers: Any) -> dict[str, Any]:
    """One rule row; only the trigger keys supplied are present."""
    return {"ruleName": name, "reminder": reminder, **triggers}


_UNSAFE_DESERIALIZATION_REMINDER = """⚠️ Loading pickle data (or equivalents: cPickle, cloudpickle,
dill, marshal, shelve, joblib, pandas.read_pickle, numpy with allow_pickle=True) from untrusted
sources allows arbitrary code execution.

For plain data prefer JSON or msgspec. For typed objects prefer a schema-validated decoder
(msgspec.Struct, pydantic, marshmallow) that constructs only declared types.

If loading this data is safe or explicitly required, document that in a code comment before
continuing."""

_UNSAFE_YAML_REMINDER = """⚠️ yaml.load() / yaml.unsafe_load() can execute arbitrary Python through
!!python/object tags.

Use yaml.safe_load() when the document only holds dicts, lists, strings and numbers. If typed
objects are needed, parse with safe_load and validate the result against a schema — never a
custom Loader that constructs arbitrary types."""

_UNSAFE_TORCH_REMINDER = """⚠️ torch.load() defaults to weights_only=False, which unpickles arbitrary
Python objects and allows arbitrary code execution.

If the checkpoint only contains tensors and simple data, pass weights_only=True (or set
TORCH_FORCE_WEIGHTS_ONLY_LOAD=1)."""

_GITHUB_ACTIONS_REMINDER = """⚠️ You are editing a GitHub Actions workflow. Keep these risks in mind:

1. Command injection: never place untrusted event fields directly into run: commands.
2. Prefer an env: variable: instead of ${{ github.event.issue.title }} inside run:, assign it
   under env: and quote "$TITLE" in the script.
3. Do not use attacker-controlled values in actions/checkout ref: (validate like ^[0-9]+$ first).
4. Risky fields include issue/PR titles and bodies, comment bodies, review bodies, commit
   messages, author email/name, PR head ref/label and client_payload.* fields.

See https://github.blog/security/vulnerability-research/how-to-catch-github-actions-workflow-injections-before-attackers-do/"""

_CHILD_PROCESS_REMINDER = """⚠️ child_process.exec() runs its command string through a shell, so
interpolated input can inject commands.

Prefer child_process.execFile()/spawn() with an argument array:

  execFile("command", [userInput], callback)

No shell means shell metacharacters in the argument are not interpreted."""

_SUBPROCESS_SHELL_REMINDER = """⚠️ subprocess with shell=True enables command injection.

UNSAFE: subprocess.run(f"ls {user_input}", shell=True)
SAFE:   subprocess.run(["ls", user_input])

With an argument list and no shell, metacharacters cannot be interpreted."""

_GO_EXEC_REMINDER = """⚠️ exec.Command with a shell interpreter enables command injection.

UNSAFE: exec.Command("sh", "-c", "ping -c 1 " + host)
SAFE:   exec.Command("ping", "-c", "1", host)

Pass arguments directly, and validate hostnames/IPs, paths and numbers before use."""

#: Exactly 25 rules. Trigger keys: ``path_check`` (path alone decides),
#: ``path_filter`` (extension gate for content rules), ``substrings`` and/or
#: ``regex``.
SECURITY_PATTERNS: list[dict[str, Any]] = [
    _rule("github_actions_workflow", _GITHUB_ACTIONS_REMINDER,
          path_check=lambda path: ".github/workflows/" in path.replace("\\", "/")
          and (path.endswith(".yml") or path.endswith(".yaml"))),
    _rule("child_process_exec", _CHILD_PROCESS_REMINDER, path_filter=_JS_ONLY,
          substrings=["child_process.exec", "execSync("],
          regex=r"(?<![a-zA-Z0-9_.])exec\("),
    _rule("new_function_injection",
          "⚠️ new Function() with concatenated or interpolated input is code injection; "
          "an attacker controlling a variable can run arbitrary code. Use obj[key] or a safe "
          "expression parser instead of building function bodies from strings.",
          substrings=["new Function"]),
    _rule("eval_injection",
          "⚠️ eval() executes arbitrary code. Use JSON.parse() for data, ast.literal_eval() for "
          "Python literals, or a safe expression parser. Document in a comment if safe.",
          path_filter=_NOT_DOCS, regex=r"(?<![a-zA-Z0-9_.])eval\("),
    _rule("react_dangerously_set_html",
          "⚠️ dangerouslySetInnerHTML can introduce XSS when given untrusted content. Sanitize with "
          "DOMPurify, or render text with normal React children.",
          substrings=["dangerouslySetInnerHTML"]),
    _rule("document_write_xss",
          "⚠️ document.write() is an XSS sink and blocks parsing. Build DOM nodes with "
          "createElement()/appendChild() instead.",
          substrings=["document.write"]),
    _rule("innerHTML_xss",
          "⚠️ Assigning innerHTML with untrusted content is an XSS sink. Use textContent for text, "
          "or sanitize HTML with DOMPurify.",
          substrings=[".innerHTML =", ".innerHTML="]),
    _rule("pickle_deserialization", _UNSAFE_DESERIALIZATION_REMINDER, path_filter=_PY_ONLY,
          regex=r"(?<![a-zA-Z0-9_])pickle\.(loads?|Unpickler)\b|(?<![a-zA-Z0-9_])pkl_load\("),
    _rule("os_system_injection",
          "⚠️ os.system() runs a shell and is a command-injection sink. Use "
          "subprocess.run([...]) with an argument list instead.",
          path_filter=_PY_ONLY, regex=r"\bos\.system\s*\(", substrings=["from os import system"]),
    _rule("python_subprocess_shell", _SUBPROCESS_SHELL_REMINDER,
          regex=r"subprocess\.(?:run|call|Popen|check_output|check_call)\(.*shell\s*=\s*True"),
    _rule("go_exec_shell_injection", _GO_EXEC_REMINDER, path_filter=_GO_ONLY,
          regex=r'exec\.Command\(\s*"(?:sh|bash|/bin/sh|/bin/bash)"'),
    _rule("unsafe_yaml_load", _UNSAFE_YAML_REMINDER,
          regex=r"\byaml\.load\s*\((?![^)\n]{0,80}\bSafe)"),
    _rule("node_createcipher_no_iv",
          "⚠️ Use crypto.createCipheriv()/createDecipheriv(). createCipher was removed in Node 22 "
          "and derives the key insecurely (no IV, MD5-based KDF).",
          regex=r"\bcrypto\.(createCipher|createDecipher)\b"),
    _rule("aes_ecb_mode",
          "⚠️ Prefer AES-GCM, or AES-CBC plus an HMAC. ECB leaks plaintext structure because equal "
          "blocks encrypt to equal ciphertext.",
          regex=r"\bAES\.MODE_ECB\b|\bmodes\.ECB\s*\(|[\"']aes-\d+-ecb[\"']"),
    _rule("tls_verification_disabled",
          "⚠️ Do not disable TLS verification: it permits man-in-the-middle attacks. For dev "
          "certificates, trust the CA locally instead.",
          regex=r"\bverify\s*=\s*False\b|rejectUnauthorized\s*:\s*false|InsecureSkipVerify\s*:\s*true"
                r"|NODE_TLS_REJECT_UNAUTHORIZED\s*=\s*[\"']?0|ssl\._create_unverified_context"
                r"|check_hostname\s*=\s*False"),
    _rule("marshal_loads", _UNSAFE_DESERIALIZATION_REMINDER, path_filter=_PY_ONLY,
          regex=r"\bmarshal\.loads?\s*\("),
    _rule("shelve_open", _UNSAFE_DESERIALIZATION_REMINDER, path_filter=_PY_ONLY,
          regex=r"\bshelve\.open\s*\("),
    _rule("xml_unsafe_parse",
          "⚠️ Use defusedxml.ElementTree. Python stdlib XML parsers are vulnerable to XXE and "
          "billion-laughs attacks by default.",
          regex=r"\b(xml\.etree\.ElementTree|ElementTree|ET)\.(parse|fromstring|XML)\s*\("
                r"|\bminidom\.(parse|parseString)\s*\(|\bxml\.sax\.(parse|make_parser)\b"
                r"|resolve_entities\s*=\s*True"),
    _rule("pickle_variants_load", _UNSAFE_DESERIALIZATION_REMINDER,
          regex=r"\b(cPickle|cloudpickle|dill)\.(load|loads)\s*\("),
    _rule("outerHTML_xss",
          "⚠️ outerHTML assignment is an XSS sink equivalent to innerHTML. Use textContent or "
          "sanitize with DOMPurify.",
          substrings=[".outerHTML =", ".outerHTML="]),
    _rule("insertAdjacentHTML_xss",
          "⚠️ insertAdjacentHTML is an XSS sink. Use insertAdjacentText(), or sanitize.",
          substrings=[".insertAdjacentHTML("]),
    _rule("script_src_without_sri",
          '⚠️ Add integrity="sha384-..." and crossorigin="anonymous" to external script tags; '
          "without Subresource Integrity a compromised CDN can serve arbitrary JavaScript.",
          regex=r"<script\s+(?![^>]{0,400}integrity\s*=)[^>]{0,200}src\s*=\s*[\"'](?:https?:)?//"
                r"[^\"']{1,300}[\"'][^>]{0,100}>"),
    _rule("torch_unsafe_load", _UNSAFE_TORCH_REMINDER,
          regex=r"(?:\btorch\.load|\.torch_load)\s*\((?![^)\n]{0,200}weights_only\s*=\s*True)"),
    _rule("yaml_unsafe_load_variants", _UNSAFE_YAML_REMINDER,
          regex=r"(?:\byaml\.unsafe_load|\.yaml_unsafe_load)\s*\(|\b(?:yaml\.)?UnsafeLoader\b"),
    _rule("pickle_wrapper_load", _UNSAFE_DESERIALIZATION_REMINDER,
          regex=r"\bjoblib\.load\s*\(|\b(?:pd|pandas)\.read_pickle\s*\(|\.cloudpickle_load\s*\("
                r"|\b(?:np|numpy)\.load\s*\([^)\n]{0,200}allow_pickle\s*=\s*True"),
]

#: tool name -> (path argument, content argument candidates). Every populated
#: content field is scanned (patch's new_string vs raw V4A patch text, and
#: skill_manage's file_path is the path inside the skill directory).
TARGET_TOOLS: dict[str, tuple[str, tuple[str, ...]]] = {
    "write_file": ("path", ("content",)),
    "patch": ("path", ("new_string", "patch")),
    "skill_manage": ("file_path", ("file_content", "new_string")),
}

#: Above this we skip: matching a multi-megabyte blob has poor signal.
MAX_SCAN_BYTES = 256 * 1024

_TRUTHY = {"1", "true", "yes", "on"}


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in _TRUTHY


def _config_flag(*names: str) -> bool:
    try:
        from atlas.config import get_config

        config = get_config()
        for name in names:
            value = config.get(name, None)
            if value is not None:
                return bool(value)
    except (ImportError, ValueError, OSError):
        pass
    return False


def _disabled() -> bool:
    return _env_flag("ATLAS_SECURITY_GUIDANCE_DISABLE") or _config_flag(
        "security_guidance.disable", "security_guidance_disable",
    )


def block_enabled() -> bool:
    """Whether a matching write is refused instead of warned about."""
    return _env_flag("ATLAS_SECURITY_GUIDANCE_BLOCK") or _config_flag(
        "security_guidance.block", "security_guidance_block",
    )


def _compile_rules() -> list[dict[str, Any]]:
    compiled: list[dict[str, Any]] = []
    for rule in SECURITY_PATTERNS:
        try:
            regex = re.compile(rule["regex"]) if rule.get("regex") else None
        except re.error as exc:
            logger.warning(
                "security guidance: skipping rule %s with invalid regex %r: %s",
                rule["ruleName"], rule.get("regex"), exc,
            )
            continue
        compiled.append({
            "ruleName": rule["ruleName"],
            "reminder": rule["reminder"],
            "path_filter": rule.get("path_filter"),
            "path_check": rule.get("path_check"),
            "substrings": tuple(rule.get("substrings", ())),
            "regex": regex,
        })
    return compiled


_COMPILED = _compile_rules()


def _rule_matches(entry: dict[str, Any], path: str, content: str) -> bool:
    """A raising path predicate is a non-match; path_check rules ignore content."""
    try:
        if entry["path_check"] is not None:
            return bool(entry["path_check"](path))
        if entry["path_filter"] is not None and not entry["path_filter"](path):
            return False
    except Exception:  # noqa: BLE001 - a raising path predicate is a non-match, never a crash
        return False
    if any(needle in content for needle in entry["substrings"]):
        return True
    return entry["regex"] is not None and bool(entry["regex"].search(content))


def scan_write(tool_name: str, args: Any) -> list[dict[str, str]]:
    """Findings for one write call: each rule at most once, merged across fields."""
    spec = TARGET_TOOLS.get(tool_name)
    if _disabled() or spec is None or not isinstance(args, dict):
        return []
    path_key, content_keys = spec
    raw_path = args.get(path_key)
    path = raw_path if isinstance(raw_path, str) else ""
    findings: list[dict[str, str]] = []
    seen: set[str] = set()
    for content_key in content_keys:
        value = args.get(content_key)
        if not isinstance(value, str) or not value:
            continue
        if len(value.encode("utf-8", errors="ignore")) > MAX_SCAN_BYTES:
            continue
        for entry in _COMPILED:
            name = entry["ruleName"]
            if name in seen:
                continue
            if _rule_matches(entry, path, value):
                seen.add(name)
                findings.append({"ruleName": name, "reminder": entry["reminder"]})
    return findings


def format_warning_block(findings: list[dict[str, str]]) -> str:
    """Render findings as the Markdown block appended to a tool result."""
    names = ", ".join(str(item.get("ruleName") or "") for item in findings)
    count = len(findings)
    lines = [
        "", "---",
        f"⚠️ Security guidance — {count} pattern{'s' if count != 1 else ''} matched ({names})",
        "",
    ]
    for item in findings:
        lines += [str(item.get("reminder") or ""), ""]
    lines.append(
        "Matches can be false positives. If the construct is safe in this context, "
        "document why in a code comment and continue; otherwise fix the code first."
    )
    return "\n".join(lines)


def _is_error_result(result: str) -> bool:
    try:
        parsed = json.loads(result)
    except (ValueError, TypeError):
        return False
    return isinstance(parsed, dict) and "error" in parsed and len(parsed) <= 2


def post_process_result(tool_name: str, args: Any, result: Any) -> str | None:
    """Warn mode: append the guidance block to a successful string result."""
    if block_enabled() or not isinstance(result, str) or not result:
        return None
    findings = scan_write(tool_name, args)
    if not findings or _is_error_result(result):
        return None
    return result + "\n\n" + format_warning_block(findings)


def pre_tool_call_block(tool_name: str, args: Any) -> dict[str, str] | None:
    """Block mode: refuse the write outright (None = let it through)."""
    if not block_enabled():
        return None
    findings = scan_write(tool_name, args)
    if not findings:
        return None
    return {
        "action": "block",
        "message": "security guidance refused this write:"
                   + format_warning_block(findings)
                   + "\n\nTo override, disable security_guidance.block and retry.",
    }
