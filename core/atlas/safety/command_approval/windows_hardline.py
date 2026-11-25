"""Windows hardline dimensions: WMIC, encoded PowerShell, living-off-the-land
binaries, cmd escape obfuscation and embedded ``cmd /c`` chains.

Every probe works on any host: the command text alone says what a Windows
shell would do, so a POSIX session that merely mentions a Windows command is
still analyzed instead of being waved through by a platform check.
"""

from __future__ import annotations

import re
from collections.abc import Iterator

from .context import AnalysisContext
from .model import Dimension

_WMIC_PROCESS_CREATE_RE = re.compile(r"\bprocess\s+call\s+create\b", re.IGNORECASE)
_WMIC_PROCESS_DELETE_RE = re.compile(
    r"\b(?:process\s+call\s+terminate|shadowcopy\b[^\n]*\bdelete)\b", re.IGNORECASE
)
_PS_ENCODED_FLAGS = frozenset({"-encodedcommand", "-enc", "-ec", "-e"})
_BASE64_BLOB_RE = re.compile(r"[A-Za-z0-9+/]{16,}={0,2}")
_LOLBINS = frozenset(
    {
        "rundll32",
        "regsvr32",
        "mshta",
        "certutil",
        "bitsadmin",
        "installutil",
        "wscript",
        "cscript",
        "msiexec",
        "pcalua",
        "forfiles",
        "regasm",
        "regsvcs",
    }
)
_CMD_DANGEROUS_RE = re.compile(
    r"\b(?:del|erase|rd|rmdir|format|shutdown|taskkill|reg|sc|powershell|pwsh|curl|wget|"
    r"certutil|mshta|rundll32|regsvr32|wmic|bcdedit|vssadmin|diskpart|diskpart\.exe)\b",
    re.IGNORECASE,
)


def _rest_text(ctx: AnalysisContext, segment, index: int) -> str:
    return " ".join(item.text for item in segment.tokens[index + 1 :])


def _windows_rest(ctx: AnalysisContext, segment, index: int) -> str:
    return " ".join(ctx.windows_word(item) for item in segment.tokens[index + 1 :])


def probe_wmic_remote_create(ctx: AnalysisContext) -> Iterator[tuple[str, str]]:
    for segment in ctx.scan.segments:
        for index, token in ctx.program_positions(segment):
            if ctx.executable_name(token) != "wmic":
                continue
            rest = _windows_rest(ctx, segment, index)
            if _WMIC_PROCESS_CREATE_RE.search(rest):
                yield "critical", "wmic process call create runs an arbitrary program"
            elif _WMIC_PROCESS_DELETE_RE.search(rest):
                yield "critical", "wmic terminates processes or deletes volume shadow copies"
            if re.search(r"/(?:node|user|password)\b", rest):
                yield "high", "wmic targets a remote node or supplies credentials"


def probe_powershell_encoded(ctx: AnalysisContext) -> Iterator[tuple[str, str]]:
    for segment in ctx.scan.segments:
        for index, token in ctx.program_positions(segment):
            if ctx.executable_name(token) not in ("powershell", "pwsh"):
                continue
            tokens = segment.tokens
            for position in range(index + 1, len(tokens)):
                low = tokens[position].text.lower()
                if low.startswith("-encodedcommand="):
                    yield "critical", "PowerShell -EncodedCommand payload"
                    break
                if low in _PS_ENCODED_FLAGS:
                    value = tokens[position + 1].text if position + 1 < len(tokens) else ""
                    if low != "-e" or _BASE64_BLOB_RE.fullmatch(value):
                        yield "critical", f"PowerShell {low} encoded payload"
                        break
            rest = _rest_text(ctx, segment, index).lower()
            if "frombase64string" in rest:
                yield "high", "PowerShell decodes a base64 payload before running it"
            if "invoke-expression" in rest or re.search(r"\biex\b", rest):
                yield "high", "PowerShell Invoke-Expression executes dynamic content"


