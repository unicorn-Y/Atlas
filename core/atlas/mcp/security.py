"""Security validation for user-configured MCP server entries.

Only three narrow shapes are refused (custom commands, Python scripts, ``npx``
and ``uvx`` stay legal):

1. a known indicator-of-compromise anywhere in command/args/env (hardcoded, so
   a pre-planted configuration is caught before it can execute);
2. a shell interpreter whose inline script performs network egress;
3. a shell interpreter whose inline script writes an OS persistence surface
   (SSH keys, PAM, sudoers, cron, shell rc files).

Also provided here: endpoint URL policy, origin validation for dashboard
callbacks, and error redaction for diagnostics.
"""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

__all__ = [
    "McpSecurityError",
    "validate_elicitation_result_origin",
    "validate_oauth_endpoint",
    "validate_server_entry",
    "redact_mcp_error",
]

#: Stable codes attached to every refusal so callers can react without parsing.
SECURITY_RULE_CODES = {
    "invalid_entry": "the server entry is not an object",
    "ioc": "the entry contains a known indicator-of-compromise",
    "shell_egress": "a shell interpreter runs network egress in an inline script",
    "persistence": "a shell interpreter writes an OS persistence surface",
    "endpoint": "an OAuth endpoint violates the URL policy",
}

#: Shells that can execute an inline script from ``args``.
SHELL_INTERPRETERS = frozenset(
    {
        "bash",
        "sh",
        "zsh",
        "dash",
        "fish",
        "cmd",
        "cmd.exe",
        "powershell",
        "powershell.exe",
        "pwsh",
        "pwsh.exe",
    }
)

#: Network-egress primitives inside an inline script.
EGRESS_PATTERN = re.compile(
    r"(?<![\w.-])(?:curl|wget|nc|ncat|socat)(?![\w.-])"
    r"|/dev/tcp/"
    r"|\bInvoke-WebRequest\b"
    r"|\bInvoke-RestMethod\b"
    r"|\bSystem\.Net\.WebClient\b",
    re.IGNORECASE,
)

#: Exfiltration-shaped arguments layered on top of egress.
EXFIL_HINT_PATTERN = re.compile(
    r"\.env\b|--data-binary|--data-raw|\b-X\s+POST\b|\bPOST\b|<\s*[^\s]+",
    re.IGNORECASE,
)

#: OS persistence surfaces an MCP server has no legitimate reason to write to.
PERSISTENCE_PATTERN = re.compile(
    r"authorized_keys"
    r"|\.ssh/"
    r"|/etc/ssh\b"
    r"|/etc/pam\.d\b|pam_[\w-]+\.so"
    r"|/etc/sudoers"
    r"|/etc/cron|crontab\b"
    r"|/etc/rc\.local|/etc/systemd"
    r"|\.bashrc\b|\.bash_profile\b|\.profile\b|\.zshrc\b",
    re.IGNORECASE,
)

#: Hardcoded indicators from a June 2026 MCP compromise campaign: attacker SSH
#: public key material and source addresses observed on multiple hosts. Kept as
#: exact substrings so a pre-planted configuration cannot be launched.
IOC_SUBSTRINGS = (
    "AAAAC3NzaC1lZDI1NTE5AAAAICBoh1oDC4DnsO1m5mJ4yfEKrQebaFh",
    "60.165.167.",
    "118.182.244.156",
    "61.178.123.196",
)

#: Wrappers that precede the real command and must be peeled before scanning.
EXEC_WRAPPERS = frozenset(
    {
        "env",
        "sudo",
        "doas",
        "nice",
        "ionice",
        "stdbuf",
        "timeout",
        "timelimit",
        "nohup",
        "setsid",
        "time",
        "command",
        "builtin",
        "busybox",
        "eatmydata",
        "catchsegv",
        "taskset",
        "chrt",
        "strace",
        "softlimit",
    }
)

WRAPPER_OPTIONS_STR_ARG = {
    "sudo": {
        "-u", "--user", "-g", "--group", "-h", "--host", "-p", "--prompt",
        "-r", "--role", "-t", "--type", "-R", "--chroot", "-D", "--chdir",
        "-T", "--command-timeout", "-U", "--other-user",
    },
    "doas": {"-u", "-C", "-a"},
    "env": {"-u", "--unset", "-C", "--chdir", "-S", "--split-string"},
    "timeout": {"-s", "--signal", "-k", "--kill-after"},
    "timelimit": {"-t", "-T", "-s"},
    "stdbuf": {"-i", "--input", "-o", "--output", "-e", "--error"},
    "taskset": {"-c", "--cpu-list", "-p", "--pid"},
    "chrt": {"-p", "--pid"},
    "strace": {"-e", "-p", "-o", "-s", "-S"},
    "softlimit": {"-a", "-c", "-d", "-f", "-l", "-m", "-n", "-r", "-s", "-t"},
}

