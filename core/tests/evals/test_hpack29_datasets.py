"""HPACK-29 dataset primitives: identity, validation, atomic JSONL writes."""

from __future__ import annotations

import hashlib
import json

import pytest

from atlas.evals.datasets import (
    DatasetError,
    Sample,
    append_jsonl,
    load_jsonl,
    prompt_digest,
    sample_digest,
    write_jsonl,
)

pytestmark = pytest.mark.unit


def _test_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_mixed_rows_resolve_explicit_ids_and_prompt_hashes(tmp_path):
    dataset = tmp_path / "mixed.jsonl"
    dataset.write_text(
        '{"id": "explicit", "prompt": "first prompt", "tag": "x"}\n'
        "plain text prompt line\n"
        "\n"
        '{"prompt": "third prompt"}\n',
        encoding="utf-8",
    )

    samples = load_jsonl(dataset)

    assert [sample.sample_id for sample in samples] == [
        "explicit",
        _test_digest("plain text prompt line"),
        _test_digest("third prompt"),
    ]
    assert samples[0].payload["tag"] == "x"
    assert samples[0].content_digest == _test_digest("first prompt")
    assert prompt_digest("third prompt") == samples[2].sample_id


def test_write_then_load_roundtrip_preserves_payload_and_digest(tmp_path):
    dataset = tmp_path / "roundtrip.jsonl"
    dataset.write_text(
        '{"id": "keep", "prompt": "alpha", "expected": "42"}\nbeta\n', encoding="utf-8"
    )
    first = load_jsonl(dataset)
    rewritten = tmp_path / "rewritten.jsonl"

    written = write_jsonl(rewritten, first)
    second = load_jsonl(rewritten)

    assert written == 2
    assert [sample.sample_id for sample in second] == [sample.sample_id for sample in first]
    assert second[0].payload["expected"] == "42"
    assert sample_digest(first) == sample_digest(second)


def test_duplicate_ids_are_rejected(tmp_path):
    dataset = tmp_path / "dup.jsonl"
    dataset.write_text(
        '{"id": "same", "prompt": "one"}\n{"id": "same", "prompt": "two"}\n',
        encoding="utf-8",
    )

    with pytest.raises(DatasetError, match="duplicate sample id"):
        load_jsonl(dataset)


@pytest.mark.parametrize(
    "line",
    [
        '{"id": "missing-prompt"}\n',
        '{"id": "blank", "prompt": "   "}\n',
        '{"id": "wrong-type", "prompt": 42}\n',
    ],
)
def test_rows_without_a_usable_prompt_are_rejected(tmp_path, line):
    dataset = tmp_path / "bad.jsonl"
    dataset.write_text(line, encoding="utf-8")

    with pytest.raises(DatasetError):
        load_jsonl(dataset)


def test_broken_object_line_is_strict_by_default_and_skippable(tmp_path):
    dataset = tmp_path / "broken.jsonl"
    dataset.write_text("{not json at all\n", encoding="utf-8")

    with pytest.raises(DatasetError, match="invalid JSON"):
        load_jsonl(dataset)
    assert load_jsonl(dataset, strict=False) == []


def test_append_jsonl_preserves_previous_rows_and_leaves_no_temp_files(tmp_path):
    results = tmp_path / "results.jsonl"
    write_jsonl(results, [{"sample_id": "s0", "status": "completed"}], validate=False)
    sample = Sample(sample_id="s1", prompt="second")

    appended = append_jsonl(
        results,
        [{"sample_id": "s1", "status": "completed"}, sample],
        validate=False,
    )

    assert appended == 2
    rows = [json.loads(line) for line in results.read_text(encoding="utf-8").splitlines()]
    assert [row.get("sample_id") for row in rows[:2]] == ["s0", "s1"]
    assert rows[2] == {"prompt": "second"}
    assert [path.name for path in tmp_path.iterdir()] == ["results.jsonl"]


def test_bom_prefixed_dataset_is_read(tmp_path):
    dataset = tmp_path / "bom.jsonl"
    dataset.write_text('\ufeff{"id": "bom", "prompt": "value"}\n', encoding="utf-8")

    samples = load_jsonl(dataset)

    assert samples[0].sample_id == "bom"
    assert samples[0].prompt == "value"


def test_sample_digest_changes_on_edit_and_reorder():
    alpha = Sample(sample_id="a", prompt="alpha")
    beta = Sample(sample_id="b", prompt="beta")

    digest = sample_digest([alpha, beta])
    assert digest == sample_digest([Sample(sample_id="a", prompt="alpha"), beta])
    assert digest != sample_digest([beta, alpha])
    assert digest != sample_digest([Sample(sample_id="a", prompt="alpha edited"), beta])
    assert sample_digest(["beta"]) == sample_digest(
        [Sample(sample_id=prompt_digest("beta"), prompt="beta")]
    )
