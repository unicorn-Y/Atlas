"""Atlas DOCX 技能的共享工具：依赖提示、JSON 读写、Atlas Office PDF 引擎桥接。

创建规范与 Atlas ``create_document`` 工具的 block 字段保持兼容；PDF 导出优先
复用 ``core/atlas/office`` 的 LibreOffice 管线（支持 ``ATLAS_SOFFICE`` /
``SOFFICE_PATH`` 覆盖），找不到引擎时给出可执行的安装/替代提示。
"""

from __future__ import annotations

import importlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

_SOFFICE_CANDIDATES = (
    r"C:\Program Files\LibreOffice\program\soffice.exe",
    r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
    "/Applications/LibreOffice.app/Contents/MacOS/soffice",
    "/usr/bin/soffice",
    "/usr/local/bin/soffice",
    "/usr/bin/libreoffice",
)
_MANUAL_HINT = "Word/WPS"
_ENV_KEYS = {
    "PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "HOME",
    "USERPROFILE", "LANG", "LC_ALL",
}


class SkillError(RuntimeError):
    """用户可读的脚本失败；消息本身就是修复指引。"""


def require(module: str, package: str) -> Any:
    """Import a third-party module or raise a pip hint naming the package."""
    try:
        return importlib.import_module(module)
    except ImportError as exc:
        raise SkillError(
            f"缺少 Python 依赖 {package}。请运行：{sys.executable} -m pip install {package}"
        ) from exc


def read_json(
    spec_path: str | None, inline: str | None, label: str, inline_flag: str = "--json",
) -> tuple[Any, Path]:
    """Read a JSON payload from a file or an inline string; return it with its base dir."""
    if (spec_path is None) == (inline is None):
        raise SkillError(f"请提供 {label} 文件或 {inline_flag} 内联 JSON（二选一）")
    if inline is not None:
        source, base = inline, Path.cwd()
    else:
        path = Path(str(spec_path)).expanduser()
        if not path.is_file():
            raise SkillError(f"找不到 JSON 文件：{path}")
        source = path.read_text(encoding="utf-8-sig")
        base = path.parent
    try:
        payload = json.loads(source)
    except json.JSONDecodeError as exc:
        raise SkillError(f"JSON 解析失败（{exc.msg}，第 {exc.lineno} 行第 {exc.colno} 列）") from exc
    return payload, base


def write_json(payload: Any) -> None:
    """Print a JSON result with a stable, UTF-8 friendly shape."""
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def resolve_file(base: Path, raw: str, label: str) -> Path:
    """Resolve a possibly relative file reference against the spec's directory."""
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = base / path
    path = path.resolve()
    if not path.is_file():
        raise SkillError(f"{label}不存在：{path}")
    return path


def export_pdf(source: str | Path, output: str | Path, *, overwrite: bool = False) -> dict[str, Any]:
    """Export a DOCX to PDF through Atlas's Office engine, degrading clearly.

    Returns ``{"path": ..., "bytes": ..., "engine": ...}``. When no LibreOffice is
    available a :class:`SkillError` explains how to install one or what to do
    manually; no partial output file is left behind.
    """
    src = Path(source).expanduser().resolve()
    dst = Path(output).expanduser().resolve()
    if not src.is_file():
        raise SkillError(f"源文件不存在：{src}")
    if dst.suffix.casefold() != ".pdf":
        raise SkillError(f"输出文件必须以 .pdf 结尾：{dst}")
    if dst.exists() and not overwrite:
        raise SkillError(f"输出文件已存在：{dst}（加 --overwrite 覆盖）")
    dst.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="atlas-skill-pdf-") as scratch:
        produced, engine_name = _export_with_atlas_kit(src, Path(scratch))
        if produced is None:
            produced, engine_name = _export_with_soffice(src, Path(scratch))
        if produced is None:
            raise SkillError(
                "未找到 LibreOffice（soffice），无法导出 PDF。\n"
                "请安装 LibreOffice：https://www.libreoffice.org/download/，"
                "或设置 ATLAS_SOFFICE 指向 soffice.exe 后重试；"
                f"也可以先用 {_MANUAL_HINT} 手动导出为 PDF。"
            )
        shutil.move(str(produced), str(dst))
    return {"path": str(dst), "bytes": dst.stat().st_size, "engine": engine_name}


def _atlas_kit() -> Any | None:
    """Import ``atlas.office.kit`` when this skill lives inside the Atlas repo."""
    for parent in Path(__file__).resolve().parents:
        core = parent / "core"
        if (core / "atlas" / "office" / "kit.py").is_file():
            if str(core) not in sys.path:
                sys.path.insert(0, str(core))
            try:
                from atlas.office import kit
            except Exception:  # noqa: BLE001 - any import failure means fall back
                return None
            return kit
    return None


def _export_with_atlas_kit(source: Path, out_dir: Path) -> tuple[Path | None, str]:
    kit = _atlas_kit()
    if kit is None:
        return None, ""
    try:
        result = kit.convert(str(source), target="pdf", out_dir=str(out_dir), timeout=180)
    except Exception:  # noqa: BLE001 - optional bridge must never mask the fallback
        return None, ""
    if result.get("status") == "ok":
        return Path(str(result["output_path"])), str(result.get("engine") or "atlas-office")
    return None, ""


def _find_soffice() -> str | None:
    override = os.environ.get("ATLAS_SOFFICE") or os.environ.get("SOFFICE_PATH")
    if override and Path(override).is_file():
        return override
    found = shutil.which("soffice") or shutil.which("libreoffice")
    if found:
        return found
    for raw in _SOFFICE_CANDIDATES:
        if Path(raw).is_file():
            return raw
    return None


def _export_with_soffice(source: Path, out_dir: Path) -> tuple[Path | None, str]:
    binary = _find_soffice()
    if binary is None:
        return None, ""
    with tempfile.TemporaryDirectory(prefix="atlas-soffice-profile-") as profile:
        env = {key: value for key, value in os.environ.items() if key.upper() in _ENV_KEYS}
        env["HOME"] = profile
        env["USERPROFILE"] = profile
        command = [
            binary,
            f"-env:UserInstallation=file:///{Path(profile).as_posix()}",
            "--headless",
            "--norestore",
            "--convert-to",
            "pdf",
            "--outdir",
            str(out_dir),
            str(source),
        ]
        try:
            completed = subprocess.run(
                command, capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=180, check=False, env=env,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SkillError(f"启动 LibreOffice 转换失败：{exc}") from exc
    produced = out_dir / f"{source.stem}.pdf"
    if produced.is_file():
        return produced, "libreoffice"
    detail = (completed.stderr or completed.stdout or "").strip()[:400]
    raise SkillError(f"LibreOffice 没有产出 PDF（退出码 {completed.returncode}）：{detail}")


def run_cli(main: Any) -> None:
    """Run a script entry point, mapping :class:`SkillError` to a clean exit."""
    try:
        raise SystemExit(main())
    except SkillError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    except KeyboardInterrupt:
        print("已取消。", file=sys.stderr)
        raise SystemExit(130) from None