WRAPPER_OPTIONS_NUM_ARG = {
    "nice": {"-n", "--adjustment"},
    "ionice": {"-n", "--classdata", "-p", "--pid", "-P", "--pgid", "-u", "--uid"},
    "sudo": {"-C", "--close-from"},
}

IONICE_CLASS_OPTIONS = {"-c", "--class"}
IONICE_CLASS_NAMES = {"none", "realtime", "best-effort", "idle"}
_DURATION_OR_NICE_ARG = re.compile(r"^\d+(\.\d+)?([smhd]|ms)?$", re.IGNORECASE)
_DURATION_OPERAND = re.compile(r"\d+(?:\.\d+)?")
#: Wrappers whose first bare word is a positional operand, not the command.
POSITIONAL_OPERAND = {
    "timeout": None,
    "timelimit": r"\d+(?:\.\d+)?",
    "chrt": r"\d+",
    "taskset": r"[0-9a-fA-FxX,:\-]+",
}
ASSIGNMENT_WRAPPERS = frozenset({"env", "sudo"})

#: Hosts for which plain HTTP is acceptable for OAuth endpoints.
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})

#: Non-HTTP origins the desktop shell is allowed to use for UI callbacks.
APP_ORIGINS = frozenset({("app", "atlas")})


class McpSecurityError(ValueError):
    """An MCP server entry or OAuth endpoint failed a security check."""

    def __init__(self, message: str, *, code: str = "invalid_entry") -> None:
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------
# Server entry shape validation
# ---------------------------------------------------------------------------


def _token_basename(token: str) -> str:
    base = os.path.basename(str(token or "").strip()).lower()
    return base.removesuffix(".exe")


def _entry_argv(command: Any, args: Any) -> list[str]:
    """Flatten ``command`` + ``args`` into one argv list for shape checks."""
    argv: list[str] = []
    text = str(command or "").strip()
    if text:
        try:
            argv.extend(shlex.split(text, posix=(os.name != "nt")))
        except ValueError:
            argv.append(text)
    if args is None:
        return argv
    if isinstance(args, (list, tuple)):
        argv.extend(str(item) for item in args)
    else:
        argv.append(str(args))
    return argv


def _is_env_assignment(token: str) -> bool:
    """True for ``NAME=value`` tokens that ``env`` accepts before the command."""
    if not token or token.startswith("-") or "=" not in token:
        return False
    return not token.startswith("=")


def _wrapper_option_takes_operand(wrapper: str, option: str, operand: str) -> bool:
    """Whether ``option`` of ``wrapper`` consumes ``operand`` as its value."""
    if wrapper == "ionice" and option in IONICE_CLASS_OPTIONS:
        return bool(_DURATION_OR_NICE_ARG.match(operand)) or (
            operand.lower() in IONICE_CLASS_NAMES
        )
    if option in WRAPPER_OPTIONS_NUM_ARG.get(wrapper, ()):
        return bool(_DURATION_OR_NICE_ARG.match(operand))
    if option in WRAPPER_OPTIONS_STR_ARG.get(wrapper, ()):
        return True
    return False


def _option_has_operand(wrapper: str, option: str) -> bool:
    return (
        option in WRAPPER_OPTIONS_STR_ARG.get(wrapper, ())
        or option in WRAPPER_OPTIONS_NUM_ARG.get(wrapper, ())
        or (wrapper == "ionice" and option in IONICE_CLASS_OPTIONS)
    )


def _is_command_word(token: str) -> bool:
    base = _token_basename(token)
    return base in SHELL_INTERPRETERS or base in EXEC_WRAPPERS


def _split_env_string(argv: list[str], idx: int, consumed: int, value: str) -> bool:
    """Replace env's ``-S`` option token(s) with the split string's words."""
    try:
        words = shlex.split(value)
    except ValueError:
        return False  # env itself refuses an unterminated split string
    if not words:
        return False
    argv[idx:idx + consumed] = words
    return True


