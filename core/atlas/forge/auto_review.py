"""Deterministic PR-diff AutoReview: structured findings plus queue/authorized publish modes.

DSH's experimental ``auto-review`` package is a tool-call authorization gate, not a PR
reviewer; PACK-48 follows the task-book product contract instead. The finding shape
reuses the severity and field contract of the existing ``atlas.review.engine`` while
adding the forge queue/publish path. No host write happens unless a caller explicitly
asks to publish and passes ``confirm=True``.
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from re import Pattern
from typing import Any

from atlas.forge.errors import ForgeError, ForgeErrorCode
from atlas.forge.models import (
    ChangeRequestRef,
    ForgeLineComment,
    PublicationReceipt,
    ReviewEvent,
    ReviewFinding,
)
from atlas.forge.provider import ForgeProvider
from atlas.forge.queue import ReviewQueue

try:  # Reuse the existing review contract without modifying atlas/review/**.
    from atlas.review.engine import SEVERITIES as _REVIEW_SEVERITIES
except (ImportError, AttributeError):  # pragma: no cover - only when review extras are absent
    _REVIEW_SEVERITIES = ("blocker", "major", "minor")

SEVERITIES: tuple[str, ...] = tuple(_REVIEW_SEVERITIES)


@dataclass(frozen=True)
class AutoReviewRule:
    """One deterministic finding rule applied to added diff lines."""

    rule_id: str
    severity: str
    title: str
    explanation: str
    suggestion: str
    pattern: Pattern[str]


DEFAULT_RULES: tuple[AutoReviewRule, ...] = (
    AutoReviewRule(
        rule_id="DANGEROUS_EVAL",
        severity="blocker",
        title="动态执行任意代码",
        explanation=(
            "eval/exec 会执行传入的任意字符串，"
            "若输入来自用户或远端数据将直接形成远程代码执行面。"
        ),
        suggestion=(
            "改用显式解析或白名单映射（如 ast.literal_eval、分发表），"
            "不要执行拼接后的字符串。"
        ),
        pattern=re.compile(r"\b(?:eval|exec)\s*\("),
    ),
    AutoReviewRule(
        rule_id="SHELL_TRUE",
        severity="blocker",
        title="subprocess 使用 shell=True",
        explanation="shell=True 会让参数经过系统 shell 解释，拼接的外部输入可导致命令注入。",
        suggestion="传入参数列表并保持 shell=False；需要管道时用 Python 组合多个进程。",
        pattern=re.compile(r"\bsubprocess\.(?:run|call|check_call|check_output|Popen)\s*\([^)\n]*\bshell\s*=\s*True"),
    ),
    AutoReviewRule(
        rule_id="OS_SYSTEM",
        severity="blocker",
        title="使用 os.system 执行命令",
        explanation="os.system 同样经过系统 shell，且返回值只保留退出码，难以安全处理外部参数。",
        suggestion="改用 subprocess.run([...], shell=False, check=True) 并以列表方式传参。",
        pattern=re.compile(r"\bos\.system\s*\("),
    ),
    AutoReviewRule(
        rule_id="HARDCODED_SECRET",
        severity="blocker",
        title="疑似硬编码凭据",
        explanation="源码中的密钥、令牌或密码会被提交到版本库并向所有可读仓库的人暴露。",
        suggestion="改为从环境变量或密钥存储读取，并立即轮换已经提交的凭据。",
        pattern=re.compile(
            r"(?i)\b(?:api[_-]?key|secret|token|password|passwd)\b\s*=\s*[\"'][^\"']{8,}[\"']"
        ),
    ),
    AutoReviewRule(
        rule_id="BARE_EXCEPT",
        severity="major",
        title="裸 except 吞掉所有异常",
        explanation=(
            "裸 except 会连同 KeyboardInterrupt/SystemExit 一起吞掉，"
            "掩盖真实失败并让排障失去线索。"
        ),
        suggestion="捕获明确异常类型，并在无法处理时重新抛出或记录结构化错误。",
        pattern=re.compile(r"^\s*except\s*:"),
    ),
    AutoReviewRule(
        rule_id="EXCEPT_PASS",
        severity="major",
        title="异常被静默忽略",
        explanation="except ...: pass 让失败不可见，调用方会误以为操作成功。",
        suggestion="至少记录错误并返回明确状态；可恢复的分支要写明恢复依据。",
        pattern=re.compile(r"^\s*except\s+(?:Exception\s*)?(?:as\s+\w+\s*)?:\s*pass\s*$"),
    ),
    AutoReviewRule(
        rule_id="UNSAFE_YAML_LOAD",
        severity="major",
        title="yaml.load 未指定安全 Loader",
        explanation="默认 Loader 可构造任意 Python 对象，解析不可信 YAML 会形成反序列化风险。",
        suggestion="使用 yaml.safe_load 或显式 SafeLoader。",
        pattern=re.compile(r"\byaml\.load\s*\("),
    ),
    AutoReviewRule(
        rule_id="DEBUG_PRINT",
        severity="minor",
        title="遗留调试输出",
        explanation="直接 print 会污染 CLI/服务输出，且可能把内部状态写进日志。",
        suggestion="改用项目 logger，或删除调试输出。",
        pattern=re.compile(r"^\s*print\s*\("),
    ),
    AutoReviewRule(
        rule_id="TODO_MARKER",
        severity="minor",
        title="遗留 TODO/FIXME",
        explanation="未完成的标记容易在合并后被遗忘，建议在合并前明确处理或建跟踪项。",
        suggestion="完成对应工作，或引用可跟踪的任务编号并说明剩余范围。",
        pattern=re.compile(r"\b(?:TODO|FIXME|XXX)\b"),
    ),
)


@dataclass(frozen=True)
class AutoReviewResult:
    """Outcome of one AutoReview pass."""

    mode: str
    findings: tuple[ReviewFinding, ...]
    comments: tuple[ForgeLineComment, ...]
    queue: ReviewQueue | None = None
    receipt: PublicationReceipt | None = None
    published: bool = False

    def to_dict(self) -> dict[str, Any]:
        body: dict[str, Any] = {
            "mode": self.mode,
            "published": self.published,
            "finding_count": len(self.findings),
            "findings": [finding.to_dict() for finding in self.findings],
            "comments": [comment.to_dict() for comment in self.comments],
            "receipt": self.receipt.to_dict() if self.receipt is not None else None,
            "queue": self.queue.snapshot() if self.queue is not None else None,
        }
        return body


def iter_added_lines(diff_text: str) -> Iterable[tuple[str, int, str]]:
    """Yield ``(path, new_line_number, content)`` for every added line of a unified diff."""
    path = ""
    new_line = 0
    in_hunk = False
    for raw in str(diff_text or "").splitlines():
        if raw.startswith("diff --git "):
            # GitLab's assembled patch (and Git's own) names both paths here; a
            # GitLab diff has no `+++ b/...` line of its own.
            match = re.match(r"^diff --git a/(.+?) b/(.+)$", raw)
            if match:
                path = match.group(2)
            in_hunk = False
            continue
        if raw.startswith("+++ "):
            candidate = raw[4:].split("\t", 1)[0].strip()
            if candidate == "/dev/null":
                path = ""
            else:
                path = candidate[2:] if candidate.startswith("b/") else candidate
            in_hunk = False
            continue
        if raw.startswith("--- "):
            in_hunk = False
            continue
        if raw.startswith("@@"):
            match = re.match(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", raw)
            if match:
                new_line = int(match.group(1))
                in_hunk = True
            continue
        if not in_hunk:
            continue
        if raw.startswith("+"):
            if path:
                yield path, new_line, raw[1:]
            new_line += 1
        elif raw.startswith("-"):
            continue
        elif raw.startswith(" "):
            new_line += 1
        elif raw.startswith("\\"):
            continue


def analyze_diff(
    diff_text: str,
    rules: tuple[AutoReviewRule, ...] | None = None,
) -> list[ReviewFinding]:
    """Apply the deterministic rules to added lines and return sorted structured findings."""
    selected = tuple(rules or DEFAULT_RULES)
    if not selected:
        return []
    findings: list[ReviewFinding] = []
    seen: set[tuple[str, int, str]] = set()
    for path, line, content in iter_added_lines(diff_text):
        for rule in selected:
            if rule.severity not in SEVERITIES:
                raise ForgeError(
                    ForgeErrorCode.INVALID_INPUT,
                    f"rule {rule.rule_id} uses unsupported severity {rule.severity!r}",
                )
            if not rule.pattern.search(content):
                continue
            key = (path, line, rule.rule_id)
            if key in seen:
                continue
            seen.add(key)
            findings.append(ReviewFinding(
                file=path,
                line=int(line),
                range=(int(line), int(line)),
                severity=rule.severity,
                title=rule.title,
                explanation=rule.explanation,
                evidence=content.strip()[:500],
                suggested_fix=rule.suggestion,
                rule_id=rule.rule_id,
            ))
    rank = {name: index for index, name in enumerate(SEVERITIES)}
    findings.sort(key=lambda item: (item.file, item.line, rank.get(item.severity, 99)))
    return findings


def findings_to_comments(findings: Iterable[ReviewFinding]) -> list[ForgeLineComment]:
    """Turn findings on added lines into new-side line comments."""
    comments: list[ForgeLineComment] = []
    for finding in findings:
        if finding.line < 1 or not finding.file:
            continue
        body = (
            f"**{finding.severity.upper()}** {finding.title}\n\n"
            f"{finding.explanation}\n\n"
            f"建议：{finding.suggested_fix or '请核实并修复该问题。'}"
        )
        comments.append(ForgeLineComment(
            path=finding.file,
            body=body,
            side="R",
            line=int(finding.line),
            start_line=int(finding.line),
        ))
    return comments


class AutoReviewEngine:
    """Read a diff, produce findings, then queue them or publish on explicit request."""

    def __init__(
        self,
        provider: ForgeProvider,
        *,
        rules: tuple[AutoReviewRule, ...] | None = None,
    ) -> None:
        self.provider = provider
        self.rules = tuple(rules or DEFAULT_RULES)

    def review(
        self,
        ref: ChangeRequestRef,
        *,
        diff_text: str | None = None,
        head_sha: str | None = None,
        mode: str = "queue",
        confirm: bool = False,
        summary: str | None = None,
    ) -> AutoReviewResult:
        selected_mode = str(mode or "queue").strip().lower()
        if selected_mode not in ("dry-run", "queue", "publish"):
            raise ForgeError(
                ForgeErrorCode.INVALID_INPUT,
                f"unsupported AutoReview mode: {mode}",
                details={"allowed": ["dry-run", "queue", "publish"]},
            )
        snapshot = self.provider.fetch(ref)
        if head_sha and snapshot.head_sha.lower() != str(head_sha).strip().lower():
            raise ForgeError(
                ForgeErrorCode.CONFLICT,
                "change request head moved before AutoReview started",
                details={"expected": str(head_sha), "actual": snapshot.head_sha},
            )
        actual_diff = diff_text if diff_text is not None else self.provider.diff(
            ref, head_sha=snapshot.head_sha,
        )
        findings = tuple(analyze_diff(actual_diff, self.rules))
        comments = tuple(findings_to_comments(findings))
        effective_summary = (
            str(summary) if summary is not None else _default_summary(findings)
        )
        if selected_mode == "dry-run":
            return AutoReviewResult(
                mode=selected_mode,
                findings=findings,
                comments=comments,
                published=False,
            )
        queue = ReviewQueue(
            provider=self.provider,
            ref=ref,
            head_sha=snapshot.head_sha,
            base_sha=snapshot.base_sha,
            summary=effective_summary,
            event=ReviewEvent.COMMENT,
        )
        if comments:
            queue.add_comments(list(comments))
        if selected_mode == "queue":
            return AutoReviewResult(
                mode=selected_mode,
                findings=findings,
                comments=comments,
                queue=queue,
                published=False,
            )
        if not confirm:
            raise ForgeError(
                ForgeErrorCode.CONFIRMATION_REQUIRED,
                "AutoReview publish mode requires explicit confirm=true authorization",
                details={"mode": selected_mode, "queue_id": queue.queue_id},
            )
        receipt = queue.publish(confirm=True)
        return AutoReviewResult(
            mode=selected_mode,
            findings=findings,
            comments=comments,
            queue=queue,
            receipt=receipt,
            published=True,
        )


def _default_summary(findings: tuple[ReviewFinding, ...]) -> str:
    if not findings:
        return "Atlas AutoReview 未发现问题"
    counts = {name: sum(1 for item in findings if item.severity == name) for name in SEVERITIES}
    detail = " / ".join(f"{name} {count}" for name, count in counts.items())
    return f"Atlas AutoReview 发现 {len(findings)} 处问题（{detail}）"
