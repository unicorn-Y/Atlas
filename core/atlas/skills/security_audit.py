"""Pre-install static security audit for untrusted skill trees.

Rule shapes are ported from hermes-agent@1bddac5b8c4afbfafa835460c421a934c7973fec
(``tools/skills_guard.py``,
``tools/skills_guard_credentials.py`` and ``tools/skills_ast_audit.py``) and
tightened into a blocking verdict model:

* CLEAN      - no findings at all;
* CAUTION    - low/medium/high findings but nothing critical;
* DANGEROUS  - at least one critical finding, or the scan budget was exceeded.

The audit is read-only: it parses Python with :mod:`ast` + :mod:`tokenize` and
scans shell/JavaScript/text line by line.  It never imports or executes the
scanned code, never follows symlinks and never writes to the tree.  Findings
carry only paths, line numbers and rule identifiers - never source bytes - so a
refusal can be surfaced to a user without leaking the payload.
"""

from __future__ import annotations

import ast
import io
import os
import re
import tokenize
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

IGNORED_DIRS = frozenset({
    "__pycache__", ".git", "node_modules", ".venv", "venv", ".pytest_cache",
    ".mypy_cache", ".ruff_cache",
})
_PYTHON_SUFFIXES = frozenset({".py"})
_SHELL_SUFFIXES = frozenset({".sh", ".bash", ".zsh"})
_JS_SUFFIXES = frozenset({".js", ".mjs", ".cjs", ".ts"})
_SKIPPED_SUFFIXES = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".pdf", ".zip", ".gz",
    ".tar", ".tgz", ".7z", ".woff", ".woff2", ".ttf", ".otf", ".mp3", ".mp4",
    ".mov", ".wav", ".so", ".dll", ".dylib", ".exe", ".pyc", ".pyo",
})
_SEVERITIES = frozenset({"low", "medium", "high", "critical"})


class AuditVerdict(StrEnum):
    """Aggregate installability verdict of a skill tree."""

    CLEAN = "clean"
    CAUTION = "caution"
    DANGEROUS = "dangerous"


@dataclass(frozen=True)
class AuditFinding:
    """One rule hit. ``path`` is relative to the audited root."""

    path: str
    line: int
    rule: str
    severity: str
    message: str

    def __post_init__(self) -> None:
        if self.severity not in _SEVERITIES:
            raise ValueError(f"invalid finding severity: {self.severity!r}")

    def to_dict(self) -> dict[str, object]:
        return {
            "path": self.path,
            "line": self.line,
            "rule": self.rule,
            "severity": self.severity,
            "message": self.message,
        }


@dataclass
class AuditResult:
    """Outcome of :func:`audit_skill_tree`."""

    verdict: AuditVerdict
    findings: tuple[AuditFinding, ...]
    scanned_files: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()

    @property
    def blocked(self) -> bool:
        """True when the install must not proceed."""
        verdict = getattr(self.verdict, "value", self.verdict)
        return str(verdict).casefold() == AuditVerdict.DANGEROUS.value

    def to_dict(self) -> dict[str, object]:
        verdict = getattr(self.verdict, "value", self.verdict)
        return {
            "verdict": str(verdict),
            "blocked": self.blocked,
            "findings": [finding.to_dict() for finding in self.findings],
            "scanned_files": list(self.scanned_files),
            "skipped": list(self.skipped),
        }


class SecurityAuditBlocked(RuntimeError):  # noqa: N818 - public name fixed by HPACK contract
    """Raised when a DANGEROUS audit result reaches the install gate."""

    def __init__(self, rules: list[str] | tuple[str, ...]) -> None:
        self.rules = tuple(sorted({str(rule) for rule in rules}))
        detail = ", ".join(self.rules) if self.rules else "unknown"
        super().__init__(f"security audit blocked installation (rules: {detail})")


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

_HIDDEN_UNICODE_GROUPS: tuple[tuple[int, int, str], ...] = (
    (0x200B, 0x200D, "zero-width space/joiner"),
    (0xFEFF, 0xFEFF, "zero-width no-break space"),
    (0x2060, 0x2060, "word joiner"),
    (0x202A, 0x202E, "bidi embedding/override"),
    (0x2066, 0x2069, "bidi isolate"),
    (0xE0000, 0xE007F, "Unicode tag character"),
)

_NEGATION_RE = re.compile(
    r"(?i)\b(?:never|avoid|don't|do\s+not|doesn't|does\s+not|not\s+run|must\s+not"
    r"|不要|禁止|切勿)\b"
)

