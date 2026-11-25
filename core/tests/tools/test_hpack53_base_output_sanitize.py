"""HPACK-53: base_output sanitizes model-visible text once, keeping raw bytes in spill."""

import subprocess
import sys

import pytest

from atlas.engine.tools.environments.base_output import (
    _BoundedOutputCollector,
    _finalize_wait_result,
    _start_drain_thread,
)


@pytest.mark.unit
def test_finalize_sanitizes_output_once_without_touching_other_fields() -> None:
    tag = "\U000E0041"
    collector = _BoundedOutputCollector(10_000)
    collector.append(f"\x1b[31mred\x1b[0m\r\nvisible{tag}hidden\u2066reorder\x00 \ttail")
    result = _finalize_wait_result(collector, collector.render(), 0)
    assert result["returncode"] == 0
    assert result["output"] == "red\nvisiblehiddenreorder \ttail"
    for bad in ("\x1b", "\r", tag, "\u2066", "\x00"):
        assert bad not in result["output"]
    assert set(result) == {"output", "returncode"}
    assert collector.total_chars > 0  # the collector's own data is not rewritten


@pytest.mark.unit
def test_overflow_spill_keeps_raw_escapes_while_output_is_sanitized(tmp_path) -> None:
    spill = tmp_path / "out.log"
    collector = _BoundedOutputCollector(12, spill_path=spill)
    collector.append("\x1b[31mERROR\x1b[0m " + "x" * 40 + "\n")
    result = _finalize_wait_result(collector, collector.render(), 1)
    assert "\x1b" not in result["output"]
    assert result["full_output_path"] == str(spill)
    raw = spill.read_text(encoding="utf-8")
    assert "\x1b[31mERROR\x1b[0m" in raw  # raw data stays available for a re-read
    assert "x" * 40 in raw


@pytest.mark.unit
def test_real_drain_and_finalize_strips_escapes_from_a_real_subprocess() -> None:
    text = "\x1b[31mRED\x1b[0m\r\nhidden" + "\U000E0041" + "marker\tend\n"
    payload = text.encode("utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdout.buffer.write(" + repr(payload) + ")"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )
    collector = _BoundedOutputCollector(10_000)
    thread = _start_drain_thread(proc, collector)
    try:
        assert proc.wait(timeout=5) == 0
        thread.join(timeout=5)
        assert not thread.is_alive()
        result = _finalize_wait_result(collector, collector.render(), proc.returncode)
    finally:
        if proc.stdout is not None:
            proc.stdout.close()
    assert result["output"] == "RED\nhiddenmarker\tend\n"


@pytest.mark.unit
def test_clean_text_passes_through_wait_results_unchanged() -> None:
    collector = _BoundedOutputCollector(1_000)
    collector.append("$ echo ok\nok\n")
    result = _finalize_wait_result(collector, collector.render(), 0)
    assert result["output"] == "$ echo ok\nok\n"
