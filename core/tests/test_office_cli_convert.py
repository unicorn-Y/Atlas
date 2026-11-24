"""Explicit-path Office export: format from the output extension, refusal, cleanup.

The success path is exercised with a stand-in engine because this machine may
have no LibreOffice; the absence path is part of the contract and is asserted
directly. One case runs the real CLI as a subprocess against a configured
stand-in ``ATLAS_SOFFICE`` so the JSON/exit-code boundary is covered end to end.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit


def _fake_engine(monkeypatch: pytest.MonkeyPatch, produced: str = ""):
    """Route every soffice call to a recorder that writes ``produced`` bytes."""
    from atlas import libreoffice

    spawned: list[list[str]] = []

    def _run(arguments, *, timeout=libreoffice._TIMEOUT_SECONDS):
        spawned.append(list(arguments))
        target = arguments[arguments.index("--convert-to") + 1].split(":", 1)[0]
        scratch = Path(arguments[arguments.index("--outdir") + 1])
        source = Path(arguments[-1])
        (scratch / f"{source.stem}.{target}").write_text(produced or "converted", encoding="utf-8")
        return subprocess.CompletedProcess(arguments, 0, "", "")

    monkeypatch.setattr(libreoffice, "find_soffice", lambda: "fake-soffice")
    monkeypatch.setattr(libreoffice, "_run", _run)
    return spawned


def test_target_format_comes_from_the_output_extension(monkeypatch, tmp_path):
    from atlas import libreoffice

    source = tmp_path / "报告 $name with spaces.xlsx"
    source.write_bytes(b"fake workbook")
    output = tmp_path / "exports" / "数据.csv"
    spawned = _fake_engine(monkeypatch, "a,b\n1,2\n")

    result = libreoffice.convert_to_path(str(source), str(output))

    assert result["ok"] is True
    assert result["backend"] == "native"
    assert Path(result["outputPath"]) == output
    assert result["missingFonts"] == []
    assert output.read_text(encoding="utf-8") == "a,b\n1,2\n"
    arguments = spawned[0]
    assert arguments[arguments.index("--convert-to") + 1] == "csv"
    # Output is staged in a throwaway dir, never written beside user files.
    assert arguments[arguments.index("--outdir") + 1] != str(output.parent)


def test_existing_output_is_refused_before_the_engine_runs(monkeypatch, tmp_path):
    from atlas import libreoffice

    source = tmp_path / "report.docx"
    source.write_bytes(b"docx")
    output = tmp_path / "report.pdf"
    output.write_text("already here", encoding="utf-8")
    spawned = _fake_engine(monkeypatch)

    result = libreoffice.convert_to_path(str(source), str(output))

    assert result["ok"] is False
    assert result["code"] == "output-exists"
    assert spawned == []
    assert output.read_text(encoding="utf-8") == "already here"


def test_unknown_output_extension_is_refused(monkeypatch, tmp_path):
    from atlas import libreoffice

    source = tmp_path / "archive.zip"
    source.write_bytes(b"x")
    spawned = _fake_engine(monkeypatch)

    result = libreoffice.convert_to_path(str(source), str(tmp_path / "out.xyz"))

    assert result["ok"] is False
    assert result["code"] == "unsupported-output"
    assert "支持" in result["error"]
    assert spawned == []


def test_missing_engine_is_reported_as_data(monkeypatch, tmp_path):
    from atlas import libreoffice

    source = tmp_path / "report.docx"
    source.write_bytes(b"docx")
    monkeypatch.setattr(libreoffice, "find_soffice", lambda: None)

    result = libreoffice.convert_to_path(str(source), str(tmp_path / "report.pdf"))

    assert result["ok"] is False
    assert result["code"] == "engine-missing"
    assert result["available"] is False
    assert not (tmp_path / "report.pdf").exists()


def test_failed_conversion_leaves_no_partial_output(monkeypatch, tmp_path):
    from atlas import libreoffice

    source = tmp_path / "report.docx"
    source.write_bytes(b"docx")
    output = tmp_path / "report.pdf"
    spawned: list[list[str]] = []

    def _run(arguments, *, timeout=libreoffice._TIMEOUT_SECONDS):
        spawned.append(list(arguments))
        return subprocess.CompletedProcess(arguments, 3, "", "no filter")

    monkeypatch.setattr(libreoffice, "find_soffice", lambda: "fake-soffice")
    monkeypatch.setattr(libreoffice, "_run", _run)

    result = libreoffice.convert_to_path(str(source), str(output))

    assert result["ok"] is False
    assert result["code"] == "failed"
    assert result["exit_code"] == 3
    assert not output.exists()


def test_csv_sheet_name_is_resolved_to_the_workbook_ordinal(monkeypatch, tmp_path):
    openpyxl = pytest.importorskip("openpyxl")
    from atlas import libreoffice

    source = tmp_path / "book.xlsx"
    workbook = openpyxl.Workbook()
    workbook.active.title = "总览"
    workbook.create_sheet("收入 $Values")
    workbook.save(source)
    spawned = _fake_engine(monkeypatch, "amount\n1\n")

    result = libreoffice.convert_to_path(
        str(source), str(tmp_path / "income.csv"), sheet="收入 $Values",
    )

    assert result["ok"] is True
    filter_argument = spawned[0][spawned[0].index("--convert-to") + 1]
    assert filter_argument.startswith("csv:Text - txt - csv (StarCalc):")
    assert filter_argument.rsplit(",", 1)[-1] == "2"


def test_unknown_sheet_name_names_the_available_sheets(monkeypatch, tmp_path):
    openpyxl = pytest.importorskip("openpyxl")
    from atlas import libreoffice

    source = tmp_path / "book.xlsx"
    workbook = openpyxl.Workbook()
    workbook.active.title = "Only Sheet"
    workbook.save(source)
    spawned = _fake_engine(monkeypatch)

    result = libreoffice.convert_to_path(
        str(source), str(tmp_path / "out.csv"), sheet="Missing",
    )

    assert result["ok"] is False
    assert result["code"] == "sheet-not-found"
    assert "工作表不存在" in result["error"]
    assert spawned == []


def test_sheet_selection_on_a_non_csv_target_is_refused(monkeypatch, tmp_path):
    from atlas import libreoffice

    source = tmp_path / "book.xlsx"
    source.write_bytes(b"x")
    spawned = _fake_engine(monkeypatch)

    result = libreoffice.convert_to_path(
        str(source), str(tmp_path / "book.pdf"), sheet="Only Sheet",
    )

    assert result["ok"] is False
    assert result["code"] == "sheet-unsupported"
    assert spawned == []


def _stand_in_engine(tmp_path: Path) -> Path:
    """A real executable stand-in: the CLI launches it exactly like soffice."""
    script = tmp_path / "stand_in_soffice.py"
    script.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "arguments = sys.argv[1:]\n"
        "target = arguments[arguments.index('--convert-to') + 1].split(':', 1)[0]\n"
        "outdir = Path(arguments[arguments.index('--outdir') + 1])\n"
        "source = Path(arguments[-1])\n"
        "(outdir / f'{source.stem}.{target}').write_bytes(b'converted:' + source.read_bytes())\n",
        encoding="utf-8",
    )
    if os.name == "nt":
        launcher = tmp_path / "stand_in_soffice.bat"
        launcher.write_text(
            f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="utf-8",
        )
    else:
        launcher = tmp_path / "stand_in_soffice"
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
        launcher.chmod(0o755)
    return launcher


def test_cli_subprocess_reports_success_and_refuses_a_second_export(tmp_path):
    core_root = Path(__file__).resolve().parents[1]
    source = tmp_path / "input.docx"
    source.write_bytes(b"docx bytes")
    output = tmp_path / "result.pdf"
    launcher = _stand_in_engine(tmp_path)
    env = {
        **os.environ,
        "PYTHONPATH": str(core_root),
        "ATLAS_SOFFICE": str(launcher),
        "ATLAS_DATA_DIR": str(tmp_path / "atlas"),
        "HOME": str(tmp_path / "home"),
        "USERPROFILE": str(tmp_path / "home"),
        "APPDATA": str(tmp_path / "appdata"),
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "ATLAS_SCHEDULER_ENABLED": "false",
        "HERMES_TEST_MODE": "1",
    }
    command = [
        sys.executable, "-m", "atlas.cli", "office", "convert",
        "--input", str(source), "--output", str(output),
    ]

    first = subprocess.run(command, capture_output=True, text=True, encoding="utf-8",
                           cwd=core_root, env=env, timeout=180)
    assert first.returncode == 0, first.stderr[-2000:]
    payload = json.loads(first.stdout)
    assert payload == {
        "backend": "native",
        "outputPath": str(output),
        "missingFonts": [],
    }
    assert output.read_bytes() == b"converted:docx bytes"

    second = subprocess.run(command, capture_output=True, text=True, encoding="utf-8",
                            cwd=core_root, env=env, timeout=180)
    assert second.returncode == 1
    failure = json.loads(second.stderr)
    assert failure["code"] == "output-exists"
    assert "已存在" in failure["error"]
    assert output.read_bytes() == b"converted:docx bytes"