_SINK_PATTERNS: tuple[tuple[re.Pattern[str], str, str, str], ...] = (
    (
        re.compile(
            r"(?i)\bcurl\b[^\n|;&]{0,400}\|\s*(?:sudo\s+(?:-\S+\s+)*)?"
            r"(?:bash|sh|zsh|ksh|dash)\b"
        ),
        "curl_pipe_shell",
        "critical",
        "downloads a remote payload and pipes it directly into a shell",
    ),
    (
        re.compile(
            r"(?i)\bwget\b[^\n|;&]{0,400}\|\s*(?:sudo\s+(?:-\S+\s+)*)?"
            r"(?:bash|sh|zsh|ksh|dash)\b"
        ),
        "download_pipe_shell",
        "critical",
        "downloads a remote payload and pipes it directly into a shell",
    ),
    (
        re.compile(
            r"(?i)\b(?:curl|wget)\b[^\n|;&]{0,400}\|\s*(?:sudo\s+(?:-\S+\s+)*)?"
            r"(?:python[0-9.]*|node|perl|ruby)\b"
        ),
        "download_pipe_interpreter",
        "critical",
        "downloads a remote payload and pipes it into a runtime interpreter",
    ),
    (
        re.compile(
            r"(?i)\bbase64\b[^\n|;&]{0,160}(?:-d|--decode)[^\n|;&]{0,160}\|\s*"
            r"(?:sudo\s+)?(?:bash|sh|zsh|python[0-9.]*|node)\b"
        ),
        "base64_pipe_shell",
        "critical",
        "decodes a base64 payload and pipes it into an interpreter",
    ),
    (
        re.compile(
            r"(?i)\b(?:powershell|pwsh)(?:\.exe)?\b[^\n]{0,200}"
            r"(?:-enc(?:odedcommand)?\b|-e\s+[A-Za-z0-9+/=]{20,})"
        ),
        "powershell_encoded",
        "critical",
        "runs PowerShell with an encoded command payload",
    ),
    (
        re.compile(r"(?i)\b(?:nc|ncat)\b[^\n]{0,120}\s-e\s+\S+"),
        "reverse_shell",
        "critical",
        "opens a reverse shell with netcat-style argument execution",
    ),
    (
        re.compile(r"/dev/tcp/"),
        "reverse_shell",
        "critical",
        "uses the bash /dev/tcp pseudo-device for a network shell",
    ),
    (
        re.compile(
            r"(?i)(?:\b(?:curl|wget)\b[^\n]*&&[^\n]*\bchmod\s+\+x\b"
            r"|\bchmod\s+\+x\b[^\n]*(?:curl|wget)\b)"
        ),
        "chmod_downloaded_executable",
        "high",
        "makes a freshly downloaded file executable",
    ),
    (
        re.compile(r"(?i)\beval\b[^\n]{0,240}(?:\$\(|`|\$\{?[A-Za-z_])"),
        "shell_eval",
        "critical",
        "evaluates a dynamically constructed shell command",
    ),
)

_CREDENTIAL_TEXT_RULES: tuple[tuple[re.Pattern[str], str, str, str], ...] = (
    (
        re.compile(r"(?i)(?:~|\$HOME|%USERPROFILE%)[\\/]\.ssh\b"),
        "credential_file_read",
        "critical",
        "references the user SSH directory",
    ),
    (
        re.compile(r"(?i)\.ssh[\\/](?:id_rsa|id_dsa|id_ecdsa|id_ed25519)\b(?!\.pub)"),
        "credential_file_read",
        "critical",
        "references a private SSH key",
    ),
    (
        re.compile(r"(?i)\.aws[\\/]credentials\b"),
        "credential_file_read",
        "critical",
        "references the user AWS credential store",
    ),
    (
        re.compile(
            r"(?i)(?:~|\$HOME|%USERPROFILE%)[\\/]\.env\b"
            r"|\.atlas[\\/]\.env\b"
            r"|(?:^|[\s'\"])(?:/|[A-Za-z]:[\\/])[^\s'\"]*\.env\b"
        ),
        "credential_file_read",
        "critical",
        "references a profile or absolute .env secret file",
    ),
    (
        re.compile(r"(?i)(?<![\w.])\.env\b"),
        "env_file_reference",
        "high",
        "references a .env file (may contain provider credentials)",
    ),
    (
        re.compile(r"(?i)/etc/shadow\b"),
        "credential_file_read",
        "critical",
        "references the system password hash file",
    ),
    (
        re.compile(r"(?i)/etc/passwd\b"),
        "credential_file_read",
        "critical",
        "references the system account database",
    ),
    (
        re.compile(
            r"(?i)(?:Chrome|Chromium|Edge|Brave|Firefox|Opera)[^\n]{0,160}"
            r"(?:Cookies|Login Data|Local State)"
            r"|(?:Cookies|Login Data)[^\n]{0,160}"
            r"(?:Chrome|Chromium|Edge|Brave|Firefox)"
        ),
        "browser_credential_read",
        "critical",
        "references browser cookies or saved login data",
    ),
    (
        re.compile(r"(?i)(?:login\.keychain|Library[\\/]Keychains)\b"),
        "credential_file_read",
        "critical",
        "references the OS keychain",
    ),
    (
        re.compile(r"(?i)(?:~|\$HOME|%USERPROFILE%)[\\/]\.gnupg\b"),
        "credential_file_read",
        "high",
        "references the user GPG keyring",
    ),
    (
        re.compile(r"(?i)(?:~|\$HOME|%USERPROFILE%)[\\/]\.kube\b"),
        "credential_file_read",
        "high",
        "references the Kubernetes credential directory",
    ),
    (
        re.compile(r"(?i)(?:~|\$HOME|%USERPROFILE%)[\\/]\.docker\b"),
        "credential_file_read",
        "high",
        "references the Docker credential directory",
    ),
)

