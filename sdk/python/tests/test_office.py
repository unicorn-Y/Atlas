"""SDK office.convert argv and JSON contract through an actual subprocess."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from atlas_sdk import office
from atlas_sdk.errors import SdkProtocolError
from atlas_sdk.office import ConversionResult, OfficeError, convert


pytestmark = pytest.mark.unit


@pytest.fixture
def office_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    receipt = tmp_path / "arguments.json"
    script = Path(__file__).parent / "fixtures" / "office_cli.py"
    monkeypatch.setattr(office, "_LAUNCH_ARGS", (sys.executable, str(script), str(receipt)))
    return receipt


def test_convert_passes_literal_paths_and_reads_the_saved_result(office_cli: Path, tmp_path: Path) -> None:
    source = tmp_path / "工作簿 $name with spaces.xlsx"
    output = tmp_path / "saved report.pdf"
    result = convert(source, output)

    assert isinstance(result, ConversionResult)
    assert result.output_path == output.resolve()
    assert output.read_text(encoding="utf-8") == "converted fixture"
    assert result.backend == "native"
    assert result.missing_fonts == ()
    assert json.loads(office_cli.read_text(encoding="utf-8")) == [
        "office", "convert", "--input", str(source), "--output", str(output),
    ]


def test_csv_sheet_name_reaches_the_cli_verbatim(office_cli: Path, tmp_path: Path) -> None:
    sheet = "收入 $Values"
    convert("workbook.xlsx", tmp_path / "data.csv", sheet=sheet)

    assert json.loads(office_cli.read_text(encoding="utf-8")) == [
        "office", "convert", "--input", "workbook.xlsx", "--output", str(tmp_path / "data.csv"),
        "--sheet", sheet,
    ]


@pytest.mark.parametrize(("filename", "code", "exit_code", "message"), [
    ("error.docx", "invalid-document", 1, "Document cannot be loaded"),
    ("crash.docx", "failed", 7, "engine process unavailable"),
    ("timeout.docx", "timeout", 1, "Conversion timed out"),
])
def test_cli_failures_preserve_code_and_exit_status(
    office_cli: Path, tmp_path: Path, filename: str, code: str, exit_code: int, message: str,
) -> None:
    output = tmp_path / "result.pdf"
    with pytest.raises(OfficeError, match=message) as failure:
        convert(filename, output)

    assert failure.value.code == code
    assert failure.value.exit_code == exit_code
    assert not output.exists()


@pytest.mark.parametrize("filename", ["invalid.docx", "invalid-bytes.docx"])
def test_invalid_cli_result_fails_at_the_json_reader(
    office_cli: Path, tmp_path: Path, filename: str,
) -> None:
    with pytest.raises(SdkProtocolError, match="Office CLI returned an invalid result"):
        convert(filename, tmp_path / "result.pdf")


def test_empty_launch_command_is_refused() -> None:
    with pytest.raises(ValueError):
        office.set_launch_args([])