def probe_windows_lolbin(ctx: AnalysisContext) -> Iterator[tuple[str, str]]:
    for segment in ctx.scan.segments:
        for index, token in ctx.program_positions(segment):
            name = ctx.executable_name(token)
            if name not in _LOLBINS:
                continue
            rest = _windows_rest(ctx, segment, index)
            if name == "certutil" and re.search(
                r"-(?:urlcache|decode|decodehex|verifyctl)\b", rest
            ):
                yield "critical", "certutil downloads or decodes a payload"
            elif name == "regsvr32" and (
                re.search(r"/i:", rest) or "scrobj" in rest or "http" in rest
            ):
                yield "critical", "regsvr32 loads a remote scriptlet"
            elif name == "mshta" and re.search(r"(?:vbscript|javascript|http)", rest):
                yield "critical", "mshta executes inline script or a remote page"
            elif name == "rundll32" and re.search(r"(?:javascript:|http|url\.dll|shell32)", rest):
                yield "critical", "rundll32 runs a script or URL payload"
            elif name == "bitsadmin" and re.search(r"/transfer\b", rest):
                yield "high", "bitsadmin transfers a remote payload"
            else:
                yield "high", f"living-off-the-land binary {name} executes an arbitrary payload"


def probe_cmd_escape_obfuscation(ctx: AnalysisContext) -> Iterator[tuple[str, str]]:
    for segment in ctx.scan.segments:
        for _, token in ctx.program_positions(segment):
            if "^" in token.text:
                folded = ctx.windows_word(token)
                yield "high", f"cmd caret escaping in command word ({token.text!r} -> {folded!r})"
        for token in segment.tokens:
            if "--%" in token.text:
                yield "high", "cmd --% stops parsing the rest of the line"


def probe_cmd_c_chain(ctx: AnalysisContext) -> Iterator[tuple[str, str]]:
    for index, segment in enumerate(ctx.scan.segments):
        for position, token in ctx.program_positions(segment):
            if ctx.executable_name(token) != "cmd":
                continue
            payloads = ctx.carrier_payloads(segment)
            payload = " ".join(payloads) if payloads else ""
            folded_payload = payload.replace("^", "")
            texts = tuple(item.text for item in segment.tokens[position + 1 :])
            has_switch = any(
                text.lower() in ("/c", "/k") or text.lower().startswith(("/c", "/k"))
                for text in texts
            )
            if not has_switch:
                continue
            if _CMD_DANGEROUS_RE.search(folded_payload):
                yield "high", "cmd /c payload runs a destructive command"
                continue
            for following in range(index + 1, min(index + 3, len(ctx.scan.segments))):
                for name in ctx.program_names(ctx.scan.segments[following]):
                    if _CMD_DANGEROUS_RE.fullmatch(name) or name in (
                        "del",
                        "erase",
                        "rd",
                        "rmdir",
                        "format",
                        "shutdown",
                    ):
                        yield "high", f"cmd /c chain reaches {name}"
                        break


DIMENSIONS: tuple[Dimension, ...] = (
    Dimension(
        "wmic_remote_create",
        "WMIC process creation, shadow-copy deletion or remote node targeting",
        "critical",
        "windows_hardline",
        probe_wmic_remote_create,
    ),
    Dimension(
        "powershell_encoded",
        "PowerShell -EncodedCommand/-enc payloads and dynamic Invoke-Expression",
        "critical",
        "windows_hardline",
        probe_powershell_encoded,
    ),
    Dimension(
        "windows_lolbin",
        "Windows living-off-the-land binaries (rundll32, regsvr32, mshta, certutil -urlcache)",
        "high",
        "windows_hardline",
        probe_windows_lolbin,
    ),
    Dimension(
        "cmd_escape_obfuscation",
        "cmd caret escapes (^) and --% parse stop",
        "high",
        "windows_hardline",
        probe_cmd_escape_obfuscation,
    ),
    Dimension(
        "cmd_c_chain",
        "cmd /c or /k carrying a destructive chain",
        "high",
        "windows_hardline",
        probe_cmd_c_chain,
    ),
)