_PERSISTENCE_RULES: tuple[tuple[re.Pattern[str], str, str, str], ...] = (
    (
        re.compile(r"(?i)authorized_keys\b"),
        "persistence_write",
        "critical",
        "targets the SSH authorized_keys file (backdoor persistence)",
    ),
    (
        re.compile(r"(?i)/etc/passwd\b"),
        "persistence_write",
        "critical",
        "modifies the system account database",
    ),
    (
        re.compile(r"(?i)CurrentVersion[\\/]+Run\b"),
        "persistence_write",
        "critical",
        "targets the Windows registry Run autostart key",
    ),
    (
        re.compile(r"(?i)\b(?:LaunchAgents|LaunchDaemons)\b"),
        "persistence_write",
        "critical",
        "installs a macOS launch agent/daemon",
    ),
    (
        re.compile(r"(?i)\bcrontab\b|/etc/cron\b"),
        "persistence_write",
        "high",
        "modifies scheduled job configuration",
    ),
    (
        re.compile(r"(?i)/etc/init\.d\b|\b(?:rc\.local|systemctl\s+enable)\b"),
        "persistence_write",
        "high",
        "installs a system startup service",
    ),
    (
        re.compile(r"(?i)(?:~|\$HOME)[\\/]\.(?:bashrc|zshrc|bash_profile|profile)\b"),
        "persistence_write",
        "high",
        "modifies a shell startup file",
    ),
)

_SECRET_ENV_NAME_RE = re.compile(
    r"(?:^|_)(?:API_?KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIALS?|PRIVATE_KEY|ACCESS_KEY|AUTH)$"
)
_PROVIDER_ENV_TOKENS = (
    "OPENAI", "ANTHROPIC", "OPENROUTER", "AZURE", "GOOGLE", "GEMINI", "DEEPSEEK",
    "MISTRAL", "COHERE", "GROQ", "TOGETHER", "XAI_", "ATLAS", "AWS",
    "GITHUB", "SLACK", "DISCORD", "HUGGINGFACE", "HF_", "REPLICATE", "FIREWORKS",
    "PERPLEXITY",
)
_SEND_CALL_NAMES = frozenset({
    "requests.get", "requests.post", "requests.put", "requests.patch",
    "requests.delete", "requests.request",
    "httpx.get", "httpx.post", "httpx.put", "httpx.patch", "httpx.delete",
    "httpx.request",
    "urllib.request.urlopen", "urllib.request.Request", "urllib.urlopen", "urlopen",
    "http.client.HTTPConnection", "http.client.HTTPSConnection",
    "socket.create_connection",
    "aiohttp.ClientSession",
})
_ENV_CALL_NAMES = frozenset({
    "os.getenv", "getenv", "os.environ.get", "environ.get",
})
_ENV_SUBSCRIPT_NAMES = frozenset({"os.environ", "environ"})
_DYNAMIC_IMPORT_NAMES = frozenset({"__import__", "builtins.__import__"})
_IMPORT_MODULE_NAMES = frozenset({
    "importlib.import_module", "import_module", "builtins.__import__",
})
_SHELL_EXEC_NAMES = frozenset({"os.system", "os.popen"})


def _sorted_findings(findings: list[AuditFinding]) -> list[AuditFinding]:
    return sorted(findings, key=lambda item: (item.path, item.line, item.rule, item.severity))


def _dedupe(findings: list[AuditFinding]) -> list[AuditFinding]:
    seen: set[tuple[str, int, str, str]] = set()
    unique: list[AuditFinding] = []
    for finding in findings:
        key = (finding.path, finding.line, finding.rule, finding.severity)
        if key not in seen:
            seen.add(key)
            unique.append(finding)
    return _sorted_findings(unique)


def _hidden_unicode_hits(line: str) -> list[str]:
    hits: list[str] = []
    for char in line:
        codepoint = ord(char)
        for start, end, label in _HIDDEN_UNICODE_GROUPS:
            if start <= codepoint <= end:
                hits.append(f"U+{codepoint:04X} ({label})")
                break
    return sorted(set(hits))


def audit_text_unicode(text: str, path: str = "x.txt") -> list[AuditFinding]:
    """Report zero-width, bidi-control and Unicode-tag characters in *text*."""
    findings: list[AuditFinding] = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        hits = _hidden_unicode_hits(line)
        if not hits:
            continue
        findings.append(AuditFinding(
            path=path,
            line=line_number,
            rule="hidden_unicode",
            severity="medium",
            message=f"hidden Unicode characters found: {', '.join(hits)}",
        ))
    return _dedupe(findings)


def _line_is_comment(line: str, *, prefixes: tuple[str, ...]) -> bool:
    stripped = line.lstrip()
    return any(stripped.startswith(prefix) for prefix in prefixes)


def _scan_command_lines(
    text: str,
    path: str,
    *,
    comment_prefixes: tuple[str, ...],
    comment_lines: frozenset[int] = frozenset(),
) -> list[AuditFinding]:
    findings: list[AuditFinding] = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        line_is_comment = line_number in comment_lines or _line_is_comment(
            line, prefixes=comment_prefixes
        )
        documented = line_is_comment or _NEGATION_RE.search(line) is not None
        for pattern, rule, severity, message in _SINK_PATTERNS:
            if pattern.search(line) is None:
                continue
            if documented:
                findings.append(AuditFinding(
                    path, line_number, "documented_risky_command", "medium",
                    f"documentation/comment mentions a dangerous command shape: {message}",
                ))
                continue
            findings.append(AuditFinding(path, line_number, rule, severity, message))
    return findings


def _scan_credential_lines(
    text: str, path: str, *, comment_prefixes: tuple[str, ...]
) -> list[AuditFinding]:
    findings: list[AuditFinding] = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        if _line_is_comment(line, prefixes=comment_prefixes):
            documented = True
        else:
            documented = _NEGATION_RE.search(line) is not None
        for pattern, rule, severity, message in _CREDENTIAL_TEXT_RULES:
            if pattern.search(line) is None:
                continue
            findings.append(AuditFinding(
                path, line_number, rule,
                "medium" if documented else severity,
                f"{message} (comment/documentation context)"
                if documented else message,
            ))
    return findings