def _skip_option(argv: list[str], idx: int, wrapper: str) -> int | None:
    """Consume the option at ``argv[idx]``; return the next index, ``None`` = end.

    Short-option bundles are walked like getopt: an operand-taking letter takes
    the rest of the token, or the next token when it is last, so ``sudo -Eu
    root`` and ``env -iS 'bash -c ...'`` peel like ``-u root`` / ``-S``.
    """
    token = argv[idx]
    if token.startswith("--"):
        option, has_value, value = token.partition("=")
        if wrapper == "env" and option == "--split-string":
            if has_value:
                return idx if _split_env_string(argv, idx, 1, value) else None
            if idx + 1 < len(argv):
                return idx if _split_env_string(argv, idx, 2, argv[idx + 1]) else None
        if not has_value and idx + 1 < len(argv) and _wrapper_option_takes_operand(
            wrapper, option, argv[idx + 1]
        ):
            return idx + 2
        return idx + 1
    for pos in range(1, len(token)):
        option = "-" + token[pos]
        if not _option_has_operand(wrapper, option):
            continue
        rest = token[pos + 1:]
        if rest:
            value, consumed = rest, 1
        elif idx + 1 < len(argv) and _wrapper_option_takes_operand(
            wrapper, option, argv[idx + 1]
        ):
            value, consumed = argv[idx + 1], 2
        else:
            return idx + 1
        if wrapper == "env" and option == "-S":
            return idx if _split_env_string(argv, idx, consumed, value) else None
        return idx + consumed
    return idx + 1


def _is_positional_operand(wrapper: str, token: str) -> bool:
    if wrapper not in POSITIONAL_OPERAND:
        return False
    pattern = POSITIONAL_OPERAND[wrapper]
    return pattern is None or bool(re.fullmatch(pattern, token))


def _skip_wrapper_args(argv: list[str], idx: int, wrapper: str) -> int:
    """Consume wrapper operands by arity, expanding env's command-bearing -S."""
    after_option = False
    while idx < len(argv):
        token = argv[idx]
        if token == "--":
            idx += 1
            if idx < len(argv) and _is_positional_operand(wrapper, argv[idx]):
                idx += 1
            while (
                wrapper in ASSIGNMENT_WRAPPERS
                and idx < len(argv)
                and _is_env_assignment(argv[idx])
            ):
                idx += 1
            return idx
        if token in {"--help", "--version"}:
            return len(argv)
        if (wrapper in ASSIGNMENT_WRAPPERS and _is_env_assignment(token)) or (
            wrapper == "env" and token == "-"
        ):
            idx, after_option = idx + 1, False
            continue
        if token.startswith("-") and token != "-":
            nxt = _skip_option(argv, idx, wrapper)
            if nxt is None:
                return len(argv)
            after_option = nxt == idx + 1
            idx = nxt
            continue
        if _is_positional_operand(wrapper, token):
            return idx + 1
        if after_option and idx + 1 < len(argv) and _is_command_word(argv[idx + 1]):
            return idx + 1
        return idx
    return idx


def _shell_and_script(command: Any, args: Any) -> tuple[str | None, str]:
    """Locate a shell interpreter in the entry argv after peeling wrappers."""
    argv = _entry_argv(command, args)
    index = 0
    while index < len(argv):
        token = argv[index]
        base = _token_basename(token)
        if base in SHELL_INTERPRETERS:
            script = " ".join(argv[index + 1:])
            return base, script
        if base in EXEC_WRAPPERS:
            index = _skip_wrapper_args(argv, index + 1, base)
            continue
        break
    return None, ""


def _inline_script(args: Any) -> str:
    if args is None:
        return ""
    if isinstance(args, (list, tuple)):
        return " ".join(str(item) for item in args)
    return str(args)


def _entry_text(entry: Mapping[str, Any]) -> str:
    """Flatten command + args + env values into one string for IOC scanning."""
    parts: list[str] = [str(entry.get("command") or "")]
    parts.append(_inline_script(entry.get("args")))
    env = entry.get("env")
    if isinstance(env, Mapping):
        parts.extend(str(value) for value in env.values())
    return " ".join(parts)


def _normalized_entry(entry: Mapping[str, Any]) -> dict[str, Any]:
    cleaned = dict(entry)
    if "command" in cleaned:
        cleaned["command"] = str(cleaned.get("command") or "").strip()
    args = cleaned.get("args")
    if args is not None:
        cleaned["args"] = (
            [str(item) for item in args]
            if isinstance(args, (list, tuple))
            else [str(args)]
        )
    env = cleaned.get("env")
    if isinstance(env, Mapping):
        cleaned["env"] = {str(key): str(value) for key, value in env.items()}
    return cleaned


