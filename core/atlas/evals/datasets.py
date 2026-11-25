"""JSONL dataset primitives for Atlas evaluation runs.

An Atlas evaluation sample is either a full JSON object with at least
``{"id", "prompt"}`` (``id`` optional) or a bare string line that is the prompt
itself.  The **stable identity** of a sample is its explicit ``id`` when one is
present, otherwise ``sha256(prompt)`` — this lets a runner resume by content
instead of by a line index that may shift when rows are inserted.

The module is deliberately dependency-free (standard library plus
:mod:`atlas.atomic_io`) so CLI tools and tests can share the same loader
without pulling the agent runtime in.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from atlas.atomic_io import atomic_write_text

logger = logging.getLogger(__name__)

__all__ = [
    "DatasetError",
    "Sample",
    "append_jsonl",
    "load_jsonl",
    "prompt_digest",
    "sample_digest",
    "write_jsonl",
]


class DatasetError(ValueError):
    """A dataset row is malformed or two rows collide on identity."""


@dataclass(frozen=True, slots=True)
class Sample:
    """One evaluation prompt with a stable identity.

    ``payload`` preserves the original mapping for dict rows (extra fields such
    as expected output or tags survive a round trip); bare string rows carry an
    empty payload and serialize back to a prompt-only object.
    """

    sample_id: str
    prompt: str
    payload: Mapping[str, Any] = field(default_factory=dict)

    @property
    def content_digest(self) -> str:
        """sha256 of the prompt text: what a resume must compare to rerun edits."""
        return prompt_digest(self.prompt)

    def to_record(self) -> dict[str, Any]:
        """Serialize back to a JSON-ready object (extra fields preserved)."""
        if self.payload:
            return dict(self.payload)
        return {"prompt": self.prompt}


def prompt_digest(prompt: str) -> str:
    """Hex sha256 of ``prompt`` (UTF-8)."""
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()


def _coerce_sample(record: Any, line_no: int) -> Sample:
    if isinstance(record, str):
        prompt = record.strip()
        if not prompt:
            raise DatasetError(f"line {line_no}: empty prompt string")
        return Sample(sample_id=prompt_digest(prompt), prompt=record)
    if not isinstance(record, Mapping):
        raise DatasetError(
            f"line {line_no}: expected an object or a string, got {type(record).__name__}"
        )
    prompt = record.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise DatasetError(f"line {line_no}: missing or empty 'prompt' field")
    raw_id = record.get("id")
    if raw_id is None or (isinstance(raw_id, str) and not raw_id.strip()):
        sample_id = prompt_digest(prompt)
    elif isinstance(raw_id, (str, int)):
        sample_id = str(raw_id)
    else:
        raise DatasetError(f"line {line_no}: 'id' must be a string or integer")
    return Sample(sample_id=sample_id, prompt=prompt, payload=dict(record))


def load_jsonl(
    path: str | Path,
    *,
    allow_strings: bool = True,
    strict: bool = True,
    encoding: str = "utf-8-sig",
) -> list[Sample]:
    """Load every row of ``path`` into :class:`Sample` objects.

    Blank lines are skipped.  With ``strict`` (the default) malformed JSON or a
    row without a prompt raises :class:`DatasetError`; with ``strict=False`` the
    bad row is logged and skipped.  Duplicate identities always raise: a
    duplicated id makes resume and per-sample artifacts ambiguous.

    Raises:
        FileNotFoundError: ``path`` does not exist.
        DatasetError: a row is malformed or identities collide.
    """
    path = Path(path)
    samples: list[Sample] = []
    seen: dict[str, int] = {}
    with path.open("r", encoding=encoding, errors="replace") as handle:
        for line_no, raw_line in enumerate(handle, 1):
            line = raw_line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                # A plain-text prompt line is not valid JSON by design; only
                # object-looking lines are treated as broken JSON.
                if allow_strings and line[:1] not in "{[":
                    sample = _coerce_sample(line, line_no)
                elif strict:
                    raise DatasetError(f"line {line_no}: invalid JSON") from None
                else:
                    logger.warning("skipping invalid JSON dataset line %s in %s", line_no, path)
                    continue
            else:
                if isinstance(parsed, (int, float, bool)) or parsed is None:
                    if strict:
                        raise DatasetError(f"line {line_no}: unsupported scalar row")
                    logger.warning("skipping scalar dataset line %s in %s", line_no, path)
                    continue
                try:
                    sample = _coerce_sample(parsed, line_no)
                except DatasetError:
                    if strict:
                        raise
                    logger.warning("skipping invalid dataset line %s in %s", line_no, path)
                    continue
            first_line = seen.get(sample.sample_id)
            if first_line is not None:
                raise DatasetError(
                    f"duplicate sample id {sample.sample_id!r} on lines {first_line} and {line_no}"
                )
            seen[sample.sample_id] = line_no
            samples.append(sample)
    return samples


def _encode_record(record: Sample | Mapping[str, Any] | str) -> dict[str, Any]:
    if isinstance(record, Sample):
        return record.to_record()
    if isinstance(record, Mapping):
        return dict(record)
    if isinstance(record, str):
        return {"prompt": record}
    raise DatasetError(f"unsupported JSONL record: {type(record).__name__}")


def _serialize_records(
    records: Iterable[Sample | Mapping[str, Any] | str], *, validate: bool = True
) -> list[str]:
    lines: list[str] = []
    for record in records:
        encoded = _encode_record(record)
        must_have_prompt = isinstance(record, (Sample, str)) or validate
        if must_have_prompt:
            prompt = encoded.get("prompt")
            if not isinstance(prompt, str) or not prompt.strip():
                raise DatasetError(f"record missing a non-empty 'prompt': {encoded!r}")
        lines.append(json.dumps(encoded, ensure_ascii=False))
    return lines


def write_jsonl(
    path: str | Path,
    records: Iterable[Sample | Mapping[str, Any] | str],
    *,
    atomic: bool = True,
    validate: bool = True,
) -> int:
    """Write ``records`` as JSONL, replacing any previous content.

    Returns the number of rows written.  The atomic path writes a temp file in
    the destination directory and ``os.replace``-s it (retry-safe on Windows
    sharing violations, see :mod:`atlas.atomic_io`), so readers never observe a
    half-written dataset.  ``validate=False`` allows non-sample log rows (for
    example runner results) that carry no prompt.
    """
    path = Path(path)
    lines = _serialize_records(records, validate=validate)
    text = "".join(line + "\n" for line in lines)
    if atomic:
        atomic_write_text(path, text, create_parents=True)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return len(lines)


def append_jsonl(
    path: str | Path,
    records: Iterable[Sample | Mapping[str, Any] | str],
    *,
    validate: bool = True,
) -> int:
    """Append ``records`` to ``path`` atomically (read-modify-atomic-replace).

    Each append rewrites the file through :func:`atlas.atomic_io.atomic_write_text`,
    so a crash leaves either the old file or the new one, never a torn final
    line.  This assumes a **single writer** (the batch coordinator or the AB
    runner); parallel writers must serialize themselves externally.

    Returns the number of appended rows.
    """
    path = Path(path)
    lines = _serialize_records(records, validate=validate)
    existing = ""
    if path.exists():
        existing = path.read_text(encoding="utf-8-sig")
    if existing and not existing.endswith("\n"):
        existing += "\n"
    text = existing + "".join(line + "\n" for line in lines)
    atomic_write_text(path, text, create_parents=True)
    return len(lines)


def sample_digest(items: Iterable[Sample | str]) -> str:
    """Stable digest over a dataset's identities and prompt contents.

    Used to stamp checkpoints and AB meta files: two sample lists hash equally
    when their identities, prompts, and order match (Python object identity is
    irrelevant); reordering rows or editing a prompt changes the digest.
    """
    hasher = hashlib.sha256()
    for item in items:
        if isinstance(item, str):
            sample = _coerce_sample(item, 1)
        elif isinstance(item, Sample):
            sample = item
        else:
            raise DatasetError(f"sample_digest expects Sample or str, got {type(item).__name__}")
        hasher.update(sample.sample_id.encode("utf-8"))
        hasher.update(b"\t")
        hasher.update(sample.content_digest.encode("utf-8"))
        hasher.update(b"\n")
    return hasher.hexdigest()