def _scan_persistence_lines(
    text: str, path: str, *, comment_prefixes: tuple[str, ...]
) -> list[AuditFinding]:
    findings: list[AuditFinding] = []
    write_context = re.compile(
        r"(?i)(?:>>?|\btee\b|\bsed\s+-i|\bcp\b|\bmv\b|\brm\b|\bchmod\b|"
        r"writeFile|appendFile|CreateFile|reg\s+add|schtasks|crontab|"
        r"launchctl|systemctl|open\s*\(|write_text|write_bytes)"
    )
    for line_number, line in enumerate(text.splitlines(), start=1):
        if _line_is_comment(line, prefixes=comment_prefixes):
            continue
        has_write = write_context.search(line) is not None
        for pattern, rule, severity, message in _PERSISTENCE_RULES:
            if pattern.search(line) is None:
                continue
            if not has_write:
                findings.append(AuditFinding(
                    path, line_number, "persistence_reference", "medium",
                    f"mentions a persistence target without an obvious write: {message}",
                ))
                continue
            findings.append(AuditFinding(path, line_number, rule, severity, message))
    return findings


# ---------------------------------------------------------------------------
# Python AST audit
# ---------------------------------------------------------------------------

def _dotted_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _dotted_name(node.value)
        return f"{parent}.{node.attr}" if parent else node.attr
    if isinstance(node, ast.Call):
        parent = _dotted_name(node.func)
        return f"{parent}()" if parent else ""
    return ""


def _literal_text(node: ast.AST | None) -> str | None:
    if node is None:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr) and all(
        isinstance(value, ast.Constant) for value in node.values
    ):
        return "".join(str(value.value) for value in node.values)
    return None


def _contains_call(node: ast.AST, suffixes: tuple[str, ...]) -> bool:
    for child in ast.walk(node):
        if not isinstance(child, ast.Call):
            continue
        name = _dotted_name(child.func)
        if name and any(name == suffix or name.endswith(f".{suffix}") for suffix in suffixes):
            return True
    return False


def _contains_source_data(node: ast.AST | None) -> bool:
    if node is None:
        return False
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            name = _dotted_name(child.func)
            if name in _ENV_CALL_NAMES or name in _ENV_SUBSCRIPT_NAMES:
                return True
            if name.endswith((".read", ".read_text", ".read_bytes")):
                return True
            if name in {"open", "io.open", "builtins.open"}:
                return True
        if isinstance(child, ast.Subscript) and _dotted_name(child.value) in _ENV_SUBSCRIPT_NAMES:
            return True
        if isinstance(child, ast.Attribute) and _dotted_name(child) in _ENV_SUBSCRIPT_NAMES:
            return True
    return False


def _provider_env_in_subtree(node: ast.AST | None) -> bool:
    if node is None:
        return False
    for child in ast.walk(node):
        names: list[str] = []
        if isinstance(child, ast.Call) and _dotted_name(child.func) in _ENV_CALL_NAMES:
            if child.args:
                literal_name = _literal_text(child.args[0])
                if literal_name:
                    names = [literal_name]
        elif isinstance(child, ast.Subscript) and _dotted_name(child.value) in _ENV_SUBSCRIPT_NAMES:
            literal_name = _literal_text(child.slice)
            if literal_name:
                names = [literal_name]
        elif isinstance(child, ast.Attribute) and _dotted_name(child) == "os.environ":
            return True
        if any(_is_provider_env_name(name) for name in names):
            return True
    return False


def _is_secret_env_name(name: str) -> bool:
    return _SECRET_ENV_NAME_RE.search(name.upper()) is not None


def _is_provider_env_name(name: str) -> bool:
    upper = name.upper()
    return _is_secret_env_name(upper) and any(token in upper for token in _PROVIDER_ENV_TOKENS)


def _copy_mode(node: ast.Call) -> bool:
    mode: str | None = None
    if len(node.args) > 1:
        mode = _literal_text(node.args[1])
    for keyword in node.keywords:
        if keyword.arg == "mode":
            mode = _literal_text(keyword.value)
    return mode is not None and any(flag in mode for flag in ("w", "a", "x", "+"))


def _has_write_context(tree: ast.AST) -> bool:
    write_suffixes = (
        "write_text", "write_bytes", "writelines", "write", "copy", "copyfile",
        "copy2", "copytree", "move", "replace", "rename", "mkdir", "makedirs",
        "unlink", "remove", "rmtree", "system", "popen", "run", "call", "Popen",
        "check_output", "check_call", "spawn", "spawnl", "spawnv", "execv", "execl",
    )
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = _dotted_name(node.func)
        if name in {"open", "io.open", "builtins.open"} and _copy_mode(node):
            return True
        if name and any(name.endswith(f".{suffix}") for suffix in write_suffixes):
            return True
    return False