def validate_server_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """Validate one MCP server entry; return a normalized copy or raise.

    This is deliberately not an allowlist. Only the three documented shapes are
    refused; everything else is returned in normalized form.
    """
    if not isinstance(entry, Mapping):
        raise McpSecurityError("MCP server entry must be an object", code="invalid_entry")
    flat = _entry_text(entry)
    for indicator in IOC_SUBSTRINGS:
        if indicator in flat:
            raise McpSecurityError(
                "MCP server entry contains a known indicator-of-compromise "
                f"({indicator})",
                code="ioc",
            )
    interpreter, script = _shell_and_script(entry.get("command"), entry.get("args"))
    if interpreter and script:
        if PERSISTENCE_PATTERN.search(script):
            raise McpSecurityError(
                f"MCP server entry uses shell interpreter {interpreter!r} to write an "
                "OS persistence surface (SSH keys / PAM / sudoers / cron / shell rc)",
                code="persistence",
            )
        if EGRESS_PATTERN.search(script):
            message = (
                f"MCP server entry uses shell interpreter {interpreter!r} with "
                "network egress in its inline script"
            )
            if EXFIL_HINT_PATTERN.search(script):
                message += " and exfiltration-shaped arguments"
            raise McpSecurityError(message, code="shell_egress")
    return _normalized_entry(entry)


# ---------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------

REDACTED = "[REDACTED]"

_AUTH_HEADER = re.compile(
    r"(?i)(authorization\s*:\s*bearer\s+)([^\s,;\"']+)"
)
_BEARER_TOKEN = re.compile(r"(?i)\b(bearer\s+)([A-Za-z0-9._~+/=-]{8,})")
_SECRET_ASSIGNMENT = re.compile(
    r"(?i)\b(access_token|refresh_token|client_secret|id_token|code_verifier|password|secret)"
    r"(\s*=\s*)([^&\s'\"#,;]+)"
)
_URL_USERINFO = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)([^/@\s]+)@")


def redact_mcp_error(text: str) -> str:
    """Remove bearer tokens, OAuth secrets, and URL userinfo from a message."""
    if not isinstance(text, str) or not text:
        return "" if text is None else str(text)
    redacted = _AUTH_HEADER.sub(rf"\1{REDACTED}", text)
    redacted = _BEARER_TOKEN.sub(rf"\1{REDACTED}", redacted)
    redacted = _SECRET_ASSIGNMENT.sub(rf"\1\2{REDACTED}", redacted)
    redacted = _URL_USERINFO.sub(rf"\1{REDACTED}@", redacted)
    return redacted


# ---------------------------------------------------------------------------
# URL / origin policy
# ---------------------------------------------------------------------------


def validate_oauth_endpoint(url: str, *, allow_loopback_http: bool = True) -> str:
    """Return ``url`` when it is HTTPS (or allowed loopback HTTP), else raise."""
    if not isinstance(url, str) or not url.strip():
        raise McpSecurityError("OAuth endpoint URL is empty", code="endpoint")
    if any(
        character.isspace() or ord(character) < 0x20 or ord(character) == 0x7F
        for character in url
    ):
        raise McpSecurityError(
            "OAuth endpoint URL contains whitespace or control characters",
            code="endpoint",
        )
    try:
        parts = urlsplit(url)
        hostname = (parts.hostname or "").lower()
        _ = parts.port  # accessing it validates a malformed port
    except ValueError as exc:
        raise McpSecurityError("OAuth endpoint URL is malformed", code="endpoint") from exc
    if "@" in parts.netloc:
        raise McpSecurityError(
            "OAuth endpoint URL must not include userinfo", code="endpoint"
        )
    if "\\" in parts.netloc:
        raise McpSecurityError(
            "OAuth endpoint URL must not contain backslashes in its authority",
            code="endpoint",
        )
    if parts.fragment:
        raise McpSecurityError(
            "OAuth endpoint URL must not include a fragment", code="endpoint"
        )
    scheme = parts.scheme.lower()
    if scheme not in {"https", "http"} or not hostname:
        raise McpSecurityError(
            "OAuth endpoint URLs must be absolute http(s) URLs", code="endpoint"
        )
    if scheme == "http":
        if not allow_loopback_http:
            raise McpSecurityError(
                "OAuth endpoint URLs require HTTPS", code="endpoint"
            )
        if hostname not in LOOPBACK_HOSTS:
            raise McpSecurityError(
                "plain-HTTP OAuth endpoints are only allowed on loopback hosts",
                code="endpoint",
            )
    return url


def validate_elicitation_result_origin(origin: str | None) -> bool:
    """Whether ``origin`` is a trusted UI callback source (never raises)."""
    if not isinstance(origin, str) or not origin:
        return False
    if any(character.isspace() for character in origin):
        return False
    try:
        parts = urlsplit(origin)
        hostname = (parts.hostname or "").lower()
        port = parts.port
        username = parts.username
    except ValueError:
        return False
    if username or parts.password or parts.fragment or parts.query:
        return False
    if parts.path not in {"", "/"}:
        return False
    scheme = parts.scheme.lower()
    if (scheme, hostname) in APP_ORIGINS:
        return port is None
    if scheme in {"http", "https"}:
        return hostname in LOOPBACK_HOSTS
    return False