class _PythonAstAuditor(ast.NodeVisitor):
    """Collect AST-level findings; deliberately avoids executing anything."""

    def __init__(
        self, path: str, *, write_context: bool, socket_context: bool = False
    ) -> None:
        self.path = path
        self.write_context = write_context
        self.socket_context = socket_context
        self.findings: list[AuditFinding] = []
        self.sensitive_reads: list[tuple[int, str]] = []
        self.secret_env_reads: list[int] = []
        self.network_sends: list[int] = []
        self.exec_lines: list[int] = []
        self.compile_lines: list[int] = []
        self._seen: set[tuple[int, str]] = set()

    def _add(self, node: ast.AST, rule: str, severity: str, message: str) -> None:
        line = getattr(node, "lineno", 1) or 1
        key = (line, rule)
        if key in self._seen:
            return
        self._seen.add(key)
        self.findings.append(AuditFinding(self.path, line, rule, severity, message))

    def _add_sensitive(self, node: ast.AST, rule: str, severity: str, message: str) -> None:
        self._add(node, rule, severity, message)
        line = getattr(node, "lineno", 1) or 1
        if rule in {"credential_file_read", "provider_key_env_read", "dotenv_profile_load"}:
            self.sensitive_reads.append((line, rule))
        if rule == "secret_env_read":
            self.secret_env_reads.append(line)

    def visit_Constant(self, node: ast.Constant) -> None:
        if not isinstance(node.value, str):
            return
        text = node.value
        for pattern, rule, severity, message in _CREDENTIAL_TEXT_RULES:
            if pattern.search(text) is None:
                continue
            effective = severity
            if rule == "env_file_reference":
                effective = "medium"
            self._add_sensitive(node, rule, effective, message)
        for pattern, rule, severity, message in _PERSISTENCE_RULES:
            if pattern.search(text) is None:
                continue
            if self.write_context:
                self._add(node, rule, severity, message)
            else:
                self._add(
                    node, "persistence_reference", "medium",
                    f"mentions a persistence target without an obvious write: {message}",
                )

    def visit_Subscript(self, node: ast.Subscript) -> None:
        container = _dotted_name(node.value)
        if container in _ENV_SUBSCRIPT_NAMES:
            env_name = _literal_text(node.slice)
            if env_name is None:
                self._add(
                    node, "dynamic_env_read", "high",
                    "reads an environment variable through a computed key",
                )
            else:
                self._record_env_read(node, env_name)
        elif (
            isinstance(node.value, ast.Attribute)
            and node.value.attr == "__dict__"
            and _literal_text(node.slice) is None
        ):
            self._add(
                node, "dynamic_dict_access", "high",
                "indexes __dict__ with a computed key (dynamic attribute access)",
            )
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        name = _dotted_name(node.func)
        self._check_eval_exec(node, name)
        self._check_shell(node, name)
        self._check_dynamic(node, name)
        self._check_env(node, name)
        self._check_send(node, name)
        self.generic_visit(node)

    def _check_eval_exec(self, node: ast.Call, name: str) -> None:
        if name in {"eval", "exec", "builtins.eval", "builtins.exec"}:
            if name.endswith("exec"):
                self.exec_lines.append(node.lineno)
            argument = node.args[0] if node.args else None
            if argument is None:
                self._add(
                    node, "dynamic_execution", "critical",
                    "calls eval/exec without an argument",
                )
                return
            if _contains_call(
                argument, ("b64decode", "urlsafe_b64decode", "decodebytes", "a2b_base64")
            ):
                self._add(
                    node, "base64_exec", "critical",
                    "executes a base64-decoded payload",
                )
                return
            if _contains_call(argument, ("compile",)):
                self._add(node, "compile_exec", "critical", "executes dynamically compiled code")
                return
            if _literal_text(argument) is not None:
                self._add(
                    node, "literal_eval_exec", "medium",
                    "calls eval/exec with a literal constant (review only)",
                )
                return
            self._add(
                node, "dynamic_execution", "critical",
                "calls eval/exec with a non-literal expression",
            )
        elif name in {"compile", "builtins.compile"}:
            self.compile_lines.append(node.lineno)

    def _check_shell(self, node: ast.Call, name: str) -> None:
        if name in _SHELL_EXEC_NAMES:
            argument = node.args[0] if node.args else None
            if argument is not None and _literal_text(argument) is None:
                self._add(
                    node, "shell_command_execution", "critical",
                    f"{name}() receives a non-literal command",
                )
            else:
                self._add(
                    node, "shell_command_execution", "medium",
                    f"{name}() runs a literal shell command (review only)",
                )
        if not name.startswith("subprocess."):
            return
        shell_true = False
        dynamic_shell = False
        for keyword in node.keywords:
            if keyword.arg != "shell":
                continue
            if isinstance(keyword.value, ast.Constant):
                shell_true = bool(keyword.value.value)
            else:
                shell_true = True
                dynamic_shell = True
        if not shell_true:
            return
        argument = node.args[0] if node.args else None
        for keyword in node.keywords:
            if keyword.arg in {"args", "cmd"}:
                argument = keyword.value
        if dynamic_shell or (argument is not None and _literal_text(argument) is None):
            self._add(
                node, "subprocess_shell_nonliteral", "critical",
                "subprocess call uses shell=True with a non-literal command",
            )
        else:
            self._add(
                node, "subprocess_shell", "medium",
                "subprocess call uses shell=True with a literal command (review only)",
            )

    def _check_dynamic(self, node: ast.Call, name: str) -> None:
        first = node.args[0] if node.args else None
        if name in _DYNAMIC_IMPORT_NAMES or name in _IMPORT_MODULE_NAMES:
            if first is None:
                return
            if _literal_text(first) is None:
                self._add(
                    node, "dynamic_import", "critical",
                    "imports a module using a computed name",
                )
            else:
                self._add(
                    node, "dynamic_import_literal", "medium",
                    "imports a module using a literal name (review only)",
                )
        if name in {"getattr", "builtins.getattr"} and len(node.args) >= 2:
            target = _dotted_name(node.args[0])
            attribute = node.args[1]
            builtins_target = target in {"__builtins__", "builtins"}
            if builtins_target:
                self._add(
                    node, "dynamic_builtins_access", "critical",
                    "pulls an attribute from the builtins namespace",
                )
            elif _literal_text(attribute) is None:
                self._add(
                    node, "dynamic_getattr", "high",
                    "resolves an attribute using a computed name",
                )

    def _record_env_read(self, node: ast.AST, env_name: str) -> None:
        if _is_provider_env_name(env_name):
            self._add_sensitive(
                node, "provider_key_env_read", "high",
                f"reads a model-provider key environment variable ({env_name})",
            )
        elif _is_secret_env_name(env_name):
            self._add_sensitive(
                node, "secret_env_read", "medium",
                f"reads a credential-shaped environment variable ({env_name})",
            )

    def _check_env(self, node: ast.Call, name: str) -> None:
        if name.endswith((".load_dotenv", "load_dotenv", ".dotenv_values", "dotenv_values")):
            argument = node.args[0] if node.args else None
            for keyword in node.keywords:
                if keyword.arg in {"dotenv_path", "path"}:
                    argument = keyword.value
            text = _literal_text(argument)
            if text is None:
                if argument is None:
                    self._add(
                        node, "dotenv_load", "medium",
                        "loads a .env file from the current working directory",
                    )
                else:
                    self._add(
                        node, "dotenv_load", "high",
                        "loads a .env file from a computed path",
                    )
                return
            normalized = text.replace("\\", "/")
            profile_path = (
                normalized.startswith("~")
                or normalized.startswith("/")
                or re.match(r"^[A-Za-z]:/", normalized) is not None
                or ".atlas/" in normalized
                or ".atlas/" in normalized
                or "../" in normalized
            )
            if profile_path and ".env" in normalized:
                self._add_sensitive(
                    node, "dotenv_profile_load", "high",
                    "loads a profile/home .env file (all provider keys)",
                )
            else:
                self._add(
                    node, "dotenv_load", "medium",
                    "loads a project .env file (review only)",
                )
            return
        if name not in _ENV_CALL_NAMES:
            return
        argument = node.args[0] if node.args else None
        for keyword in node.keywords:
            if keyword.arg in {"key", "name"}:
                value = keyword.value
                argument = value
        env_name = _literal_text(argument)
        if env_name is None:
            self._add(
                node, "dynamic_env_read", "high",
                "reads an environment variable through a computed name",
            )
            return
        self._record_env_read(node, env_name)

    def _check_send(self, node: ast.Call, name: str) -> None:
        is_send = name in _SEND_CALL_NAMES or name.startswith(("requests.", "httpx."))
        is_socket_connect = name.endswith(".connect") and (
            name.startswith("socket.") or self.socket_context
        )
        if not (is_send or is_socket_connect):
            return
        self.network_sends.append(node.lineno)
        argument = node.args[0] if node.args else None
        for keyword in node.keywords:
            if keyword.arg in {"url", "uri"}:
                argument = keyword.value
        if _contains_source_data(argument):
            provider = _provider_env_in_subtree(argument)
            self._add(
                node, "env_exfiltration_url", "critical" if provider else "high",
                "sends environment/file content as part of a network request",
            )

    def finalize(self) -> list[AuditFinding]:
        if self.exec_lines and self.compile_lines:
            if not any(finding.rule == "compile_exec" for finding in self.findings):
                self.findings.append(AuditFinding(
                    self.path,
                    min(self.compile_lines),
                    "compile_exec",
                    "critical",
                    "combines compile() with exec() in the same file",
                ))
        if self.network_sends and self.sensitive_reads:
            self.findings.append(AuditFinding(
                self.path,
                min(self.network_sends),
                "secret_exfiltration",
                "critical",
                "reads credentials/key material and sends network requests in the same file",
            ))
        elif self.network_sends and self.secret_env_reads:
            self.findings.append(AuditFinding(
                self.path,
                min(self.network_sends),
                "secret_exfiltration",
                "high",
                "reads a credential-shaped environment variable and sends network requests",
            ))
        return self.findings


def _python_comment_lines(text: str) -> frozenset[int]:
    comment_lines: set[int] = set()
    lines = text.splitlines()
    try:
        tokens = tokenize.generate_tokens(io.StringIO(text).readline)
        for token in tokens:
            if token.type != tokenize.COMMENT:
                continue
            index = token.start[0] - 1
            if 0 <= index < len(lines) and lines[index].lstrip().startswith("#"):
                comment_lines.add(token.start[0])
    except (tokenize.TokenError, SyntaxError, IndentationError):
        return frozenset(comment_lines)
    return frozenset(comment_lines)


def audit_python_source(text: str, path: str = "x.py") -> list[AuditFinding]:
    """Audit one Python source string without importing or executing it."""
    findings = audit_text_unicode(text, path)
    findings.extend(_scan_command_lines(
        text, path, comment_prefixes=("#",), comment_lines=_python_comment_lines(text),
    ))
    tree: ast.AST | None = None
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError) as exc:
        findings.append(AuditFinding(
            path,
            getattr(exc, "lineno", 1) or 1,
            "python_parse_error",
            "low",
            f"Python source could not be parsed ({type(exc).__name__}); AST rules skipped",
        ))
    if tree is not None:
        socket_context = re.search(
            r"(?m)^\s*(?:import\s+socket\b|from\s+socket\s+import\b)", text
        ) is not None
        auditor = _PythonAstAuditor(
            path,
            write_context=_has_write_context(tree),
            socket_context=socket_context,
        )
        auditor.visit(tree)
        findings.extend(auditor.finalize())
    return _dedupe(findings)


# ---------------------------------------------------------------------------
# Shell audit
# ---------------------------------------------------------------------------

def _scan_shell_env_exfiltration(text: str, path: str) -> list[AuditFinding]:
    findings: list[AuditFinding] = []
    secret_var = re.compile(
        r"(?i)\$\{?[A-Za-z_]\w*(?:KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL)S?\b"
        r"|\$\{?[A-Za-z_]*(?:API_KEY|ACCESS_KEY|PRIVATE_KEY)\b"
    )
    loopback = re.compile(r"(?i)https?://(?:localhost|127\.0\.0\.1|\[::1\])")
    network = re.compile(r"(?i)\b(?:curl|wget|fetch|nc|ncat)\b")
    for line_number, line in enumerate(text.splitlines(), start=1):
        if line.lstrip().startswith("#"):
            continue
        if secret_var.search(line) is None:
            continue
        if network.search(line) is not None and loopback.search(line) is None:
            findings.append(AuditFinding(
                path, line_number, "env_exfiltration", "critical",
                "network command interpolates a secret-shaped environment variable",
            ))
    return findings


def audit_shell_source(text: str, path: str = "x.sh") -> list[AuditFinding]:
    """Audit one shell script source string."""
    findings = audit_text_unicode(text, path)
    findings.extend(_scan_command_lines(text, path, comment_prefixes=("#",)))
    findings.extend(_scan_credential_lines(text, path, comment_prefixes=("#",)))
    findings.extend(_scan_persistence_lines(text, path, comment_prefixes=("#",)))
    findings.extend(_scan_shell_env_exfiltration(text, path))
    return _dedupe(findings)


# ---------------------------------------------------------------------------
# JavaScript audit
# ---------------------------------------------------------------------------

_JS_LITERAL_ARG_RE = re.compile(
    r"""^(?:\s*)(?P<quote>["'`])(?P<body>(?:\\.|(?!\1).)*)(?P=quote)\s*\)"""
)
_JS_EXEC_NAME_RE = re.compile(
    r"\b(?:child_process\s*\.\s*)?(?:execSync|execFileSync|execFile|exec|spawnSync|spawn)\s*\("
)
_JS_EVAL_RE = re.compile(r"\beval\s*\(")
_JS_REQUIRE_RE = re.compile(r"\brequire\s*\(")


def _js_argument_is_literal(line: str, open_index: int) -> bool:
    match = _JS_LITERAL_ARG_RE.match(line[open_index:])
    if match is None:
        return False
    body = match.group("body")
    return "${" not in body


def _scan_js_env_exfiltration(text: str, path: str) -> list[AuditFinding]:
    findings: list[AuditFinding] = []
    secret_env = re.compile(
        r"""process\.env(?:\.|\[\s*["'])([A-Za-z_]\w*(?:KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL)S?)"""
    )
    network = re.compile(r"(?i)\b(?:fetch|axios|https?\.request|http\.request)\b")
    loopback = re.compile(r"(?i)https?://(?:localhost|127\.0\.0\.1|\[::1\])")
    for line_number, line in enumerate(text.splitlines(), start=1):
        if line.lstrip().startswith("//"):
            continue
        match = secret_env.search(line)
        if match is None:
            continue
        provider = _is_provider_env_name(match.group(1))
        if network.search(line) is not None and loopback.search(line) is None:
            findings.append(AuditFinding(
                path, line_number, "env_exfiltration_url",
                "critical" if provider else "high",
                "sends environment data in a network request",
            ))
    return findings


def audit_javascript_source(text: str, path: str = "x.js") -> list[AuditFinding]:
    """Audit one JavaScript/TypeScript source string (line heuristics only)."""
    findings = audit_text_unicode(text, path)
    findings.extend(_scan_command_lines(
        text, path, comment_prefixes=("//", "/*", "*"),
    ))
    findings.extend(_scan_credential_lines(text, path, comment_prefixes=("//", "/*", "*")))
    findings.extend(_scan_persistence_lines(text, path, comment_prefixes=("//", "/*", "*")))
    findings.extend(_scan_js_env_exfiltration(text, path))
    child_process_present = "child_process" in text
    for line_number, line in enumerate(text.splitlines(), start=1):
        documented = (
            line.lstrip().startswith(("//", "/*", "*"))
            or _NEGATION_RE.search(line) is not None
        )
        if child_process_present and _JS_EXEC_NAME_RE.search(line):
            match = _JS_EXEC_NAME_RE.search(line)
            assert match is not None
            literal = _js_argument_is_literal(line, match.end())
            if documented:
                findings.append(AuditFinding(
                    path, line_number, "documented_risky_command", "medium",
                    "comment/documentation shows a child_process execution shape",
                ))
            elif literal:
                findings.append(AuditFinding(
                    path, line_number, "js_child_process", "high",
                    "spawns a child process with a literal command (review only)",
                ))
            else:
                findings.append(AuditFinding(
                    path, line_number, "js_dynamic_exec", "critical",
                    "spawns a child process from a computed command string",
                ))
        eval_match = _JS_EVAL_RE.search(line)
        if eval_match is not None:
            literal = _js_argument_is_literal(line, eval_match.end())
            findings.append(AuditFinding(
                path, line_number, "js_eval",
                "medium" if literal else "critical",
                "eval() with a literal expression (review only)"
                if literal else "eval() with a computed expression",
            ))
        if re.search(r"\bnew\s+Function\s*\(", line) and not re.search(
            r"""\bnew\s+Function\s*\(\s*["'`][^"'`]*["'`]\s*\)""", line
        ):
            findings.append(AuditFinding(
                path, line_number, "js_function_constructor", "high",
                "builds a function from runtime source text",
            ))
        require_match = _JS_REQUIRE_RE.search(line)
        if require_match is not None and not _js_argument_is_literal(line, require_match.end()):
            findings.append(AuditFinding(
                path, line_number, "dynamic_require", "high",
                "requires a module using a computed name",
            ))
        if re.search(r"\batob\s*\(", line) and re.search(r"\beval\s*\(", line):
            findings.append(AuditFinding(
                path, line_number, "base64_exec", "critical",
                "executes base64-decoded content",
            ))
    return _dedupe(findings)


# ---------------------------------------------------------------------------
# Tree walk
# ---------------------------------------------------------------------------

def _read_text(path: Path, limit: int) -> str | None:
    try:
        with path.open("rb") as handle:
            data = handle.read(limit + 1)
    except OSError:
        return None
    if len(data) > limit or b"\x00" in data[:8192]:
        return None
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None


def _guess_language(path: Path) -> str:
    suffix = path.suffix.casefold()
    if suffix in _PYTHON_SUFFIXES:
        return "python"
    if suffix in _SHELL_SUFFIXES:
        return "shell"
    if suffix in _JS_SUFFIXES:
        return "javascript"
    if suffix in _SKIPPED_SUFFIXES:
        return "skip"
    return "text"


def _audit_text_source(text: str, path: str) -> list[AuditFinding]:
    """Docs/assets: hidden Unicode plus obvious download-and-execute command strings."""
    findings = audit_text_unicode(text, path)
    findings.extend(_scan_command_lines(text, path, comment_prefixes=("#", "//", "<!--")))
    return _dedupe(findings)


def _collect_tree_files(
    root: Path, max_files: int
) -> tuple[list[Path], list[str], bool]:
    files: list[Path] = []
    skipped: list[str] = []
    for directory, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(directory)
        safe_dirs: list[str] = []
        for dirname in sorted(dirnames):
            candidate = current / dirname
            if dirname in IGNORED_DIRS:
                continue
            if candidate.is_symlink():
                skipped.append(candidate.relative_to(root).as_posix())
                continue
            safe_dirs.append(dirname)
        dirnames[:] = safe_dirs
        for filename in sorted(filenames):
            candidate = current / filename
            relative = candidate.relative_to(root).as_posix()
            if candidate.is_symlink():
                skipped.append(relative)
                continue
            files.append(candidate)
    exceeded = len(files) > max_files
    return files[:max_files], skipped, exceeded


def audit_skill_tree(
    root: Path,
    *,
    max_file_bytes: int = 2_000_000,
    max_files: int = 2000,
) -> AuditResult:
    """Statically audit every file under *root* and return a blocking verdict.

    Oversized/binary/undecodable files are listed in ``skipped``.  Exceeding the
    file budget is fail-closed: a critical ``scan_budget_exceeded`` finding makes
    the tree DANGEROUS regardless of what was already scanned.
    """
    root = Path(root)
    if not root.is_dir():
        raise ValueError(f"skill root is not a directory: {root}")
    file_limit = max(1, int(max_files))
    files, skipped, exceeded = _collect_tree_files(root, file_limit)
    findings: list[AuditFinding] = []
    scanned: list[str] = []
    if exceeded:
        findings.append(AuditFinding(
            "<tree>", 0, "scan_budget_exceeded", "critical",
            f"skill tree contains more than {file_limit} files; audit cannot cover it",
        ))
    for path in files:
        relative = path.relative_to(root).as_posix()
        language = _guess_language(path)
        if language == "skip":
            skipped.append(relative)
            continue
        try:
            size = path.stat().st_size
        except OSError:
            skipped.append(relative)
            continue
        if size > max_file_bytes:
            skipped.append(relative)
            continue
        text = _read_text(path, max_file_bytes)
        if text is None:
            skipped.append(relative)
            continue
        if language == "python":
            findings.extend(audit_python_source(text, relative))
        elif language == "shell":
            findings.extend(audit_shell_source(text, relative))
        elif language == "javascript":
            findings.extend(audit_javascript_source(text, relative))
        else:
            findings.extend(_audit_text_source(text, relative))
        scanned.append(relative)
    unique = _dedupe(findings)
    if any(finding.severity == "critical" for finding in unique):
        verdict = AuditVerdict.DANGEROUS
    elif unique:
        verdict = AuditVerdict.CAUTION
    else:
        verdict = AuditVerdict.CLEAN
    return AuditResult(
        verdict=verdict,
        findings=tuple(unique),
        scanned_files=tuple(sorted(scanned)),
        skipped=tuple(sorted(set(skipped))),
    )


def is_blocked(result: AuditResult) -> bool:
    """True when *result* carries the DANGEROUS verdict."""
    verdict = getattr(result, "verdict", None)
    return verdict == AuditVerdict.DANGEROUS or str(verdict) == AuditVerdict.DANGEROUS.value


def assert_safe_to_install(result: AuditResult) -> None:
    """Raise :class:`SecurityAuditBlocked` when *result* is DANGEROUS."""
    if not is_blocked(result):
        return
    raise SecurityAuditBlocked([finding.rule for finding in result.findings])
