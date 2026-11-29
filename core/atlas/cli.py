"""Atlas CLI — command-line entry point."""

import asyncio
import base64
import json
import importlib.metadata
import importlib.util
import mimetypes
import os
import platform
import shutil
import socket
import subprocess
import sys
import time
import uuid
from urllib.request import Request, urlopen
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import urlencode

import click

# The CLI's stdout is data (stream-json lines, doctor --json); every log sink in
# a CLI process therefore belongs on stderr. structlog's default factory prints
# to stdout, which would corrupt parsed output, so pin it before anything logs.
# Only affects processes launched through this module (serve/chat/hub/run/doctor).
import structlog

structlog.configure(logger_factory=structlog.PrintLoggerFactory(file=sys.stderr))

# Imported at module level, unlike every other atlas subsystem in this file, because
# click resolves a Choice at decoration time and so needs the template names during
# import. Safe: atlas.github_workflows imports nothing but pathlib. Do not add heavy
# imports to that module or this one-line exception becomes a startup cost.
from atlas.github_workflows import WORKFLOW_TEMPLATES

class _LazyConsole:
    def __init__(self) -> None:
        self._console = None

    def __getattr__(self, name: str) -> Any:
        if self._console is None:
            from rich.console import Console

            self._console = Console()
        return getattr(self._console, name)


_CLI_ATTACH_MAX_BYTES = 5 * 1024 * 1024
_CLI_IMAGE_MAX_COUNT = 4
_CLI_IMAGE_MAX_BYTES = 4 * 1024 * 1024
_CLI_IMAGES_MAX_BYTES = 8 * 1024 * 1024


def _resolve_tool_search_mode(requested: str | None = None) -> str:
    """CLI override wins; otherwise use the local user preference and config default."""
    if requested in {"all", "on-demand"}:
        return requested
    from atlas.config import get_config, load_user_settings

    saved = str(load_user_settings().get("tool_search_mode") or "").strip().lower()
    if saved in {"all", "on-demand"}:
        return saved
    configured = str(get_config().get("library.tool_search_mode", "") or "").strip().lower()
    if configured in {"all", "on-demand"}:
        return configured
    return "on-demand" if get_config().get("library.defer_tools", True) else "all"


def _write_cli_usage_file(path: Path, record: dict[str, Any]) -> None:
    """Atomically replace a CLI usage result; never leave a partial JSON file."""
    target = path.expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary.replace(target)
    except OSError:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _open_atlas_deep_link(url: str) -> None:
    """Ask the operating system to deliver an Atlas protocol URL to its desktop app."""
    if os.name == "nt":
        os.startfile(url)  # type: ignore[attr-defined]
        return
    opener = "open" if sys.platform == "darwin" else "xdg-open"
    subprocess.Popen(
        [opener, url], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
        start_new_session=True,
    )


def _queue_cli_desktop_handoff(conversation_id: str, draft: str) -> bool:
    """Deliver a draft to an already-running local Atlas backend when available."""
    from atlas.config import get_config

    port = os.environ.get("ATLAS_PORT") or str(get_config().server_port)
    payload = json.dumps({"conversation_id": conversation_id, "draft": draft}, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    token = os.environ.get("ATLAS_API_TOKEN")
    if token:
        headers["x-atlas-api-token"] = token
    request = Request(f"http://127.0.0.1:{port}/api/desktop/handoffs", data=payload, headers=headers, method="POST")
    try:
        with urlopen(request, timeout=1.5) as response:
            return response.status == 200 and json.loads(response.read().decode("utf-8")).get("queued") is True
    except (OSError, ValueError, json.JSONDecodeError):
        return False


def _cli_usage_record(
    *, run_id: str, session_id: str, status: str, model: str | None,
    rows: list[dict[str, Any]],
) -> dict[str, Any]:
    from atlas.usage import aggregate_run_usage
    from atlas.usage_pricing import estimate_cost

    aggregate = aggregate_run_usage(rows)
    resolved_model = str(aggregate.get("model") or model or "") or None
    input_tokens = aggregate.get("input_tokens")
    output_tokens = aggregate.get("output_tokens")
    cached_input_tokens = aggregate.get("cached_input_tokens")
    cache_write_tokens = aggregate.get("cache_write_tokens")
    valid_tokens = all(isinstance(value, int) and not isinstance(value, bool)
                       for value in (input_tokens, output_tokens, cached_input_tokens))
    cost = estimate_cost(
        resolved_model or "", input_tokens=input_tokens, output_tokens=output_tokens,
        cached_input_tokens=cached_input_tokens,
        cache_write_tokens=cache_write_tokens if isinstance(cache_write_tokens, int) else 0,
    ) if valid_tokens else None
    usage_available = bool(rows) and aggregate.get("usage_available") is not False
    return {
        "schema_version": 1,
        "run_id": run_id,
        "session_id": session_id,
        "status": status,
        "model": resolved_model,
        "usage": {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cached_input_tokens": cached_input_tokens,
            "cache_write_tokens": cache_write_tokens,
            "estimated_cost_usd": str(cost) if cost is not None else None,
            "request_count": aggregate.get("request_count", 0),
            "usage_available": usage_available,
            "unavailable": {
                "input_tokens": not isinstance(input_tokens, int),
                "output_tokens": not isinstance(output_tokens, int),
                "cached_input_tokens": not isinstance(cached_input_tokens, int),
                "cache_write_tokens": not isinstance(cache_write_tokens, int),
                "estimated_cost_usd": cost is None,
            },
        },
    }


def _prepare_exec_images(paths: tuple[Path, ...]) -> tuple[list[str], list[dict[str, Any]]]:
    """Read bounded local raster images into the model's inline data URL format."""
    if len(paths) > _CLI_IMAGE_MAX_COUNT:
        raise ValueError(f"最多允许 {_CLI_IMAGE_MAX_COUNT} 张图片")
    data_urls: list[str] = []
    manifest: list[dict[str, Any]] = []
    total_bytes = 0
    for path in paths:
        resolved = path.expanduser().resolve(strict=True)
        if not resolved.is_file():
            raise ValueError(f"不是文件：{resolved}")
        mime = mimetypes.guess_type(resolved.name)[0]
        if mime not in {"image/png", "image/jpeg", "image/webp"}:
            raise ValueError(f"只支持 PNG、JPEG、WebP 图片：{resolved.name}")
        raw = resolved.read_bytes()
        if not raw:
            raise ValueError(f"图片为空：{resolved.name}")
        signature_ok = (
            raw.startswith(b"\x89PNG\r\n\x1a\n") if mime == "image/png" else
            raw.startswith(b"\xff\xd8\xff") if mime == "image/jpeg" else
            len(raw) >= 12 and raw.startswith(b"RIFF") and raw[8:12] == b"WEBP"
        )
        if not signature_ok:
            raise ValueError(f"文件内容与图片类型不匹配或图片已损坏：{resolved.name}")
        if len(raw) > _CLI_IMAGE_MAX_BYTES:
            raise ValueError(f"单张图片不能超过 4 MiB：{resolved.name}")
        total_bytes += len(raw)
        if total_bytes > _CLI_IMAGES_MAX_BYTES:
            raise ValueError("图片合计不能超过 8 MiB")
        data_urls.append(f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}")
        manifest.append({"name": resolved.name, "mime": mime, "size": len(raw)})
    return data_urls, manifest


def _daybreak_enabled() -> bool:
    from atlas.config import load_user_settings

    return load_user_settings().get("daybreak_enabled") is True


def _set_daybreak_enabled(enabled: bool) -> None:
    from atlas.config import load_user_settings, save_user_settings

    settings = load_user_settings()
    settings["daybreak_enabled"] = bool(enabled)
    save_user_settings(settings)


def _daybreak_terminal_notice(status: str) -> None:
    """Emit a content-free terminal bell/status when a Daybreak run settles."""
    sys.stderr.write(f"\aDaybreak: 长任务{status}。可用同一会话继续或恢复。\n")
    sys.stderr.flush()


console = _LazyConsole()


@click.group()
@click.option(
    "--profile", "top_profile", default=None, metavar="NAME",
    help="选择命名配置 profile；与 `dsh --profile` 一致，目前由 `atlas run` 消费。",
)
@click.pass_context
def main(ctx: click.Context, top_profile: str | None) -> None:
    """Atlas — All-in-one AI Personal Assistant."""
    ctx.ensure_object(dict)
    ctx.obj["profile"] = None
    if top_profile is None:
        return
    # DSH's launcher parses --profile itself and rejects an empty name before any
    # app boots. Atlas only has one command that consumes a profile (the one-shot
    # headless run), so the launcher-level flag is rejected everywhere else
    # instead of being silently ignored.
    if not top_profile.strip():
        raise click.UsageError("--profile needs a name")
    if ctx.invoked_subcommand not in {None, "run"}:
        raise click.UsageError("--profile is only supported by `atlas run`")
    ctx.obj["profile"] = top_profile.strip()


@main.group("marketplace")
def marketplace_cli() -> None:
    """Search, inspect, install, and remove community skills."""


def _cli_skill_market():
    """Use the exact SkillMarket and registry used by the graphical market."""
    try:
        from atlas.api.skills_market_router import get_market
        return get_market()
    except Exception as exc:
        raise click.ClickException(f"技能市场初始化失败：{type(exc).__name__}: {exc}") from exc


@marketplace_cli.command("search")
@click.argument("query", required=False, default="")
@click.option("--source", default=None, help="只搜索指定来源。")
@click.option("--limit", type=click.IntRange(1, 100), default=20, show_default=True)
def marketplace_search(query: str, source: str | None, limit: int) -> None:
    """Search installed market sources."""
    result = asyncio.run(_cli_skill_market().search(query=query, source=source, limit=limit))
    skills = result.get("results", [])
    if not skills:
        console.print("没有找到技能。")
        return
    for item in skills:
        console.print(f"{item.get('source', '?')}  {item.get('identifier', '?')}  {item.get('name', '')} — {item.get('description', '')}")


@marketplace_cli.command("show")
@click.argument("source")
@click.argument("identifier")
def marketplace_show(source: str, identifier: str) -> None:
    """Show candidate metadata, manifest, dependencies, and review diagnostics."""
    result = asyncio.run(_cli_skill_market().detail(source, identifier))
    console.print(json.dumps(result, ensure_ascii=False, indent=2))


@marketplace_cli.command("install")
@click.argument("source")
@click.argument("identifier")
@click.option("--scope", type=click.Choice(["user", "project"]), default="user", show_default=True)
@click.option("--overwrite", is_flag=True, help="替换同名市场技能。")
def marketplace_install(source: str, identifier: str, scope: str, overwrite: bool) -> None:
    """Install from a source; SkillMarket validates manifests and dependencies."""
    market = _cli_skill_market()
    result = asyncio.run(market.detail(source, identifier))
    console.print(f"安装前检查：{result.get('name', identifier)} · 来源 {source}")
    for key in ("security", "validation", "dependencies", "provider_integrity", "computed_sha256"):
        if key in result:
            console.print(f"{key}: {json.dumps(result[key], ensure_ascii=False)}")
    if result.get("security", {}).get("result") == "BLOCK":
        raise click.ClickException("安装前检查阻止了此技能。")
    installed = asyncio.run(market.install(source, identifier, scope=scope, overwrite=overwrite))
    console.print(f"已安装 {installed.get('name')} {installed.get('version', '')} → {installed.get('path')}")


@marketplace_cli.command("uninstall")
@click.argument("name")
def marketplace_uninstall(name: str) -> None:
    """Uninstall a skill managed by the marketplace."""
    result = _cli_skill_market().uninstall(name)
    console.print(f"已卸载 {name}：{', '.join(result.get('removed_paths', []))}")


@main.command("verify")
def verify_command() -> None:
    """Check that the Atlas Python installation and version metadata agree."""
    from atlas import __version__

    checks: list[tuple[str, bool, str]] = []
    checks.append(("atlas package", importlib.util.find_spec("atlas") is not None,
                   str(importlib.util.find_spec("atlas").origin if importlib.util.find_spec("atlas") else "not importable")))
    checks.append(("version metadata", True, f"source={__version__}"))
    try:
        installed_version = importlib.metadata.version("atlas-core")
    except importlib.metadata.PackageNotFoundError:
        checks.append(("installed distribution", False, "package metadata is missing; run from an installed Atlas environment"))
    else:
        matches = installed_version == __version__
        checks.append(("installed distribution", matches, f"installed={installed_version}; source={__version__}"))
    for name, ok, detail in checks:
        click.echo(f"{'OK' if ok else 'FAIL'} {name}: {detail}")
    if not all(ok for _, ok, _ in checks):
        raise click.ClickException("Atlas installation verification failed")
    click.echo("Atlas installation is internally consistent.")


@main.command("completion")
@click.argument("shell", type=click.Choice(["bash", "zsh", "fish"], case_sensitive=False))
def completion_command(shell: str) -> None:
    """Print a shell completion script for bash, zsh, or fish."""
    from click.shell_completion import get_completion_class

    completion_type = get_completion_class(shell.lower())
    if completion_type is None:
        raise click.ClickException(f"Click does not provide completion for {shell}")
    completion = completion_type(main, {}, "atlas", "_ATLAS_COMPLETE")
    # Generate from Click's maintained template directly. Click's BashComplete.source()
    # probes `bash --version`, which breaks when Atlas runs under a Windows Python.
    click.echo(completion.source_template % completion.source_vars())


@main.group("terminal")
def terminal_group() -> None:
    """Inspect terminal capabilities and print platform setup suggestions."""


@terminal_group.command("doctor")
def terminal_doctor() -> None:
    """Detect the current terminal and suggest settings without changing it."""
    system = platform.system()
    term = os.environ.get("TERM", "")
    term_program = os.environ.get("TERM_PROGRAM", "")
    is_tmux = bool(os.environ.get("TMUX"))
    is_termux = "termux" in os.environ.get("PREFIX", "").lower() or bool(os.environ.get("TERMUX_VERSION"))
    is_windows_terminal = bool(os.environ.get("WT_SESSION"))
    shell = Path(os.environ.get("SHELL", "")).name or os.environ.get("ComSpec", "").split("\\")[-1]
    click.echo(f"平台：{system}；shell：{shell or '未知'}；TERM：{term or '未设置'}；终端：{term_program or ('Windows Terminal' if is_windows_terminal else '未识别')}")
    click.echo(f"tmux：{'是' if is_tmux else '否'}；Termux：{'是' if is_termux else '否'}；颜色：{os.environ.get('COLORTERM', '未声明')}")
    if is_tmux:
        click.echo('建议：在 ~/.tmux.conf 设置 `set -g default-terminal "tmux-256color"` 与 `set -ga terminal-overrides ",*:Tc"`，再重启 tmux。')
    if system == "Windows":
        click.echo("建议：在 Windows Terminal 或 PowerShell 7 中运行；若颜色异常，可检查 Windows Terminal 的 24 位颜色和字体设置。")
    elif is_termux:
        click.echo("建议：使用 Termux:API 之外的普通终端会话运行；先在 Termux 设置中授予存储访问，再按需安装 git 与 Python。")
    elif term in {"", "dumb"}:
        click.echo("建议：使用支持 ANSI/256 色的终端；确认 TERM 与终端模拟器能力一致。")
    else:
        click.echo("当前终端已提供 TERM；若方向键或颜色异常，请核对终端的 ANSI/256 色配置。")


@main.command("terminal-setup")
@click.option("--remove", "remove", is_flag=True, help="Remove the managed integration block from the detected shell profile.")
@click.option("--status", "status_only", is_flag=True, help="Show the detected shell and whether integration is installed.")
@click.option("--profile", "profile_override", type=click.Path(path_type=Path), default=None,
              help="Use a specific profile path (for testing or a non-default shell profile).")
def terminal_setup_command(remove: bool, status_only: bool, profile_override: Path | None) -> None:
    """Configure reversible shell prompt integration and Shift+Enter line continuation."""
    from atlas.terminal_setup import detect_shell, install_integration, integration_installed, profile_path, remove_integration

    if remove and status_only:
        raise click.ClickException("--remove and --status cannot be used together")
    shell = detect_shell()
    if shell not in {"powershell", "bash", "zsh", "fish"}:
        raise click.ClickException(
            f"未能识别受支持的 shell（检测结果：{shell}）；请从 PowerShell、bash、zsh 或 fish 运行 atlas terminal-setup。"
        )
    target = profile_override or profile_path(shell)
    try:
        if status_only:
            click.echo(f"shell={shell}; profile={target}; installed={'yes' if integration_installed(target) else 'no'}")
            return
        if remove:
            changed = remove_integration(target)
            click.echo(f"{'已移除' if changed else '未找到'} Atlas shell integration：{target}")
            return
        changed = install_integration(target, shell)
    except OSError as exc:
        raise click.ClickException(f"无法更新 shell profile {target}: {exc}") from exc
    click.echo(f"{'已配置' if changed else '已是最新'} {shell} shell integration 和 Shift+Enter 续行：{target}")
    click.echo("重新打开 shell 后生效；运行 atlas terminal-setup --remove 可撤销 Atlas 管理区块。")


@main.command("bug")
@click.option("--output", type=click.Path(dir_okay=False, path_type=Path), default=None,
              help="Write the local, redacted bundle to this file instead of prompting for a path.")
def bug_bundle_command(output: Path | None) -> None:
    """Create a private local bug bundle that the user can inspect and share."""
    from atlas import __version__

    target = output or Path(click.prompt(
        "选择缺陷包保存路径（仅本地保存，不会自动上传）",
        default=str(Path.cwd() / f"atlas-bug-bundle-{time.strftime('%Y%m%d')}.json"),
        type=str,
    )).expanduser()
    safe_environment = {
        "term": os.environ.get("TERM", "")[:80],
        "color_term": os.environ.get("COLORTERM", "")[:40],
        "tmux": bool(os.environ.get("TMUX")),
        "windows_terminal": bool(os.environ.get("WT_SESSION")),
        "termux": bool(os.environ.get("TERMUX_VERSION") or "termux" in os.environ.get("PREFIX", "").lower()),
    }
    bundle = {
        "schema_version": 1,
        "kind": "atlas-local-bug-bundle",
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "app": {"version": __version__, "platform": platform.platform(), "python": platform.python_version()},
        "terminal": safe_environment,
        "privacy": {
            "local_only": True,
            "uploaded": False,
            "secrets_included": False,
            "paths_included": False,
            "note": "本文件只保存在所选位置；请检查内容后再自行分享。",
        },
    }
    target = target.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(bundle, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary.replace(target)
    except OSError as exc:
        temporary.unlink(missing_ok=True)
        raise click.ClickException(f"无法保存缺陷包：{exc}") from exc
    click.echo(f"已在本机保存脱敏缺陷包：{target}\n检查后可由你自行选择是否分享；Atlas 没有上传该文件。")


@main.command("uninstall")
@click.option("--yes", is_flag=True, help="Skip the interactive confirmation.")
def uninstall_command(yes: bool) -> None:
    """Start the installed desktop app's uninstaller without deleting user data."""
    candidates: list[Path] = []
    configured = os.environ.get("ATLAS_UNINSTALLER_EXECUTABLE", "").strip()
    if configured:
        candidates.append(Path(configured).expanduser())
    desktop = os.environ.get("ATLAS_DESKTOP_EXECUTABLE", "").strip()
    if desktop:
        candidates.append(Path(desktop).expanduser().parent / "Uninstall Atlas.exe")
    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA")
        program_files = os.environ.get("ProgramFiles")
        if local_app_data:
            candidates.append(Path(local_app_data) / "Programs" / "Atlas" / "Uninstall Atlas.exe")
        if program_files:
            candidates.append(Path(program_files) / "Atlas" / "Uninstall Atlas.exe")
    uninstaller = next((item.resolve() for item in candidates if item.is_file()), None)
    if uninstaller is None:
        raise click.ClickException("没有找到 Atlas 桌面版卸载程序；CLI/源码安装不能用此命令移除。请从 Windows「已安装的应用」卸载桌面版，或使用对应 Python 包管理器卸载 CLI。")
    if not yes and not click.confirm(
        f"将启动 {uninstaller}。这会移除 Atlas 桌面程序，不会删除用户数据目录。继续？",
        default=False,
    ):
        click.echo("已取消卸载。")
        return
    try:
        options: dict[str, Any] = {"cwd": str(uninstaller.parent), "close_fds": True}
        if os.name == "nt":
            options["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        subprocess.Popen([str(uninstaller)], **options)
    except (OSError, ValueError) as exc:
        raise click.ClickException(f"无法启动卸载程序：{exc}") from exc
    click.echo("已启动卸载程序。用户数据未被命令删除。")


def _desktop_dev_command(repo_root: Path) -> tuple[list[str], Path] | None:
    """Resolve a built checkout's Electron executable and main bundle."""
    frontend = repo_root / "frontend"
    main_bundle = frontend / "dist-electron" / "main" / "electron.js"
    if not main_bundle.is_file() or not (frontend / "dist" / "index.html").is_file():
        return None
    candidates = [
        frontend / "node_modules" / "electron" / "dist" / ("electron.exe" if os.name == "nt" else "electron"),
        repo_root / "node_modules" / "electron" / "dist" / ("electron.exe" if os.name == "nt" else "electron"),
    ]
    executable = next((path for path in candidates if path.is_file()), None)
    if executable is None:
        found = shutil.which("electron")
        executable = Path(found) if found else None
    return ([str(executable), str(main_bundle)], frontend) if executable else None


def _cli_launcher_paths() -> set[Path]:
    """Files that are this CLI itself, not the desktop application.

    ``shutil.which("atlas")`` resolves the console script installed next to the
    interpreter. Starting that as the desktop app re-runs the CLI (usually the
    current command) in a detached process, which looks like a successful
    launch and does nothing.
    """
    candidates: set[Path] = set()
    try:
        candidates.add(Path(sys.executable).resolve())
        scripts = Path(sys.executable).resolve().parent
        for name in ("atlas.exe", "atlas", "atlas-script.py", "atlas-script.pyw"):
            candidates.add((scripts / name).resolve())
    except OSError:
        pass
    if sys.argv and sys.argv[0]:
        try:
            candidates.add(Path(sys.argv[0]).resolve())
        except OSError:
            pass
    return candidates


def _is_cli_itself(path: Path) -> bool:
    """Whether ``path`` is this CLI, including console scripts from other installs.

    Name-and-location matching only knows the interpreter running this process.
    A system-wide ``/usr/bin/atlas`` (or a pipx shim) installed beside another
    Python is the same entry point and must not be started as the desktop app,
    so a small text launcher that imports ``atlas.cli`` is also recognized by
    its content. Packaged desktop binaries are executables, not such scripts.
    """
    try:
        resolved = Path(path).resolve()
    except OSError:
        return False
    if resolved in _cli_launcher_paths():
        return True
    try:
        if not resolved.is_file() or resolved.stat().st_size > 64 * 1024:
            return False
        head = resolved.read_bytes()[:4096].decode("utf-8", "ignore")
    except OSError:
        return False
    return "atlas.cli" in head and ("cli_main" in head or "from atlas.cli import" in head)


def _packaged_desktop_executable() -> Path | None:
    """First real packaged desktop executable, never this CLI itself.

    ``shutil.which("atlas")`` resolves the console script installed next to the
    interpreter on every platform, and the fixed Linux fallbacks
    (``/usr/bin/atlas`` among them) are the same command in a distro package.
    Starting either as the desktop app re-runs the CLI in a detached process,
    which looks like a successful launch and does nothing. Every candidate —
    configured path, PATH, and the platform fallbacks — therefore goes through
    one selector that filters CLI launchers out.
    """
    configured = os.environ.get("ATLAS_DESKTOP_EXECUTABLE", "").strip()
    candidates: list[Path] = [Path(configured)] if configured else []
    for name in ("Atlas", "atlas"):
        found = shutil.which(name)
        if found:
            candidates.append(Path(found))
    candidates.extend(_fallback_desktop_paths())
    return _select_desktop_executable(candidates)


def _fallback_desktop_paths(system: str | None = None) -> list[Path]:
    """Platform-specific packaged-desktop locations, in preference order."""
    system = system or platform.system()
    if system == "Windows":
        roots: list[Path] = []
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app_data:
            roots.append(Path(local_app_data) / "Programs" / "Atlas" / "Atlas.exe")
        program_files = os.environ.get("ProgramFiles", "").strip()
        if program_files:
            roots.append(Path(program_files) / "Atlas" / "Atlas.exe")
        return roots
    if system == "Darwin":
        return [
            Path("/Applications/Atlas.app/Contents/MacOS/Atlas"),
            Path.home() / "Applications" / "Atlas.app" / "Contents" / "MacOS" / "Atlas",
        ]
    # Linux distro packages put a desktop launcher at one of these fixed paths.
    # They may also be the CLI's own console script, which the selector excludes.
    return [Path("/usr/bin/atlas"), Path("/opt/Atlas/atlas"), Path("/opt/atlas/atlas")]


def _select_desktop_executable(candidates: list[Path]) -> Path | None:
    """Return the first existing candidate that is not this CLI process."""
    for candidate in candidates:
        try:
            resolved = Path(candidate).expanduser().resolve()
            if not resolved.is_file():
                continue
            if _is_cli_itself(resolved):
                continue
        except OSError:
            continue
        return resolved
    return None


def _vite_is_listening() -> bool:
    try:
        with socket.create_connection(("127.0.0.1", 5173), timeout=0.25):
            return True
    except OSError:
        return False


@main.command("desktop")
def desktop_command() -> None:
    """Start or focus the Atlas desktop application."""
    repo_root = Path(__file__).resolve().parents[2]
    dev = _desktop_dev_command(repo_root)
    executable = _packaged_desktop_executable()
    if dev is not None:
        command, cwd = dev
    elif executable is not None:
        command, cwd = [str(executable)], executable.parent
    else:
        frontend = repo_root / "frontend"
        if frontend.is_dir():
            detail = "Electron/renderer 构建不完整；请先在 frontend 目录运行 npm install 和 npm run build。"
        else:
            detail = "没有找到已安装的 Atlas 桌面应用。请设置 ATLAS_DESKTOP_EXECUTABLE，或安装桌面版后重试。"
        raise click.ClickException(f"无法启动 Atlas 桌面端：{detail}")
    environment = os.environ.copy()
    if dev is not None:
        if _vite_is_listening():
            environment["VITE_DEV_SERVER_URL"] = "http://127.0.0.1:5173"
        else:
            environment.pop("VITE_DEV_SERVER_URL", None)
    try:
        options: dict[str, Any] = {"cwd": str(cwd), "env": environment, "close_fds": True}
        if os.name == "nt":
            options["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            options["start_new_session"] = True
        subprocess.Popen(command, **options)
    except (OSError, ValueError) as exc:
        raise click.ClickException(f"启动 Electron 失败（命令：{command[0]}）：{exc}") from exc
    click.echo("已请求启动 Atlas 桌面端；若已有实例运行，Electron 会聚焦现有窗口。")


main.add_command(desktop_command, "gui")


@main.group("alias")
def alias_group() -> None:
    """Create, inspect, and remove per-user shell shortcuts for Atlas chat."""


@alias_group.command("add")
@click.argument("name")
@click.option("--shell", "shell_name", type=click.Choice(["powershell", "bash", "zsh"], case_sensitive=False), required=True)
@click.option("--workspace", type=click.Path(exists=True, file_okay=False, path_type=Path), required=True, help="Atlas chat 默认工作区。")
@click.option("--argument", "arguments", multiple=True, help="固定传给 `atlas chat` 的一个参数；可重复指定。")
@click.option("--profile", type=click.Path(dir_okay=False, path_type=Path), default=None, help="覆盖 shell 启动文件路径（适合测试或自定义 profile）。")
def alias_add(name: str, shell_name: str, workspace: Path, arguments: tuple[str, ...], profile: Path | None) -> None:
    """Add or replace a shell function (for example, atlas alias add work)."""
    from atlas.shell_aliases import add_alias

    try:
        target = add_alias(name, shell_name.lower(), workspace, arguments, profile)
    except (OSError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"已写入 Atlas shell 别名 {name} → {target}；重新打开 {shell_name} 后可用。")


@alias_group.command("remove")
@click.argument("name")
@click.option("--shell", "shell_name", type=click.Choice(["powershell", "bash", "zsh"], case_sensitive=False), required=True)
@click.option("--profile", type=click.Path(dir_okay=False, path_type=Path), default=None)
def alias_remove(name: str, shell_name: str, profile: Path | None) -> None:
    """Remove only the selected Atlas-generated profile block."""
    from atlas.shell_aliases import remove_alias

    try:
        target, removed = remove_alias(name, shell_name.lower(), profile)
    except (OSError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"{'已撤销' if removed else '未找到'} Atlas shell 别名 {name}：{target}")


@alias_group.command("list")
@click.option("--shell", "shell_name", type=click.Choice(["powershell", "bash", "zsh"], case_sensitive=False), required=True)
@click.option("--profile", type=click.Path(dir_okay=False, path_type=Path), default=None)
def alias_list(shell_name: str, profile: Path | None) -> None:
    """List generated Atlas aliases in one shell profile."""
    from atlas.shell_aliases import list_aliases

    try:
        names = list_aliases(shell_name.lower(), profile)
    except (OSError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    if names:
        for name in names:
            click.echo(name)
    else:
        click.echo(f"{shell_name} profile 中没有 Atlas shell 别名。")


@main.command("memory-bench")
@click.option("--dataset", type=click.Path(exists=True, dir_okay=False, path_type=Path), default=None,
              help="Versioned benchmark dataset JSON; defaults to the bundled v1 corpus.")
@click.option("--k", "k_values", default="1,3,5", show_default=True,
              help="Comma-separated retrieval cutoffs, for example 1,3,5.")
@click.option("--format", "output_format", type=click.Choice(["markdown", "json"]), default=None)
@click.option("--generate/--retrieval-only", default=False, show_default=True,
              help="Also ask the configured model to answer from retrieved evidence and cite record ids.")
@click.option("--model", "model_id", default=None, help="Model id for --generate; defaults to Atlas's current model.")
@click.option("--output", type=click.Path(dir_okay=False, path_type=Path), default=None,
              help="Atomically write the report; .json selects JSON when --format is omitted.")
def memory_bench_command(
    dataset: Path | None, k_values: str, output_format: str | None,
    generate: bool, model_id: str | None, output: Path | None,
) -> None:
    """Evaluate isolated memory recall against a versioned local question set."""
    from atlas.memory.bench import render_markdown, run_memory_benchmark

    try:
        ks = tuple(int(value.strip()) for value in k_values.split(",") if value.strip())
        if not ks or any(value <= 0 for value in ks):
            raise ValueError("--k must contain positive integers")
        output_format = output_format or ("json" if output is not None and output.suffix.lower() == ".json" else "markdown")
        if model_id and not generate:
            raise ValueError("--model requires --generate")
        report = run_memory_benchmark(dataset, ks=ks, generate=generate, model_id=model_id)
        serialized = json.dumps(report, ensure_ascii=False, indent=2) if output_format == "json" else render_markdown(report)
        if output is not None:
            output.parent.mkdir(parents=True, exist_ok=True)
            temporary = output.with_suffix(output.suffix + ".tmp")
            temporary.write_text(serialized + "\n", encoding="utf-8")
            temporary.replace(output)
        click.echo(serialized)
    except (OSError, RuntimeError, ValueError) as exc:
        raise click.ClickException(f"记忆召回评测失败：{exc}") from exc


@main.group("bundle")
def scenario_bundle_group() -> None:
    """Create and switch named skill and memory scenario bundles."""


@scenario_bundle_group.command("list")
def scenario_bundle_list() -> None:
    from atlas.skills.scenario_bundles import ScenarioBundleStore

    try:
        click.echo(json.dumps(ScenarioBundleStore().list(), ensure_ascii=False, indent=2))
    except (OSError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc


@scenario_bundle_group.command("save")
@click.argument("manifest", type=click.Path(exists=True, dir_okay=False, path_type=Path))
def scenario_bundle_save(manifest: Path) -> None:
    from atlas.skills.scenario_bundles import ScenarioBundleStore

    try:
        content = json.loads(manifest.read_text(encoding="utf-8"))
        click.echo(json.dumps(ScenarioBundleStore().save(content), ensure_ascii=False, indent=2))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise click.ClickException(f"场景包保存失败：{exc}") from exc


@scenario_bundle_group.command("load")
@click.argument("name")
def scenario_bundle_load(name: str) -> None:
    from atlas.skills import SkillManager
    from atlas.skills.scenario_bundles import ScenarioBundleStore

    try:
        skills_dir = Path(os.environ.get("ATLAS_SKILLS_DIR", str(Path.home() / ".atlas" / "skills")))
        names = {item.name for item in SkillManager(skills_dir).list_skills()}
        result = ScenarioBundleStore().load(name, names)
        click.echo(json.dumps(result, ensure_ascii=False, indent=2))
        if not result["loaded"]:
            raise click.ClickException("场景包包含冲突；请安装列出的技能后重试")
    except (OSError, ValueError, KeyError, RuntimeError) as exc:
        raise click.ClickException(f"场景包加载失败：{exc}") from exc


@scenario_bundle_group.command("unload")
def scenario_bundle_unload() -> None:
    from atlas.skills.scenario_bundles import ScenarioBundleStore

    try:
        click.echo(json.dumps(ScenarioBundleStore().unload(), ensure_ascii=False, indent=2))
    except (OSError, ValueError) as exc:
        raise click.ClickException(f"场景包卸载失败：{exc}") from exc


@scenario_bundle_group.command("delete")
@click.argument("name")
def scenario_bundle_delete(name: str) -> None:
    from atlas.skills.scenario_bundles import ScenarioBundleStore

    try:
        click.echo(json.dumps(ScenarioBundleStore().delete(name), ensure_ascii=False, indent=2))
    except KeyError as exc:
        raise click.ClickException(f"场景包不存在：{name}") from exc
    except (OSError, ValueError) as exc:
        raise click.ClickException(f"场景包删除失败：{exc}") from exc


@main.group("security")
def security_group() -> None:
    """Audit local dependency locks and security-sensitive configuration."""


@main.command("daybreak")
@click.argument("state", required=False, type=click.Choice(["on", "off", "status"], case_sensitive=False))
def daybreak_command(state: str | None) -> None:
    """Persistently toggle long-task behavior for CLI chat and run commands."""
    enabled = _daybreak_enabled()
    if state and state.lower() != "status":
        enabled = state.lower() == "on"
        try:
            _set_daybreak_enabled(enabled)
        except OSError as exc:
            raise click.ClickException(f"无法保存 Daybreak 设置：{exc}") from exc
    console.print(f"Daybreak 长任务模式{'已开启' if enabled else '已关闭'}")


@security_group.command("audit")
@click.option("--json", "as_json", is_flag=True, help="输出机器可读 JSON")
@click.option("--output", type=click.Path(path_type=Path), help="将审计报告写入文件")
def security_audit(as_json: bool, output: Path | None) -> None:
    """Offline-first CVE and configuration audit; use refresh-db to update OSV data."""
    from atlas.config import DATA_ROOT, PROJECT_ROOT
    from atlas.security_audit import audit

    report = audit(PROJECT_ROOT, DATA_ROOT / "data" / "security-osv-cache.json")
    serialized = json.dumps(report, ensure_ascii=False, indent=2)
    if output:
        output.parent.mkdir(parents=True, exist_ok=True)
        temporary = output.with_suffix(output.suffix + ".tmp")
        temporary.write_text(serialized + "\n", encoding="utf-8")
        temporary.replace(output)
    if as_json:
        click.echo(serialized)
    else:
        console.print(f"离线依赖审计：{report['dependency_count']} 个锁定包；漏洞数据库更新时间：{report['advisory_updated_at'] or '尚无本机快照'}")
        console.print(f"快照覆盖：{report['indexed_dependency_count']}/{report['dependency_count']}；配置/依赖发现：{len(report['findings'])} 项")
        for item in report["findings"]:
            console.print(f"[{item['severity']}] {item['id']} · {item.get('package', item.get('file', 'Atlas'))}")
            console.print(f"  证据：{item['evidence']}\n  建议：{item['recommendation']}")
        if report["dependency_coverage"] != "complete":
            console.print("依赖漏洞覆盖不完整；运行 atlas security refresh-db 更新本机 OSV 快照。")
    raise SystemExit(1 if any(item.get("package") or item["severity"] in {"high", "critical", "error"} for item in report["findings"]) else 0)


@security_group.command("refresh-db")
def security_refresh_db() -> None:
    """Download exact-version advisories from OSV and save a local offline snapshot."""
    from atlas.config import DATA_ROOT, PROJECT_ROOT
    from atlas.security_audit import refresh_advisories

    try:
        snapshot = refresh_advisories(PROJECT_ROOT, DATA_ROOT / "data" / "security-osv-cache.json")
    except Exception as exc:  # noqa: BLE001 — provide a clear command error without losing local settings
        raise click.ClickException(f"无法刷新 OSV 漏洞快照：{type(exc).__name__}: {exc}") from exc
    console.print(f"已更新本机 OSV 快照：{snapshot['package_count']} 个锁定包，时间 {snapshot['updated_at']}")


@main.group("lsp")
def lsp_group() -> None:
    """Manage local language servers and inspect project diagnostics."""


@main.group("mcp")
def mcp_group() -> None:
    """Expose Atlas capabilities to MCP clients."""


@mcp_group.command("serve")
def mcp_serve_command() -> None:
    """Run the Atlas MCP server over stdio for a local MCP client."""
    from atlas.tools.agent_bridge import main as serve_mcp

    serve_mcp()


@main.group("ide")
def ide_group() -> None:
    """Inspect editor context available to Atlas."""


@ide_group.command("context")
@click.option("--json", "as_json", is_flag=True, help="输出机器可读 JSON")
def ide_context_command(as_json: bool) -> None:
    """Show active file, selection, and workspace detected from this IDE terminal."""
    from atlas.ide_context import discover_ide_context

    context = asyncio.run(discover_ide_context())
    if as_json:
        click.echo(json.dumps(context, ensure_ascii=False, indent=2))
    elif context:
        console.print(json.dumps(context, ensure_ascii=False, indent=2))
    else:
        console.print(f"没有发现 IDE 环境；当前工作目录为 {Path.cwd()}。可通过 ATLAS_IDE_FILE、ATLAS_IDE_SELECTION 和 ATLAS_IDE_WORKSPACE 提供上下文。")


@main.group("office")
def office_group() -> None:
    """本地 Office 转换（LibreOffice 后端，不创建会话、不调用模型）。"""


@office_group.command("convert")
@click.option("--input", "input_path", required=True, type=click.Path(path_type=Path),
              help="源文件（Office/PDF）。")
@click.option("--output", "output_path", required=True, type=click.Path(path_type=Path),
              help="目标文件；扩展名决定导出格式，已存在的输出会被拒绝。")
@click.option("--sheet", default=None, help="CSV 导出时选择的工作表名（按名称解析为序号）。")
@click.option("--timeout", type=click.IntRange(1, 3600), default=None,
              help="转换超时秒数（默认 180）。")
def office_convert_command(input_path: Path, output_path: Path, sheet: str | None,
                           timeout: int | None) -> None:
    """Export one Office file to the format named by the output extension.

    The JSON result on stdout is ``{backend, outputPath, missingFonts}``; a
    refused or failed conversion writes ``{code, error}`` to stderr and exits
    non-zero so a caller never mistakes absence for success.
    """
    from atlas import libreoffice

    result = libreoffice.convert_to_path(
        str(input_path), str(output_path), sheet=sheet,
        **({"timeout": timeout} if timeout is not None else {}),
    )
    if not result.get("ok"):
        click.echo(
            json.dumps(
                {"code": result.get("code") or "failed", "error": result.get("error") or ""},
                ensure_ascii=False,
            ),
            err=True,
        )
        raise SystemExit(1)
    click.echo(json.dumps({
        "backend": result["backend"],
        "outputPath": result["outputPath"],
        "missingFonts": result["missingFonts"],
    }, ensure_ascii=False))


def _office_result(result: dict) -> None:
    if result.get("status") == "ok":
        return
    click.echo(json.dumps({
        "code": result.get("code") or "failed",
        "error": result.get("message") or "",
        "probed": result.get("probed"),
    }, ensure_ascii=False), err=True)
    raise click.exceptions.Exit(1)


@office_group.command("recalculate")
@click.option("--input", "input_path", required=True, type=click.Path(path_type=Path))
@click.option("--output-dir", "out_dir", type=click.Path(path_type=Path))
@click.option("--format", "format_name", type=click.Choice(["xlsx", "ods"]))
def office_recalculate_command(input_path: Path, out_dir: Path | None, format_name: str | None) -> None:
    """Recalculate a spreadsheet in an isolated Office engine."""
    from atlas.office import office_kit

    result = office_kit.recalculate(
        str(input_path), out_dir=str(out_dir) if out_dir is not None else None, format=format_name,
    )
    _office_result(result)
    click.echo(json.dumps({
        "engine": result["engine"], "outputPath": result["output_path"],
        "updatedCells": result["updated_cells"], "errors": result["errors"],
    }, ensure_ascii=False))


@office_group.command("render-images")
@click.option("--input", "input_path", required=True, type=click.Path(path_type=Path))
@click.option("--output-dir", "out_dir", required=True, type=click.Path(path_type=Path))
@click.option("--pages", help="页码，如 1-3,5；默认全部。")
@click.option("--dpi", type=click.IntRange(24, 300), default=150, show_default=True)
def office_render_images_command(input_path: Path, out_dir: Path, pages: str | None, dpi: int) -> None:
    """Render Office pages to images and return their manifest."""
    from atlas.office import office_kit

    result = office_kit.render_images(str(input_path), out_dir=str(out_dir), pages=pages, dpi=dpi)
    _office_result(result)
    click.echo(json.dumps({
        "engine": result["engine"], "pageCount": result["page_count"], "dpi": result["dpi"],
        "images": [{key: image[key] for key in ("page", "path", "width", "height")}
                   for image in result["images"]],
        "manifest": result["manifest_path"], "missingFonts": result["missing_fonts"],
    }, ensure_ascii=False))


@lsp_group.command("status")
@click.option("--workspace", type=click.Path(exists=True, file_okay=False, path_type=Path), default=Path.cwd())
def lsp_status_command(workspace: Path) -> None:
    """List configured language servers and their installation status."""
    from atlas.config import get_config
    from atlas.lsp.servers import SERVERS, ServerContext, custom_servers
    root = str(workspace.resolve())
    configured = get_config().get("lsp.servers", {})
    configured = configured if isinstance(configured, dict) else {}
    overrides = {name: item["command"] for name, item in configured.items()
                 if isinstance(item, dict) and isinstance(item.get("command"), list) and item["command"]}
    disabled = {name for name, item in configured.items() if isinstance(item, dict) and item.get("disabled")}
    ctx = ServerContext(workspace_root=root, binary_overrides=overrides)
    for server in [*custom_servers(configured), *SERVERS]:
        if server.server_id in disabled:
            console.print(f"已停用  {server.server_id}  {', '.join(server.extensions)}")
            continue
        try:
            ready = server.build_spawn(root, ctx) is not None
        except (OSError, RuntimeError, ValueError):
            ready = False
        console.print(f"{'就绪' if ready else '未安装'}  {server.server_id}  {', '.join(server.extensions)}")


@lsp_group.command("diagnostics")
@click.argument("path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
def lsp_diagnostics_command(path: Path) -> None:
    """Start the matching language server if needed and print fresh diagnostics for PATH."""
    from atlas.tools.workspace_lsp import query_lsp
    try:
        result = query_lsp(str(path.parent.resolve()), operation="diagnostics", path=path.name)
    except (OSError, RuntimeError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    console.print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    if not result.get("available"):
        raise click.ClickException(str(result.get("reason", "LSP diagnostics unavailable")))


@lsp_group.command("start")
@click.argument("path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
def lsp_start_command(path: Path) -> None:
    """Start the configured server for PATH and wait for its first fresh diagnostic result."""
    lsp_diagnostics_command(path)


@lsp_group.command("stop")
def lsp_stop_command() -> None:
    """Stop all local language-server processes owned by this Atlas process."""
    from atlas.lsp import shutdown_service
    shutdown_service()
    console.print("语言服务已停止。")


@main.command("review")
@click.option("--workspace", type=click.Path(exists=True, file_okay=False, path_type=Path), default=Path.cwd())
@click.option("--model", help="覆盖 Atlas 当前模型")
@click.option("--ci", is_flag=True, help="CI 非交互模式；发现 blocker/major 时退出码为 1")
@click.option("--json", "as_json", is_flag=True, help="输出机器可读 JSON")
@click.option("--output", type=click.Path(path_type=Path), help="原子写入完整 JSON 报告")
def review_command(workspace: Path, model: str | None, ci: bool, as_json: bool, output: Path | None) -> None:
    """Run parallel, read-only repository review layers over the whole Git workspace."""
    from atlas.review.engine import run_repository_review_sync
    try:
        report = run_repository_review_sync(str(workspace), model=model)
    except Exception as exc:  # noqa: BLE001 — CLI should return a clear nonzero CI failure
        raise click.ClickException(f"仓库审查失败：{type(exc).__name__}: {exc}") from exc
    serialized = json.dumps(report, ensure_ascii=False, indent=2)
    if output:
        output.parent.mkdir(parents=True, exist_ok=True)
        temporary = output.with_suffix(output.suffix + ".tmp")
        temporary.write_text(serialized + "\n", encoding="utf-8")
        temporary.replace(output)
    if as_json:
        click.echo(serialized)
    else:
        console.print(f"仓库审查完成：{report['file_count']} 个文件，{len(report['review_layers'])}/3 层 reviewer 完成，{len(report['findings'])} 条去重发现。")
        for finding in report["findings"]:
            console.print(f"[{finding['severity']}] {finding['file']}:{finding.get('line') or '?'} · {finding['title']} ({', '.join(finding['review_layers'])})")
        for layer, error in report["layer_errors"].items():
            console.print(f"审查层 {layer} 失败：{error}")
    if ci and (report["layer_errors"] or any(item["severity"] in {"blocker", "major"} for item in report["findings"])):
        raise SystemExit(1)


@main.command()
@click.option("--port", default=None, type=int, help="Server port (default: from config)")
@click.option("--host", default=None, help="Bind host (for example 127.0.0.1)")
@click.option("--reload", is_flag=True, help="Enable auto-reload")
@click.option("--safe-mode", is_flag=True, help="Start core services only; skip MCP, skill/plugin, and extension auto-start")
def serve(port: int | None, host: str | None, reload: bool, safe_mode: bool) -> None:
    """Start the Atlas backend server."""
    import uvicorn

    from atlas.config import get_config

    cfg = get_config()
    if safe_mode:
        os.environ["ATLAS_SAFE_MODE"] = "1"
        console.print("[yellow]安全模式：已跳过 MCP、技能/插件和扩展自动启动；退出服务后普通运行 atlas serve 可恢复。[/yellow]")
    actual_port = port or cfg.server_port
    host = host or cfg.server_host

    # 绑定失败是最晚才出现的信号：等 uvicorn 报 [Errno 10048] 时，模块已导入、
    # lifespan 已启动，上面糊着一屏启动日志，而且看不出占用者是谁。更糟的情况是
    # 端口被另一个 Atlas 占着——新窗口照样显示"已连接"，请求和设置全落到旧进程里，
    # 两个后端各写各的库。所以先探一次，把 PID 说出来。
    #
    # --reload 下不做探测：reloader 会派生子进程重新执行本函数，子进程必然探到
    # 父进程占着的端口，"端口被占"就会变成自己杀自己。开发热重载的误报代价比
    # 一次清晰的启失败更大。
    if not reload:
        from atlas.port_guard import describe, probe

        occupied = probe(host, actual_port)
        if occupied["listening"]:
            console.print(f"[red]{describe(occupied)}[/red]")
            raise SystemExit(2)

    console.print(f"[bold]Atlas[/bold] server starting on {host}:{actual_port}...")
    uvicorn.run(
        "atlas.server:app",
        host=host,
        port=actual_port,
        reload=reload,
    )


@main.command("web")
@click.option(
    "--workspace", type=click.Path(exists=True, file_okay=False, path_type=Path), default=None,
    help="新对话默认使用的工作目录（浏览器里仍可选择其它已授权目录）。",
)
@click.option("--port", default=None, type=int, help="Web 客户端端口（默认取配置里的后端端口）。")
@click.option("--host", default="127.0.0.1", show_default=True, help="绑定地址；非 loopback 自动生成访问令牌。")
@click.option("--no-open", is_flag=True, help="不自动打开浏览器，只打印网址。")
@click.option("--token", default=None, help="自定义访问令牌（8–256 个 URL 安全字符）；非 loopback 缺省时自动生成。")
def web_command(workspace: Path | None, port: int | None, host: str, no_open: bool, token: str | None) -> None:
    """Start the full Atlas workspace UI in a browser (ZCode-style `--web`)."""
    import secrets

    import uvicorn

    from atlas.config import get_config
    from atlas.web_client import (
        WebPortInUse,
        build_web_url,
        create_web_app,
        default_dist_dir,
        ensure_port_free,
        missing_web_build,
        open_web_browser,
        resolve_web_token,
    )

    cfg = get_config()
    actual_port = int(port or cfg.server_port)
    dist_dir = default_dist_dir()
    problem = missing_web_build(dist_dir)
    if problem:
        raise click.ClickException(problem)

    # L6: a bind failure is the latest possible signal. Probe first so an
    # already-running backend is named instead of looking like a dead web page.
    try:
        ensure_port_free(host, actual_port)
    except WebPortInUse as exc:
        console.print(f"[red]{exc}[/red]")
        raise SystemExit(2) from exc

    try:
        session_token = resolve_web_token(host, token)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc

    # OriginGuard trusts only token-bearing traffic. The browser session is
    # translated into this per-process credential by AtlasWebApp, so mint it
    # before atlas.server builds its app and reads the environment.
    os.environ.setdefault("ATLAS_API_TOKEN", secrets.token_urlsafe(32))
    from atlas.server import app as backend_app

    workspace_path = str(workspace.resolve()) if workspace is not None else None
    app = create_web_app(
        backend_app,
        dist_dir=dist_dir,
        host=host,
        port=actual_port,
        token=session_token,
        workspace=workspace_path,
    )
    url = build_web_url(host, actual_port, session_token)

    console.print("[bold]Atlas Web[/bold] 已启动。")
    click.echo(f"网址：{url}")
    if workspace_path:
        click.echo(f"默认工作区：{workspace_path}")
    if session_token:
        click.echo("访问令牌：已生成；首个带 token 的请求会换成 HttpOnly 会话 cookie。")
    click.echo(
        "浏览器模式仍不可用：选择/打开本机文件、系统窗口控制、截图与桌宠、"
        "全局快捷键、剪贴板图片读取。聊天、工作区文件与工具都由后端完成。"
    )
    click.echo("按 Ctrl+C 停止。")
    if not no_open:
        open_web_browser(url)
    try:
        # access_log=False keeps the first ?token=... request out of stderr logs.
        uvicorn.run(app, host=host, port=actual_port, access_log=False)
    except KeyboardInterrupt:
        pass
    finally:
        click.echo("Atlas Web 已停止。")


@main.group("dashboard")
def dashboard_group() -> None:
    """Start, inspect, or stop the loopback-only browser console."""


def _dashboard_control_file() -> Path:
    from atlas.dashboard_access import control_path

    return control_path()


@main.group("channel")
def channel_group() -> None:
    """Send messages through configured channel accounts."""


@channel_group.command("send")
@click.option("--channel", "channel_name", required=True, help="registered channel id")
@click.option("--target", required=True, help="platform conversation/user destination")
@click.option("--text", "message_text", required=True, help="message content")
@click.option("--wait-seconds", default=5, type=click.IntRange(0, 300), help="wait for delivery status")
def channel_send(channel_name: str, target: str, message_text: str, wait_seconds: int) -> None:
    """Queue a message and report its durable delivery/retry state."""
    import time
    import httpx
    from atlas.config import get_config

    base = f"http://127.0.0.1:{get_config().server_port}"
    try:
        with httpx.Client(timeout=10.0) as client:
            response = client.post(f"{base}/api/channels/send", json={
                "channel": channel_name, "target": target, "text": message_text,
            })
            if not response.is_success:
                detail = response.json().get("detail", f"HTTP {response.status_code}")
                raise click.ClickException(f"渠道消息未排队：{detail}")
            submitted = response.json()
            status = {"status": submitted.get("status", "pending"), "attempts": 0,
                      "message": "消息已排队，等待投递"}
            deadline = time.monotonic() + wait_seconds
            while wait_seconds and time.monotonic() < deadline and status["status"] not in {"delivered", "dead"}:
                time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))
                result = client.get(f"{base}/api/channels/delivery/{submitted['idempotency_key']}")
                if result.is_success:
                    status = result.json()
            console.print(f"{channel_name} → {target}: {status.get('message', status['status'])}; "
                          f"status={status['status']} attempts={status.get('attempts', 0)} "
                          f"idempotency_key={submitted['idempotency_key']}")
    except httpx.HTTPError as exc:
        raise click.ClickException(f"无法连接 Atlas 渠道网关：{type(exc).__name__}；请先启动 Atlas。") from exc


@dashboard_group.command("start")
@click.option("--port", default=None, type=int, help="Dashboard API port (default: Atlas server port)")
def dashboard_start(port: int | None) -> None:
    """Enable the local dashboard and start a loopback backend only when needed."""
    import httpx
    import secrets
    import subprocess
    import time
    from atlas.config import DATA_ROOT, get_config
    from atlas.dashboard_access import read_control
    from atlas.desktop_entry import prepare_api_token
    from atlas.origin_guard import _expected_api_token

    selected_port = port or get_config().server_port
    api_token = _expected_api_token() or prepare_api_token(DATA_ROOT / "data" / "runtime")
    control = _dashboard_control_file()
    prior = read_control(include_expired=True)
    shutdown_token = str(prior.get("shutdown_token") or "")
    try:
        response = _daemon_request("GET", "/api/health", selected_port, timeout=1.0)
        if not response.is_success:
            raise httpx.HTTPError(f"backend returned HTTP {response.status_code}")
    except httpx.HTTPError:
        control.parent.mkdir(parents=True, exist_ok=True)
        log_path = control.parent.parent / "logs" / "dashboard.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        shutdown_token = secrets.token_urlsafe(32)
        env = {**os.environ, "ATLAS_SHUTDOWN_TOKEN": shutdown_token, "ATLAS_API_TOKEN": api_token}
        flags = 0x00000008 | 0x00000200 if os.name == "nt" else 0
        with log_path.open("ab") as log_file:
            process = subprocess.Popen(
                [sys.executable, "-m", "atlas.cli", "serve", "--port", str(selected_port), "--host", "127.0.0.1"],
                env=env, cwd=os.getcwd(), stdin=subprocess.DEVNULL, stdout=log_file, stderr=log_file,
                creationflags=flags, start_new_session=os.name != "nt",
            )
        deadline = time.time() + 60
        while time.time() < deadline and process.poll() is None:
            try:
                response = _daemon_request("GET", "/api/health", selected_port, timeout=1.0)
                if response.is_success:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.5)
        else:
            raise click.ClickException(f"Atlas dashboard backend failed to start; see {log_path}")

    # Provision on the live backend: it may use a different DATA_ROOT from this
    # CLI process, and that backend is the process which validates the token.
    try:
        access = _daemon_request(
            "POST", "/api/dashboard/access", selected_port, api_token=api_token, timeout=5.0,
        )
        if not access.is_success:
            detail = access.json().get("detail", f"HTTP {access.status_code}")
            raise click.ClickException(f"无法启用本地控制台：{detail}")
        details = access.json()
    except httpx.HTTPError as exc:
        raise click.ClickException(f"无法连接 Atlas 后端以启用本地控制台：{type(exc).__name__}") from exc
    click.echo(f"本地控制台已启动：{details['url']}")
    click.echo(f"PID={details['pid']} · 仅 loopback · 访问令牌有效至 {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(details['expires_at']))}")


@dashboard_group.command("status")
def dashboard_status() -> None:
    """Show local dashboard and backend health without printing its token."""
    import httpx
    from atlas.dashboard_access import read_control

    info = read_control()
    if not info:
        console.print("本地控制台未运行。使用 atlas dashboard start 启动。")
        return
    try:
        response = _daemon_request("GET", "/api/health", int(info["port"]), timeout=2.0)
        if not response.is_success:
            raise httpx.HTTPError(f"HTTP {response.status_code}")
    except (httpx.HTTPError, KeyError, ValueError, TypeError) as exc:
        console.print(f"控制台记录存在，但 Atlas 后端不可用：{type(exc).__name__}")
        return
    console.print(f"本地控制台已就绪：http://127.0.0.1:{info['port']}/dashboard · PID={info['pid']} · loopback only")


@dashboard_group.command("stop")
def dashboard_stop() -> None:
    """Revoke dashboard access and stop only a backend launched by this command."""
    import json as json_module
    import time
    import httpx
    from atlas.dashboard_access import control_path, revoke_access

    path = control_path()
    try:
        info = json_module.loads(path.read_text(encoding="utf-8"))
    except (OSError, json_module.JSONDecodeError):
        console.print("本地控制台未运行。")
        revoke_access()
        return
    revoke_access()
    if info.get("owns_server"):
        port = int(info.get("port", 0))
        token = str(info.get("shutdown_token") or "")
        try:
            _daemon_request("POST", "/api/runtime/shutdown", port, token=token, timeout=3.0)
            deadline = time.time() + 30
            while time.time() < deadline:
                try:
                    _daemon_request("GET", "/api/health", port, timeout=0.5)
                except httpx.HTTPError:
                    break
                time.sleep(0.25)
            else:
                raise click.ClickException("Dashboard backend did not release its loopback port within 30 seconds")
        except (httpx.HTTPError, ValueError, TypeError) as exc:
            raise click.ClickException(f"Dashboard backend stop failed: {type(exc).__name__}") from exc
    console.print("本地控制台访问已撤销；由 dashboard 启动的后端已清理。")


@main.group()
def daemon() -> None:
    """Manage Atlas's independent, persistent automation server."""


def _daemon_control_file() -> Path:
    from atlas.config import DATA_ROOT
    return DATA_ROOT / "data" / "runtime" / "automation-daemon.json"


def _daemon_request(method: str, path: str, port: int, *, token: str = "",
                    api_token: str = "", timeout: float = 3.0):
    import httpx
    headers = {"X-Atlas-Backend-Shutdown-Token": token} if token else {}
    if api_token:
        headers["X-Atlas-Api-Token"] = api_token
    return httpx.request(method, f"http://127.0.0.1:{port}{path}", headers=headers, timeout=timeout)


@daemon.command("start")
@click.option("--port", default=None, type=int, help="API port (default: Atlas server port)")
def daemon_start(port: int | None) -> None:
    """Start a detached local server that keeps DBOS automations running after the UI exits."""
    import json as json_module
    import os
    import secrets
    import subprocess
    import time
    import httpx

    from atlas.config import get_config

    control = _daemon_control_file()
    selected_port = port or get_config().server_port
    if control.is_file():
        try:
            info = json_module.loads(control.read_text(encoding="utf-8"))
            response = _daemon_request("GET", "/api/health", int(info["port"]), timeout=1.0)
            if response.is_success:
                console.print(f"Automation daemon already running (pid={info['pid']}, port={info['port']}).")
                return
        except (OSError, ValueError, KeyError, TypeError, json_module.JSONDecodeError, httpx.HTTPError):
            pass
        control.unlink(missing_ok=True)

    try:
        occupied = _daemon_request("GET", "/api/health", selected_port, timeout=1.0)
        if occupied.is_success:
            raise click.ClickException(
                f"Atlas is already serving port {selected_port} without a daemon control record. "
                "Stop the current backend before starting the independent automation daemon."
            )
    except httpx.HTTPError:
        pass

    control.parent.mkdir(parents=True, exist_ok=True)
    log_path = control.parent.parent / "logs" / "automation-daemon.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    shutdown_token = secrets.token_urlsafe(32)
    env = {**os.environ, "ATLAS_AUTOMATION_DAEMON": "1", "ATLAS_SHUTDOWN_TOKEN": shutdown_token}
    flags = 0x00000008 | 0x00000200 if os.name == "nt" else 0
    with log_path.open("ab") as log_file:
        process = subprocess.Popen(
            [sys.executable, "-m", "atlas.cli", "serve", "--port", str(selected_port)],
            env=env, cwd=os.getcwd(), stdin=subprocess.DEVNULL,
            stdout=log_file, stderr=log_file, creationflags=flags,
            start_new_session=os.name != "nt",
        )
    deadline = time.time() + 60
    while time.time() < deadline and process.poll() is None:
        try:
            response = _daemon_request("GET", "/api/health", selected_port, timeout=1.0)
            if response.is_success:
                control.write_text(json_module.dumps({"pid": process.pid, "port": selected_port,
                    "shutdown_token": shutdown_token, "started_at": time.time()}, indent=2), encoding="utf-8")
                console.print(f"Automation daemon started (pid={process.pid}, port={selected_port}).")
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.5)
    raise click.ClickException(f"Automation daemon failed to become healthy; see {log_path}")


@daemon.command("status")
def daemon_status() -> None:
    """Show daemon health and active automation count."""
    import json as json_module
    import httpx

    control = _daemon_control_file()
    if not control.is_file():
        console.print("Automation daemon is not running.")
        return
    try:
        info = json_module.loads(control.read_text(encoding="utf-8"))
        health = _daemon_request("GET", "/api/health", int(info["port"]), timeout=2.0)
        response = _daemon_request("GET", "/api/automations", int(info["port"]), timeout=3.0)
        automations = response.json().get("automations", []) if response.is_success else []
        console.print(f"Automation daemon healthy (pid={info['pid']}, port={info['port']}); "
                      f"{sum(bool(item.get('enabled')) for item in automations)} enabled automations.")
        if not health.is_success:
            raise httpx.HTTPError("unhealthy")
    except (OSError, ValueError, KeyError, TypeError, json_module.JSONDecodeError, httpx.HTTPError):
        console.print("Automation daemon control record exists, but its server is not healthy.")


@daemon.command("stop")
def daemon_stop() -> None:
    """Gracefully stop the server and release its DBOS/data locks."""
    import json as json_module
    import time
    import httpx

    control = _daemon_control_file()
    if not control.is_file():
        console.print("Automation daemon is not running.")
        return
    try:
        info = json_module.loads(control.read_text(encoding="utf-8"))
        _daemon_request("POST", "/api/runtime/shutdown", int(info["port"]),
                        token=str(info.get("shutdown_token", "")), timeout=3.0)
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                _daemon_request("GET", "/api/health", int(info["port"]), timeout=0.5)
            except httpx.HTTPError:
                break
            time.sleep(0.25)
        else:
            raise click.ClickException("Daemon did not release its server port within 30 seconds")
    except (OSError, ValueError, KeyError, TypeError, json_module.JSONDecodeError) as exc:
        raise click.ClickException(f"Could not stop automation daemon: {exc}") from exc
    control.unlink(missing_ok=True)
    console.print("Automation daemon stopped; DBOS and data locks released.")


@daemon.command("enable-startup")
def daemon_enable_startup() -> None:
    """Start the detached daemon at Windows user login."""
    if os.name != "nt":
        raise click.ClickException("Automatic login startup is currently supported on Windows only.")
    import winreg
    command = f'"{sys.executable}" -m atlas.cli daemon start'
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", 0,
                        winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, "AtlasAutomationDaemon", 0, winreg.REG_SZ, command)
    console.print("Automation daemon will start at your next Windows login; closing the UI does not stop it.")


@daemon.command("disable-startup")
def daemon_disable_startup() -> None:
    """Remove Atlas's Windows login startup entry without stopping a running daemon."""
    if os.name != "nt":
        raise click.ClickException("Automatic login startup is currently supported on Windows only.")
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", 0,
                        winreg.KEY_SET_VALUE) as key:
        try:
            winreg.DeleteValue(key, "AtlasAutomationDaemon")
        except FileNotFoundError:
            pass
    console.print("Automation daemon will no longer start at Windows login; any running daemon remains active.")


def _moa_resolve_model(model_manager: Any, requested: str) -> tuple[str, str]:
    """Return the configured model ID and route name without exposing credentials."""
    key = requested.strip()
    row = next((item for item in model_manager.list_models()
                if key in {str(item.get("id") or ""), str(item.get("litellm_model") or "")}), None)
    if row is None:
        raise ValueError(f"未知模型：{key}")
    return str(row.get("id") or key), str(row.get("litellm_model") or row.get("id") or key)


async def _moa_pipeline(
    prompt: str, sample_models: list[str], synthesis_model: str, model_manager: Any,
    *, max_parallel: int = 4,
) -> dict[str, Any]:
    """Sample independent models concurrently, then ask the selected model to synthesize."""
    synthesis_id, synthesis_route = _moa_resolve_model(model_manager, synthesis_model)
    selected: list[tuple[str, str]] = []
    seen = {synthesis_route}
    for requested in sample_models:
        model_id, route = _moa_resolve_model(model_manager, requested)
        if route in seen:
            continue
        seen.add(route)
        selected.append((model_id, route))
        if len(selected) >= 8:
            break
    if not selected:
        raise ValueError("MoA 至少需要一个不同于合成模型的 --sample-model")

    semaphore = asyncio.Semaphore(max(1, min(8, int(max_parallel))))
    sample_system = "Independently answer the user's request. Be concise and include key facts or caveats."

    async def sample(model_id: str, route: str) -> dict[str, Any]:
        started = time.perf_counter()
        try:
            async with semaphore:
                result = await model_manager.model_router.complete_for(
                    route, "moa", [
                        {"role": "system", "content": sample_system},
                        {"role": "user", "content": prompt},
                    ], max_tokens=1200,
                )
            return {"model": model_id, "text": str(result.text)[:6000],
                    "latency_ms": int((time.perf_counter() - started) * 1000)}
        except Exception as exc:  # each sampler is independent; retain successes from the others
            return {"model": model_id, "error": type(exc).__name__,
                    "latency_ms": int((time.perf_counter() - started) * 1000)}

    samples = list(await asyncio.gather(*(sample(model_id, route) for model_id, route in selected)))
    successful = [item for item in samples if item.get("text")]
    if not successful:
        raise RuntimeError("所有 MoA 采样模型均失败：" + ", ".join(f"{row['model']} ({row['error']})" for row in samples))
    synthesis_messages = [
        {"role": "system", "content": (
            "Synthesize the independent model answers into one direct response to the original request. "
            "Resolve disagreements carefully, preserve uncertainty, and do not mention internal model routing."
        )},
        {"role": "user", "content": "Original request:\n" + prompt + "\n\nIndependent answers:\n" + "\n\n".join(
            f"[{item['model']}]\n{item['text']}" for item in successful
        )},
    ]
    try:
        result = await model_manager.model_router.complete_for(
            synthesis_route, "moa", synthesis_messages, max_tokens=1800,
        )
    except Exception as exc:
        raise RuntimeError(f"MoA synthesis failed: {type(exc).__name__}") from exc
    return {"synthesis_model": synthesis_id, "samples": samples, "answer": str(result.text)}


@main.command()
@click.option("--model", "-m", default=None, help="Model to use")
@click.option("--resume", "resume_id", default=None, help="Continue an existing conversation by id")
@click.option("--safe-mode", is_flag=True, help="Start with only Atlas core chat capabilities; skip plugin and extension startup")
@click.option("--toolsearch-mode", type=click.Choice(["all", "on-demand"]), default=None,
              help="Override the saved tool definition loading mode for this chat")
@click.option("--tui/--cli", "use_tui", default=True,
              help="Use the Rich terminal UI (default) or plain-text input/output")
def chat(model: str | None, resume_id: str | None, safe_mode: bool, toolsearch_mode: str | None,
         use_tui: bool) -> None:
    """Start an interactive chat session in the terminal."""
    from atlas.agent import AgentOrchestrator
    from atlas.memory import MemoryStore
    from atlas.models import ModelManager

    async def _chat() -> None:
        from rich.console import Console

        chat_console = console if use_tui else Console(no_color=True, highlight=False, markup=False)

        def chat_print(message: str, style: str | None = None, **kwargs: Any) -> None:
            rendered = f"[{style}]{message}[/{style}]" if use_tui and style else message
            chat_console.print(rendered, **kwargs)

        effective_tool_mode = _resolve_tool_search_mode(toolsearch_mode)
        model_mgr = ModelManager()
        if model:
            model_mgr.select(model)

        memory = MemoryStore()
        await memory.init()
        from atlas.config import DATA_ROOT
        from atlas.engine.session_migration import migrate_legacy_sessions

        migration = await migrate_legacy_sessions(DATA_ROOT / "engine", memory)
        if migration.status != "ready":
            raise RuntimeError(migration.error or "会话迁移失败；历史记录已保护。")

        orch = AgentOrchestrator(model_mgr=model_mgr, memory=memory)

        from atlas.ide_context import discover_ide_context, format_ide_context
        ide_context = await discover_ide_context()

        import uuid
        conv_id = resume_id or str(uuid.uuid4())
        existing_conversation = await memory.get_conversation(conv_id) if resume_id else None
        if not resume_id:
            await memory.save_conversation_metadata(conv_id, title_hint="CLI session")
        stored_workspace_value = (existing_conversation or {}).get("workspace")
        workspace_detached = bool(resume_id and existing_conversation and stored_workspace_value == "")
        stored_workspace = str(stored_workspace_value or "").strip()
        ide_workspace = str((ide_context or {}).get("workspace") or "").strip()
        candidate_workspace = stored_workspace or ide_workspace or str(Path.cwd())
        workspace = Path(candidate_workspace).expanduser().resolve()
        if not workspace.is_dir():
            workspace = Path.cwd().resolve()
        if not workspace_detached:
            await memory.update_conversation(conv_id, workspace=str(workspace))
        daybreak = _daybreak_enabled()

        chat_console.print(f"[bold]Atlas[/bold] v0.1.0 | Model: [cyan]{model_mgr.current_model}[/cyan]" if use_tui
                           else f"Atlas v0.1.0 | Model: {model_mgr.current_model}")
        chat_console.print(f"Terminal mode: {'TUI (Rich)' if use_tui else 'CLI (plain text)'}")
        if safe_mode:
            structlog.get_logger().info("cli.safe_mode.enabled", command="chat", skipped="plugins,extensions,market_skills")
            message = "安全模式已启用：本次 CLI 会话不启动插件/扩展服务；输入 quit/exit 退出，重新运行 atlas chat 可恢复正常模式。"
            chat_console.print(f"[yellow]{message}[/yellow]" if use_tui else message)
        chat_console.print(f"Conversation: [cyan]{conv_id}[/cyan] (resume with atlas chat --resume {conv_id})" if use_tui
                           else f"Conversation: {conv_id} (resume with atlas chat --resume {conv_id})")
        chat_console.print(f"Tool search mode: [cyan]{effective_tool_mode}[/cyan] (override with --toolsearch-mode)" if use_tui
                           else f"Tool search mode: {effective_tool_mode} (override with --toolsearch-mode)")
        instructions = ("Type /exit, /quit, quit, or exit to leave. /app [draft] opens this session in Atlas; "
                        "/cd <path>|--none and /pwd manage the workspace. /model <id> switches model; "
                        "/daybreak [on|off|status] controls long-task mode.\n")
        chat_console.print("Type [bold]/exit[/bold], [bold]/quit[/bold], [bold]quit[/bold], or [bold]exit[/bold] to leave. "
                           "[bold]/app [draft][/bold] opens this session in Atlas; [bold]/cd <path>|--none[/bold] and [bold]/pwd[/bold] manage the workspace. "
                           "[bold]/model <id>[/bold] switches model; [bold]/daybreak [on|off|status][/bold] controls long-task mode.\n"
                           if use_tui else instructions)
        if ide_context:
            file_hint = f" · 文件 {ide_context['file']}" if ide_context.get("file") else ""
            message = f"已发现 {ide_context.get('editor') or 'IDE'} 上下文：工作区 {ide_context.get('workspace')}{file_hint}；首次提问时附上。\n"
            chat_console.print(f"[dim]{message}[/dim]" if use_tui else message)
        attach_ide_context = bool(ide_context)

        # Native TUI: ``--tui`` is the default for an interactive terminal.
        # A redirected stdin/stdout keeps the line-oriented loop below so pipes
        # and tests never enter raw mode.
        if use_tui and sys.stdin.isatty() and sys.stdout.isatty():
            from atlas.tui import run_atlas_tui

            def _model_list() -> list[dict[str, Any]]:
                return [dict(item) for item in model_mgr.list_models()]

            async def _tui_resume_workflow(run_id: str) -> Any:
                """`/dwf resume` for the native TUI: replay the run's journal."""
                from atlas.agent import AgentRunContext
                from atlas.engine.kernel.workflow_tool import execute_workflow_tool
                from atlas.workflow.journal import WorkflowJournal

                graph = WorkflowJournal().load_graph(run_id)
                runtime = AgentRunContext(
                    workspace=str(graph.workspace),
                    cancel_event=asyncio.Event(),
                    pause_event=asyncio.Event(),
                    model=model_mgr.current_model,
                )
                return await execute_workflow_tool(
                    orch, runtime, {"resume_workflow_id": run_id},
                )

            async def _tui_dwf_handler(context: Any, argument: str) -> bool:
                from atlas.tui.slash import handle_dwf

                context.workflow_resume = _tui_resume_workflow
                return await handle_dwf(context, argument)

            async def _tui_app_handler(context: Any, argument: str) -> bool:
                """`/app [draft]` for the native TUI: open this session in Atlas."""
                draft = (argument or "").strip()
                if len(draft) > 12000:
                    context.write_error("草稿超过 12000 个字符；请缩短后重试。")
                    return True
                deep_link = f"atlas://conversation/{context.session.conversation_id}"
                if draft:
                    deep_link += "?" + urlencode({"draft": draft})
                try:
                    if not _queue_cli_desktop_handoff(context.session.conversation_id, draft):
                        _open_atlas_deep_link(deep_link)
                except OSError as exc:
                    context.write_error(
                        f"无法打开 Atlas 桌面端：{exc}\n请在 Atlas 地址栏打开：{deep_link}"
                    )
                    return True
                context.write("已请求 Atlas 打开当前会话；命令后附带的文本已作为草稿载入桌面输入框，需手动发送。")
                return True

            await run_atlas_tui(
                orch,
                conversation_id=conv_id,
                memory=memory,
                workspace=workspace,
                model=model_mgr.current_model,
                model_ids=lambda: [str(item.get("id", "")) for item in model_mgr.list_models()],
                model_lister=_model_list,
                model_selector=model_mgr.select,
                slash_handlers={"/app": _tui_app_handler, "/dwf": _tui_dwf_handler},
                initial_context=(
                    format_ide_context(ide_context)
                    if ide_context and attach_ide_context else None
                ),
                daybreak=daybreak,
                daybreak_notice=_daybreak_terminal_notice,
            )
            await memory.close()
            return

        while True:
            try:
                user_input = (chat_console.input("[bold green]You:[/bold green] ") if use_tui else input("You: ")).strip()
            except (EOFError, KeyboardInterrupt):
                chat_console.print("\nBye!")
                break

            if not user_input:
                continue

            if user_input.lower() in ("/exit", "/quit", "quit", "exit"):
                chat_console.print("Bye!")
                break

            if user_input == "/pwd":
                chat_print(f"工作目录：{workspace}")
                continue

            if user_input == "/cd" or user_input.startswith("/cd "):
                destination = user_input.partition(" ")[2].strip()
                if not destination:
                    chat_print("用法：/cd <目录绝对路径> | /cd --none（清除会话目录关联，保留当前终端目录）")
                    continue
                try:
                    if destination == "--none":
                        await memory.update_conversation(conv_id, workspace="")
                        workspace = Path.cwd().resolve()
                        chat_print(f"已清除会话工作目录关联；当前终端目录：{workspace}")
                    else:
                        target = Path(destination).expanduser().resolve(strict=True)
                        if not target.is_dir():
                            chat_print(f"不是目录：{target}")
                            continue
                        os.chdir(target)
                        workspace = target
                        await memory.update_conversation(conv_id, workspace=str(workspace))
                        chat_print(f"工作目录：{workspace}")
                except (OSError, RuntimeError) as exc:
                    chat_print(f"切换工作目录失败：{exc}")
                continue

            if user_input == "/app" or user_input.startswith("/app "):
                draft = user_input.partition(" ")[2].strip()
                if len(draft) > 12000:
                    chat_print("草稿超过 12000 个字符；请缩短后重试。")
                    continue
                deep_link = f"atlas://conversation/{conv_id}"
                if draft:
                    deep_link += "?" + urlencode({"draft": draft})
                try:
                    if not _queue_cli_desktop_handoff(conv_id, draft):
                        _open_atlas_deep_link(deep_link)
                except OSError as exc:
                    chat_print(f"无法打开 Atlas 桌面端：{exc}\n请在 Atlas 地址栏打开：{deep_link}")
                    continue
                chat_print("已请求 Atlas 打开当前会话；命令后附带的文本已作为草稿载入桌面输入框，需手动发送。")
                continue

            if user_input == "/daybreak" or user_input.startswith("/daybreak "):
                args = user_input.partition(" ")[2].strip().lower()
                if args not in {"", "on", "off", "status"}:
                    chat_print("用法：/daybreak [on|off|status]")
                else:
                    if args == "status":
                        pass
                    else:
                        daybreak = args == "on" if args else not daybreak
                        try:
                            _set_daybreak_enabled(daybreak)
                        except OSError as exc:
                            chat_print(f"Daybreak 设置保存失败：{exc}", "red")
                            continue
                    chat_print(f"Daybreak 长任务模式{'已开启' if daybreak else '已关闭'}")
                continue

            if user_input.startswith("/model "):
                new_model = user_input.split(" ", 1)[1].strip()
                try:
                    model_mgr.select(new_model)
                    chat_print(f"Switched to {new_model}", "cyan")
                except ValueError as e:
                    chat_print(str(e), "red")
                continue

            if user_input == "/models":
                for m in model_mgr.list_models():
                    star = " *" if m["selected"] else ""
                    fav = " ★" if m["favorite"] else ""
                    chat_print(f"  {m['id']}{star}{fav} — {m['name']}")
                continue

            # Save user message and run agent
            await memory.save_conversation_metadata(conv_id, title_hint=user_input)

            if attach_ide_context and ide_context:
                user_input = f"{format_ide_context(ide_context)}\n\nUser request:\n{user_input}"
                attach_ide_context = False

            if daybreak:
                from atlas.daybreak import daybreak_prompt
                user_input = daybreak_prompt(user_input)

            chat_print(f"{model_mgr.current_model} > ", "bold")
            full = ""
            run_kwargs: dict[str, Any] = {"workspace": str(workspace), "workspace_trusted": True}
            from atlas.project_context import project_scoped_events
            events = orch.run(user_input, conv_id, **run_kwargs)
            async for event in project_scoped_events(None, events,
                    config_override={"library": {"tool_search_mode": effective_tool_mode}}, session_id=conv_id):
                if event["type"] == "chunk":
                    print(event["content"], end="", flush=True)
                    full += event["content"]
                elif event["type"] == "error":
                    chat_print(f"\nError: {event['detail']}", "red")
                    if daybreak:
                        _daybreak_terminal_notice("遇到错误")
                elif event["type"] == "done":
                    print()  # newline after streaming
                    if daybreak:
                        _daybreak_terminal_notice("已完成")
            print()  # blank line between turns

        await memory.close()

    asyncio.run(_chat())


@main.command("moa")
@click.option("--print", "-p", "prompt_text", default=None,
              help="一次性任务；缺省时从 stdin 读取，与 atlas run --print 一致")
@click.option("--model", "synthesis_model", default=None, help="答案合成模型（默认当前所选模型）")
@click.option("--sample-model", multiple=True, help="采样模型 ID；可重复指定，未指定时读取 MoA 配置")
@click.option("--max-references", type=click.IntRange(1, 8), default=None,
              help="最多采样模型数（默认使用配置值，范围 1–8）")
@click.option("--parallelism", type=click.IntRange(1, 8), default=4, show_default=True,
              help="最多并发采样请求数")
@click.option("--output-format", type=click.Choice(["text", "json"]), default="text", show_default=True,
              help="输出合成答案，或输出包含采样结果的 JSON")
def moa(prompt_text: str | None, synthesis_model: str | None, sample_model: tuple[str, ...],
        max_references: int | None, parallelism: int, output_format: str) -> None:
    """Concurrently sample multiple models, then synthesize their answers."""
    from atlas.config import get_config
    from atlas.models import ModelManager

    prompt = prompt_text
    if prompt is None and not sys.stdin.isatty():
        prompt = sys.stdin.read()
    if not prompt or not prompt.strip():
        raise click.ClickException('缺少任务：用 -p "<任务>" 或通过 stdin 传入')
    model_manager = ModelManager()
    synthesizer = synthesis_model or model_manager.current_model
    configured = get_config().get("moa.reference_models", []) or []
    if isinstance(configured, str):
        configured = [configured]
    if not isinstance(configured, list):
        configured = []
    try:
        configured_limit = max(1, min(8, int(get_config().get("moa.max_references", 3))))
    except (TypeError, ValueError):
        configured_limit = 3
    limit = max_references or configured_limit
    references = list(sample_model) if sample_model else [str(item) for item in configured if str(item).strip()]
    if not references:
        references = ["deepseek-v3"]
    references = references[:limit]
    try:
        result = asyncio.run(_moa_pipeline(
            prompt.strip(), references, synthesizer, model_manager, max_parallel=parallelism,
        ))
    except (ValueError, RuntimeError) as exc:
        raise click.ClickException(str(exc)) from exc
    if output_format == "json":
        print(json.dumps(result, ensure_ascii=False))
        return
    for item in result["samples"]:
        status = f"失败：{item['error']}" if item.get("error") else f"{item['latency_ms']} ms"
        print(f"[{item['model']}] ({status})")
        if item.get("text"):
            print(item["text"])
        print()
    print(f"[合成 · {result['synthesis_model']}]\n{result['answer']}")


@main.command()
def version() -> None:
    """Show Atlas version."""
    from atlas import __version__

    console.print(f"Atlas v{__version__}")


@main.command("config-migrate")
@click.option("--rollback", is_flag=True, help="Restore sanitized pre-v2 config/settings backups")
def config_migrate(rollback: bool) -> None:
    """Show or run the versioned local config migration; credentials remain in the OS keyring."""
    from atlas.config import CONFIG_PATH, USER_SETTINGS_PATH
    from atlas.config_migrations import migrate_configuration, rollback_configuration_migration

    if rollback:
        restored = rollback_configuration_migration(CONFIG_PATH, USER_SETTINGS_PATH)
        console.print(json.dumps({"rollback": restored}, ensure_ascii=False))
        return
    result = migrate_configuration(CONFIG_PATH, USER_SETTINGS_PATH)
    console.print(json.dumps(result, ensure_ascii=False))
    if result.get("config_error") or result.get("settings_error"):
        raise click.ClickException("配置迁移未完成；原文件已保留，请修复系统凭据库后重试。")


@main.command("notify")
@click.option("--mode", "mode", type=click.Choice(["bell", "osc9", "off"]), default=None,
              help="Set the default terminal notification mode")
@click.option("--command-arg", "command_args", multiple=True,
              help="Append one argv entry to the external notify command; repeat to add arguments")
@click.option("--clear-command", is_flag=True, help="Remove the saved external notify command")
def notify_command(mode: str | None, command_args: tuple[str, ...], clear_command: bool) -> None:
    """Configure content-free completion notifications for `atlas exec`."""
    from atlas.config import load_user_settings, save_user_settings
    from atlas.cli_notifications import notification_config

    settings = load_user_settings()
    current_mode, current_command = notification_config(settings)
    if mode is not None:
        settings["cli_notify_mode"] = mode
    if clear_command:
        settings["cli_notify_command"] = []
    elif command_args:
        settings["cli_notify_command"] = list(command_args)
    if mode is not None or clear_command or command_args:
        try:
            save_user_settings(settings)
        except OSError as exc:
            raise click.ClickException(f"Could not save CLI notification settings: {exc}") from exc
        current_mode, current_command = notification_config(settings)
    command_state = f"configured ({len(current_command)} argv entries)" if current_command else "not configured"
    console.print(f"CLI notification mode: {current_mode}; external command: {command_state}.")


@main.command("exec")
@click.argument("prompt", required=False)
@click.option("--model", "-m", default=None, help="Model to use")
@click.option("--image", "images", multiple=True, type=click.Path(path_type=Path),
              help="Attach a local PNG, JPEG, or WebP image (repeatable; up to four images)")
@click.option("--workspace", "--cwd", type=click.Path(file_okay=False, path_type=Path), default=".",
              show_default=True, help="Workspace directory for this run")
@click.option("--conversation-id", "--resume", default=None, help="Resume an existing Atlas conversation")
@click.option("--output-format", type=click.Choice(["text", "jsonl"]), default="text",
              show_default=True, help="Stream plain text or one JSON object per event")
@click.option("--notify-mode", type=click.Choice(["bell", "osc9", "off"]), default=None,
              help="Override the saved completion notification mode for this run")
@click.option("--json", "json_output", is_flag=True, help="Alias for --output-format jsonl")
@click.option("--output-schema", type=click.Path(dir_okay=False, path_type=Path), default=None,
              help="Require the final response to match this JSON Schema file")
@click.option("--output-last-message", type=click.Path(dir_okay=False, path_type=Path), default=None,
              help="Write the final assistant response to this file")
@click.option("--usage-file", type=click.Path(dir_okay=False, path_type=Path), default=None,
              help="Atomically write versioned token and estimated-cost usage JSON")
@click.option("--approve-writes", is_flag=True,
              help="Approve write-capable tool calls for this non-interactive run")
@click.option("--project-id", default=None, help="Run within one Atlas project configuration/credential scope")
@click.option("--agent-id", default=None, help="Include this agent's enabled skill collection")
@click.option("--config-override", type=click.Path(dir_okay=False, path_type=Path), default=None,
              help="Apply a strict temporary JSON config override for this run only")
@click.option("--toolsearch-mode", type=click.Choice(["all", "on-demand"]), default=None,
              help="Override the saved tool definition loading mode for this run")
@click.option("--ignore-project-config", is_flag=True, help="Ignore the selected project's saved config for this run")
@click.option("--ignore-workspace-rules", is_flag=True, help="Skip AGENTS.md / CLAUDE.md workspace instructions for this run")
@click.option("--skills", "preload_skills", multiple=True, help="Preload one or more named skills for this run (repeatable or comma-separated)")
@click.option("--skills-file", type=click.Path(dir_okay=False, path_type=Path), default=None, help="Read preloaded skill names from a UTF-8 text file (one name per line)")
def exec_command(
    prompt: str | None, model: str | None, images: tuple[Path, ...], workspace: Path,
    conversation_id: str | None, output_format: str, notify_mode: str | None, json_output: bool,
    output_schema: Path | None, output_last_message: Path | None, usage_file: Path | None, approve_writes: bool,
    project_id: str | None, agent_id: str | None, config_override: Path | None, ignore_project_config: bool,
    ignore_workspace_rules: bool, preload_skills: tuple[str, ...], skills_file: Path | None,
    toolsearch_mode: str | None,
) -> None:
    """Run one non-interactive agent turn; PROMPT may also come from stdin."""
    if json_output:
        output_format = "jsonl"
    exec_run_id = str(uuid.uuid4())
    usage_rows: list[dict[str, Any]] = []
    jsonl_stream = None
    if output_format == "jsonl":
        from atlas.cli_events import ExecJSONLStream

        jsonl_stream = ExecJSONLStream(conversation_id or str(uuid.uuid4()))
    exec_session_id = conversation_id or (jsonl_stream.session_id if jsonl_stream else str(uuid.uuid4()))
    from atlas.agent import AgentOrchestrator
    from atlas.config import DATA_ROOT
    from atlas.cli_notifications import emit_cli_notification, notification_config
    from atlas.memory import MemoryStore
    from atlas.models import ModelManager
    from atlas.project_context import project_scoped_events, validate_config_override

    user_prompt = prompt if prompt is not None else sys.stdin.read()
    user_prompt = user_prompt.strip()
    if not user_prompt:
        raise click.UsageError("PROMPT or non-empty stdin input is required.")
    root = workspace.expanduser().resolve()
    if not root.is_dir():
        raise click.BadParameter(f"workspace is not a directory: {root}", param_hint="--workspace")
    try:
        image_data_urls, image_manifest = _prepare_exec_images(images)
    except (OSError, ValueError) as exc:
        if output_format == "jsonl":
            assert jsonl_stream is not None
            jsonl_stream.emit("error", code="invalid_image", category="input", message=str(exc))
            jsonl_stream.emit("turn.failed", error={"code": "invalid_image", "message": str(exc)})
            jsonl_stream.emit("end", status="failed")
            sys.exit(EXIT_USAGE)
        raise click.BadParameter(str(exc), param_hint="--image") from exc
    ide_context: dict[str, Any] | None = None
    try:
        from atlas.ide_context import discover_ide_context

        ide_context = asyncio.run(discover_ide_context(cwd=root))
    except (OSError, RuntimeError, ValueError):
        ide_context = None
    if ide_context:
        if root == Path.cwd().resolve() and ide_context.get("workspace"):
            detected_workspace = Path(str(ide_context["workspace"])).expanduser().resolve()
            if detected_workspace.is_dir():
                root = detected_workspace
        from atlas.ide_context import format_ide_context

        user_prompt = f"{format_ide_context(ide_context)}\n\nUser request:\n{user_prompt}"
        if output_format != "jsonl":
            print(f"IDE context attached ({ide_context.get('editor') or 'IDE'}; workspace {root}).", file=sys.stderr)
    temporary_config = None
    if config_override:
        try:
            raw_override = json.loads(config_override.read_text(encoding="utf-8"))
            temporary_config = validate_config_override(raw_override)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            raise click.BadParameter(f"invalid temporary config override: {exc}", param_hint="--config-override") from exc
    override_mode = (temporary_config or {}).get("library", {}).get("tool_search_mode") if isinstance((temporary_config or {}).get("library", {}), dict) else None
    effective_tool_mode = _resolve_tool_search_mode(toolsearch_mode or (str(override_mode) if override_mode else None))
    tool_config = dict(temporary_config or {})
    library_override = dict(tool_config.get("library", {}) or {})
    library_override["tool_search_mode"] = effective_tool_mode
    tool_config["library"] = library_override
    temporary_config = tool_config
    print(f"Tool search mode: {effective_tool_mode} (override with --toolsearch-mode)", file=sys.stderr)
    requested_skills = [name.strip() for value in preload_skills for name in value.split(",") if name.strip()]
    if skills_file:
        try:
            requested_skills.extend(line.strip() for line in skills_file.read_text(encoding="utf-8").splitlines()
                                    if line.strip() and not line.lstrip().startswith("#"))
        except OSError as exc:
            raise click.BadParameter(f"cannot read skills file: {exc}", param_hint="--skills-file") from exc
    requested_skills = list(dict.fromkeys(requested_skills))
    schema: dict[str, Any] | None = None
    if output_schema:
        try:
            schema = json.loads(output_schema.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise click.BadParameter(f"cannot read JSON Schema: {exc}", param_hint="--output-schema") from exc

    async def _run_once() -> str:
        model_mgr = ModelManager()
        if model:
            model_mgr.select(model)
        memory = MemoryStore()
        await memory.init()
        try:
            from atlas.engine.session_migration import migrate_legacy_sessions

            migration = await migrate_legacy_sessions(DATA_ROOT / "engine", memory)
            if migration.status != "ready":
                raise RuntimeError(migration.error or "历史会话尚未完成安全迁移")
            conv_id = conversation_id or (jsonl_stream.session_id if jsonl_stream else exec_session_id)
            await memory.save_conversation_metadata(conv_id, title_hint=user_prompt)
            orchestrator = AgentOrchestrator(model_mgr=model_mgr, memory=memory)
            active_skill_instructions: list[dict[str, str]] = []
            agent_skills: list[str] = []
            if agent_id:
                from atlas.config import get_config
                from atlas.skills.agent_collections import AgentSkillCollections
                from atlas.skills.registry import SkillRegistry

                registry_path = get_config().db_path.parent / "skill-registry.db"
                if registry_path.is_file():
                    agent_skills = [str(item["skill_name"]) for item in
                                    AgentSkillCollections(SkillRegistry(registry_path)).effective_skills(agent_id)]
            if project_id and not ignore_project_config:
                try:
                    from atlas.project_settings import load_project_config

                    project_skills = load_project_config(project_id).get("active_skills", [])
                    if isinstance(project_skills, list):
                        agent_skills.extend(name.strip() for name in project_skills
                                            if isinstance(name, str) and name.strip())
                except (OSError, ValueError):
                    agent_skills = list(agent_skills)
            effective_preload = list(dict.fromkeys([*agent_skills, *requested_skills]))
            if effective_preload:
                from atlas.config import get_config
                from atlas.skills import (
                    SkillManager,
                    default_skill_sources,
                    skill_source_config_overrides,
                )
                skill_manager = SkillManager()
                for source in default_skill_sources(
                    workspace=root,
                    **skill_source_config_overrides(get_config()),
                ):
                    skill_manager.register_skill_source(source)
                await skill_manager.scan_skills()
                unknown = [name for name in effective_preload if skill_manager.get_skill(name) is None]
                if unknown:
                    raise click.BadParameter(f"skills not found in the current project/agent scope: {', '.join(unknown)}", param_hint="--skills")
                for name in effective_preload:
                    info = skill_manager.get_skill(name)
                    content = await skill_manager.activate(name)
                    if not content:
                        raise click.ClickException(f"skill could not be loaded: {name}")
                    active_skill_instructions.append({"name": name, "path": info.path, "content": str(content)})
                if output_format != "jsonl":
                    print(f"Preloaded skills: {', '.join(effective_preload)}", file=sys.stderr)
            async def approve_once(event_id: str, tool_name: str, arguments: dict[str, Any]) -> str:
                return "allow" if approve_writes else "deny"

            failed = False
            cancelled = False
            if output_format == "jsonl":
                assert jsonl_stream is not None
                jsonl_stream.emit("start")
                jsonl_stream.emit("turn.started", status="running")
                jsonl_stream.emit("skills.preloaded", skills=[{
                    "name": item["name"], "path": item.get("path", ""),
                    "source": getattr(skill_manager.get_skill(str(item["name"])), "source", "unknown") if effective_preload else "unknown",
                    "scope": "agent_or_project" if str(item["name"]) in agent_skills else "explicit",
                } for item in active_skill_instructions])
                user_item_id = jsonl_stream.start_item("user_message", text=user_prompt, images=image_manifest)
                input_event: dict[str, Any] = {"type": "input", "session_id": conv_id, "text": user_prompt}
                if image_manifest:
                    input_event["images"] = image_manifest
                jsonl_stream.emit_legacy(input_event)
                jsonl_stream.complete_item(user_item_id, "user_message", text=user_prompt, images=image_manifest)
            final_text = ""
            validation_error = ""
            structured_output: Any = None
            assistant_item_id: str | None = None
            assistant_segments: list[str] = []
            tool_item_ids: dict[str, str] = {}

            def finish_assistant_item(status: str) -> None:
                nonlocal assistant_item_id
                if assistant_item_id is None:
                    return
                assert jsonl_stream is not None
                jsonl_stream.complete_item(assistant_item_id, "assistant_message",
                                           text="".join(assistant_segments), status=status)
                assistant_item_id = None

            for attempt in range(3):
                parts: list[str] = []
                run_prompt = user_prompt
                if _daybreak_enabled():
                    from atlas.daybreak import daybreak_prompt
                    run_prompt = daybreak_prompt(run_prompt)
                if schema is not None:
                    run_prompt += "\n\nReturn only a JSON value that strictly matches this JSON Schema:\n" + json.dumps(schema, ensure_ascii=False)
                    if attempt:
                        run_prompt += f"\nYour previous response failed schema validation: {validation_error}. Rewrite it now."
                run_events = orchestrator.run(
                    run_prompt, conv_id, workspace=str(root), workspace_trusted=True,
                    run_id=exec_run_id,
                    image_attachments=image_data_urls or None,
                    permission_mode="ask_writes",
                    project_id=project_id,
                    ignore_workspace_rules=ignore_workspace_rules,
                    approval_callback=approve_once if approve_writes else None,
                    active_skill_instructions=active_skill_instructions or None,
                )
                async for event in project_scoped_events(
                    project_id, run_events, config_override=temporary_config,
                    ignore_project_config=ignore_project_config,
                    session_id=conv_id,
                ):
                    kind = event.get("type")
                    if kind == "chunk":
                        part = str(event.get("content", "")); parts.append(part)
                        if output_format == "jsonl":
                            assert jsonl_stream is not None
                            if assistant_item_id is None:
                                assistant_segments = []
                                assistant_item_id = jsonl_stream.start_item("assistant_message")
                            assistant_segments.append(part)
                            jsonl_stream.emit("text_delta", item_id=assistant_item_id, text=part)
                        else:
                            print(part, end="", flush=True)
                    elif kind in {"run_usage", "usage"}:
                        usage = event.get("usage")
                        usage_rows.append(dict(usage) if isinstance(usage, dict) else dict(event))
                        if output_format == "jsonl":
                            assert jsonl_stream is not None
                            jsonl_stream.emit_legacy(event)
                    elif output_format == "jsonl" and kind in {"tool_call", "tool_result"}:
                        assert jsonl_stream is not None
                        if kind == "tool_call":
                            if assistant_item_id is not None:
                                jsonl_stream.complete_item(assistant_item_id, "assistant_message",
                                                           text="".join(assistant_segments), status="completed")
                                assistant_item_id = None
                            tool_id = str(event.get("id") or f"tool_{len(tool_item_ids)}")
                            tool_item_ids[tool_id] = jsonl_stream.start_item(
                                "tool_call", call_id=tool_id, name=str(event.get("name", "")),
                                arguments=event.get("arguments", {}),
                            )
                        jsonl_stream.emit_legacy(event)
                        if kind == "tool_result":
                            tool_id = str(event.get("id") or "")
                            item_id = tool_item_ids.pop(tool_id, None)
                            if item_id is not None:
                                jsonl_stream.complete_item(
                                    item_id, "tool_call", call_id=tool_id, name=str(event.get("name", "")),
                                    arguments=event.get("arguments", {}), result=event.get("content"),
                                    status="failed" if event.get("is_error") else "completed",
                                )
                    if kind == "tool_call":
                        # Text before a tool call is narration ("let me read the file"); the final
                        # answer is what the model says after its last tool call.
                        parts = []
                    elif kind == "error":
                        failed = True
                        if output_format == "jsonl":
                            assert jsonl_stream is not None
                            jsonl_stream.emit("error", code=str(event.get("category") or "agent_error"),
                                              category=str(event.get("category") or "agent"),
                                              message="Agent run failed; see stderr for local diagnostics.")
                        print(str(event.get("detail", "Agent run failed")), file=sys.stderr)
                    elif kind in {"cancelled", "run.cancelled"}:
                        cancelled = True
                final_text = "".join(parts)
                if failed:
                    finish_assistant_item("failed")
                    break
                if cancelled:
                    finish_assistant_item("interrupted")
                    break
                if schema is None:
                    finish_assistant_item("completed")
                    break
                try:
                    import jsonschema
                    final_text = _strip_json_fence(final_text)
                    structured_output = json.loads(final_text)
                    jsonschema.validate(structured_output, schema)
                    validation_error = ""
                    break
                except Exception as exc:
                    validation_error = str(exc)
                    if attempt == 2:
                        failed = True
                        print(f"Final response did not match --output-schema: {validation_error}", file=sys.stderr)
                if output_format == "jsonl" and assistant_item_id is not None:
                    item_status = "superseded" if validation_error and not failed else "failed" if failed else "completed"
                    finish_assistant_item(item_status)
            if output_last_message:
                output_last_message.parent.mkdir(parents=True, exist_ok=True)
                output_last_message.write_text(final_text, encoding="utf-8")
            if output_format == "jsonl":
                assert jsonl_stream is not None
                if failed and validation_error:
                    jsonl_stream.emit("error", code="schema_validation", category="validation",
                                      message="Final response did not match --output-schema.")
                jsonl_stream.complete_open_items(reason="turn_cancelled" if cancelled else "turn_failed")
                final_event: dict[str, Any] = {"type": "final", "session_id": conv_id, "text": final_text}
                if schema is not None and not failed:
                    final_event["structured"] = structured_output
                jsonl_stream.emit_legacy(final_event)
                terminal = "failed" if failed else "cancelled" if cancelled else "completed"
                if terminal == "failed":
                    jsonl_stream.emit("turn.failed", error={"code": "turn_failed", "message": "Agent run failed."})
                elif terminal == "cancelled":
                    jsonl_stream.emit("turn.cancelled", reason="user_cancelled")
                else:
                    jsonl_stream.emit("turn.completed", status="completed")
                jsonl_stream.emit("end", status=terminal)
            elif final_text:
                print()
            if _daybreak_enabled():
                _daybreak_terminal_notice("遇到错误" if failed else "已取消" if cancelled else "已完成")
            return "failed" if failed else "cancelled" if cancelled else "completed"
        finally:
            await memory.close()

    saved_mode, notify_argv = notification_config()
    effective_notify_mode = notify_mode or saved_mode
    def persist_usage(status: str) -> None:
        if usage_file is None:
            return
        from atlas.config import get_config
        selected_model = model or get_config().default_model
        try:
            _write_cli_usage_file(usage_file, _cli_usage_record(
                run_id=exec_run_id, session_id=exec_session_id, status=status,
                model=selected_model, rows=usage_rows,
            ))
        except OSError as exc:
            raise click.ClickException(f"cannot write usage file {usage_file}: {exc}") from exc

    try:
        completion_status = asyncio.run(_run_once())
    except KeyboardInterrupt:
        persist_usage("cancelled")
        if output_format == "jsonl":
            assert jsonl_stream is not None
            jsonl_stream.complete_open_items(reason="user_cancelled")
            jsonl_stream.emit("turn.cancelled", reason="user_cancelled")
            jsonl_stream.emit("end", status="cancelled")
        emit_cli_notification("cancelled", mode=effective_notify_mode, command=notify_argv)
        sys.exit(130)
    except (OSError, RuntimeError, ValueError) as exc:
        persist_usage("failed")
        if output_format == "jsonl":
            assert jsonl_stream is not None
            jsonl_stream.complete_open_items(reason="run_failed")
            jsonl_stream.emit("error", code="run_failed", category="runtime",
                              message="Atlas CLI could not complete the run; see stderr for local diagnostics.")
            jsonl_stream.emit("turn.failed", error={"code": "run_failed", "message": "Run failed."})
            jsonl_stream.emit("end", status="failed")
        emit_cli_notification("failed", mode=effective_notify_mode, command=notify_argv)
        raise click.ClickException(str(exc)) from exc
    except Exception as exc:
        persist_usage("failed")
        emit_cli_notification("failed", mode=effective_notify_mode, command=notify_argv)
        raise click.ClickException(str(exc)) from exc
    persist_usage(completion_status)
    emit_cli_notification(completion_status, mode=effective_notify_mode, command=notify_argv)
    if completion_status == "failed":
        sys.exit(EXIT_RUN_FAILED)
    if completion_status == "cancelled":
        sys.exit(130)


@main.command("app-server")
@click.option("--workspace", type=click.Path(file_okay=False, path_type=Path), default=".",
              show_default=True, help="Default workspace for sessions")
def app_server_command(workspace: Path) -> None:
    """Start the newline-delimited JSON-RPC SDK server on stdin/stdout."""
    from atlas.tools.app_server import serve_stdio

    root = workspace.expanduser().resolve()
    if not root.is_dir():
        raise click.BadParameter(f"workspace is not a directory: {root}", param_hint="--workspace")
    try:
        asyncio.run(serve_stdio(workspace=str(root), protocol="app-server"))
    except (OSError, RuntimeError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc


@main.command("acp")
@click.option("--workspace", type=click.Path(file_okay=False, path_type=Path), default=".",
              show_default=True, help="Default workspace for ACP sessions")
def acp_command(workspace: Path) -> None:
    """Run Atlas as an Agent Client Protocol (ACP) stdio agent."""
    from atlas.tools.app_server import serve_stdio

    root = workspace.expanduser().resolve()
    if not root.is_dir():
        raise click.BadParameter(f"workspace is not a directory: {root}", param_hint="--workspace")
    try:
        asyncio.run(serve_stdio(workspace=str(root), protocol="acp"))
    except (OSError, RuntimeError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc


def _hub_control_file() -> Any:
    from pathlib import Path

    from atlas.config import get_config

    return Path(get_config().db_path).parent / "hub.json"


def _hub_request(method: str, path: str, port: int, timeout: float = 3.0):
    import httpx

    return httpx.request(method, f"http://127.0.0.1:{port}{path}", timeout=timeout)


@main.group()
def hub() -> None:
    """Run the detached background Hub (scheduler + durable + local agent)."""


@hub.command("start")
@click.option("--port", default=None, type=int, help="Hub port (default 8793)")
def hub_start(port: int | None) -> None:
    """Start the Hub as a detached background process."""
    import json
    import os
    import subprocess
    import sys
    import time

    import httpx


    control = _hub_control_file()
    if control.is_file():
        try:
            info = json.loads(control.read_text(encoding="utf-8"))
            _hub_request("GET", "/health", int(info["port"]), timeout=1.0)
            console.print(f"[yellow]Hub already running on port {info['port']}.[/yellow]")
            return
        except (OSError, httpx.HTTPError, json.JSONDecodeError, KeyError, TypeError, ValueError):
            control.unlink(missing_ok=True)

    hub_port = port or int(os.environ.get("ATLAS_HUB_PORT", "8793"))
    env = {**os.environ, "ATLAS_HUB_PORT": str(hub_port)}
    flags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    process = subprocess.Popen(
        [sys.executable, "-m", "atlas.runtime.hub"],
        env=env, creationflags=flags, cwd=os.getcwd(),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    deadline = time.time() + 30
    while time.time() < deadline:
        try:
            _hub_request("GET", "/health", hub_port, timeout=1.0)
            control.write_text(json.dumps({"pid": process.pid, "port": hub_port}), encoding="utf-8")
            console.print(f"[green]Hub started[/green] pid={process.pid} port={hub_port}")
            return
        except httpx.HTTPError:
            time.sleep(0.5)
    console.print("[red]Hub did not become healthy in time.[/red]")


@hub.command("stop")
def hub_stop() -> None:
    """Stop a running Hub."""
    import json

    import httpx

    control = _hub_control_file()
    if not control.is_file():
        console.print("[yellow]Hub is not running (no control file).[/yellow]")
        return
    info = json.loads(control.read_text(encoding="utf-8"))
    try:
        _hub_request("POST", "/shutdown", int(info["port"]), timeout=3.0)
        console.print("[green]Hub stopped.[/green]")
    except httpx.HTTPError:
        console.print("[yellow]Hub did not answer; it may have already exited.[/yellow]")
    finally:
        control.unlink(missing_ok=True)


@hub.command("status")
def hub_status() -> None:
    """Show Hub health and scheduler status."""
    import json

    import httpx

    control = _hub_control_file()
    if not control.is_file():
        console.print("[yellow]Hub is not running.[/yellow]")
        return
    info = json.loads(control.read_text(encoding="utf-8"))
    try:
        _hub_request("GET", "/health", int(info["port"]), timeout=2.0).json()
        status_body = _hub_request("GET", "/status", int(info["port"]), timeout=2.0).json()
        console.print(f"[green]Hub healthy[/green] port={info['port']} pid={info['pid']}")
        console.print(f"scheduler_running={status_body.get('scheduler_running')} "
                      f"tasks={status_body.get('task_count')}")
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        console.print("[red]Hub control file exists but the process is not answering.[/red]")


@hub.command("tasks")
def hub_tasks() -> None:
    """List Hub scheduled tasks."""
    import json

    import httpx

    control = _hub_control_file()
    if not control.is_file():
        console.print("[yellow]Hub is not running.[/yellow]")
        return
    info = json.loads(control.read_text(encoding="utf-8"))
    try:
        body = _hub_request("GET", "/tasks", int(info["port"]), timeout=2.0).json()
        for task in body.get("tasks", []):
            console.print(f"- {task.get('id')}: {task.get('name')} "
                          f"({task.get('trigger_type')} {task.get('trigger_args')})")
        if not body.get("tasks"):
            console.print("(no hub tasks)")
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        console.print("[red]Hub is not answering.[/red]")


def cli_main() -> None:
    """Console entry point: ``main`` plus machine-readable errors on stderr.

    Argument problems (bad option values, missing commands) print one JSON
    error object to stderr and exit 2; other Click-level failures exit 1.
    """
    # stdout stays reserved for machine-readable output; the CLI's own log goes
    # to data/logs/cli.log (rotated at 32 MiB) and stderr, matching the backend.
    try:
        from atlas.logs import configure_cli_logging

        configure_cli_logging()
    except (ImportError, OSError, ValueError, TypeError, RuntimeError):
        pass
    try:
        main(standalone_mode=False, windows_expand_args=False)
    except click.exceptions.UsageError as exc:
        _error_line("arguments", exc.format_message())
        sys.exit(EXIT_USAGE)
    except click.exceptions.ClickException as exc:
        _error_line("cli", exc.format_message())
        sys.exit(EXIT_RUN_FAILED)
    except click.exceptions.Abort:
        _error_line("cli", "aborted")
        sys.exit(EXIT_RUN_FAILED)


# ---------------------------------------------------------------------------
# H9 headless CLI — `atlas run` / `atlas doctor`
#
# EXPOSE of existing capability only: the runtime is the regular Atlas app
# (`atlas.server:app`, in-process uvicorn thread, or an already-running backend
# via ``--server URL``); a turn is driven through the existing Runtime Event
# Protocol WebSocket (`/ws/chat`), so stream-json lines ARE the WebSocket
# events. No business logic lives here.
# ---------------------------------------------------------------------------

EXIT_OK = 0            # run completed (a client-side max-turns stop also counts as 0)
EXIT_RUN_FAILED = 1    # run failed / transport or startup error
EXIT_USAGE = 2         # argument error
EXIT_APPROVAL = 3      # approval (or workspace trust) was needed but nobody could approve
EXIT_CANCELLED = 130   # the user or the server cancelled the turn (SIGINT convention)

PERMISSION_MODES = ("full_access", "ask_each", "ask_writes", "auto_file", "plan", "read_only")
OUTPUT_FORMATS = ("text", "json", "stream-json")
_TERMINAL_EVENTS = {"run.completed", "run.failed", "run.cancelled"}


def _strip_json_fence(text: str) -> str:
    """Accept a final answer wrapped in a ```json fence: models often add one around the object."""
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = stripped.split("\n", 1)[1] if "\n" in stripped else ""
        if stripped.rstrip().endswith("```"):
            stripped = stripped.rstrip()[:-3]
    return stripped.strip()


def _error_line(scope: str, detail: str) -> None:
    """Emit one machine-readable JSON error object on stderr."""
    sys.stderr.write(json.dumps(
        {"type": "error", "scope": scope, "detail": detail}, ensure_ascii=False,
    ) + "\n")
    sys.stderr.flush()


def _write_line(payload: dict[str, Any], out: TextIO) -> None:
    out.write(json.dumps(payload, ensure_ascii=False) + "\n")
    out.flush()


class _StdoutGuard:
    """Reserve process stdout for CLI data; engine chatter goes to stderr.

    The headless runtime runs in-process, and the engine prints banners and
    tool traces with plain ``print``/``sys.stdout``. ``atlas run`` output
    formats promise one-parseable-object-per-line stdout, so during a run
    ``sys.stdout`` is redirected to stderr while the CLI writes its data to
    the saved real stdout.
    """

    def __init__(self) -> None:
        self.real_stdout: TextIO = sys.stdout

    def __enter__(self) -> TextIO:
        sys.stdout = sys.stderr
        return self.real_stdout

    def __exit__(self, *_exc: object) -> None:
        sys.stdout = self.real_stdout


def _ws_headers() -> dict[str, str]:
    """Headers for local HTTP/WS clients (OriginGuard: no Origin = local process)."""
    token = os.environ.get("ATLAS_API_TOKEN", "")
    return {"x-atlas-api-token": token} if token else {}


class _HeadlessServer:
    """The regular Atlas app served in-process on an ephemeral loopback port."""

    def __init__(self) -> None:
        import threading
        import time as _time

        import uvicorn

        from atlas import server as atlas_server

        config = uvicorn.Config(
            atlas_server.app, host="127.0.0.1", port=0,
            log_level="warning", lifespan="on",
        )
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(
            target=self._server.run, daemon=True, name="atlas-headless",
        )
        self._thread.start()
        deadline = _time.monotonic() + 180
        while not self._server.started:
            if not self._thread.is_alive():
                raise RuntimeError("Atlas 运行时线程在启动阶段退出")
            if _time.monotonic() > deadline:
                self.stop()
                raise RuntimeError("Atlas 运行时 180 秒内未完成启动")
            _time.sleep(0.05)
        socket_ = self._server.servers[0].sockets[0]
        host, port = socket_.getsockname()[:2]
        self.base_url = f"http://{host}:{port}"

    def stop(self) -> None:
        self._server.should_exit = True
        if self._thread.is_alive():
            self._thread.join(timeout=60)


def _normalize_server_url(url: str) -> str:
    base = url.rstrip("/")
    if base.startswith("https://"):
        return "wss://" + base[len("https://"):]
    if base.startswith("http://"):
        return "ws://" + base[len("http://"):]
    if base.startswith(("ws://", "wss://")):
        return base
    raise ValueError(f"--server 需要 http(s):// 或 ws(s):// 地址，收到：{url}")


async def _ensure_conversation(base_url: str) -> str:
    """Create the conversation through the existing REST seam (like the frontend)."""
    import httpx

    async with httpx.AsyncClient(base_url=base_url, headers=_ws_headers(), timeout=60) as client:
        response = await client.post("/api/conversations", json={"title": "Headless run"})
        if response.status_code != 200:
            raise RuntimeError(f"创建会话失败：HTTP {response.status_code} {response.text[:200]}")
        conversation_id = str(response.json().get("id", ""))
    if not conversation_id:
        raise RuntimeError("创建会话失败：响应缺少会话 id")
    return conversation_id


class _TurnRenderer:
    """Turn stream output for the three --output-format values."""

    def __init__(self, output_format: str, out: TextIO) -> None:
        from rich.console import Console

        self.format = output_format
        self.out = out
        self.console = Console(file=out)
        self._streamed = False

    def envelope(self, envelope: dict[str, Any]) -> None:
        if self.format == "stream-json":
            _write_line(envelope, self.out)
            return
        if self.format != "text":
            return
        event = envelope.get("event", "")
        data = envelope.get("data") or {}
        if event == "message.delta":
            content = data.get("content")
            if isinstance(content, str) and content:
                self.out.write(content)
                self.out.flush()
                self._streamed = True
        elif event == "message.completed":
            content = data.get("content")
            if self._streamed:
                self.out.write("\n")
            elif isinstance(content, str) and content:
                self.out.write(content + "\n")
            self.out.flush()
            self._streamed = False
        elif event == "tool.started":
            name = str(data.get("name", ""))
            if name:
                if self._streamed:
                    self.out.write("\n")
                    self.out.flush()
                    self._streamed = False
                self.console.print(f"[dim]→ tool {name}[/dim]")

    def notice(self, text: str) -> None:
        """Diagnostics that must never corrupt a parsed stdout stream."""
        if self.format == "text":
            self.console.print(f"[yellow]{text}[/yellow]")
        else:
            sys.stderr.write(text + "\n")
            sys.stderr.flush()

    def summary(self, summary: dict[str, Any]) -> None:
        if self.format == "stream-json":
            _write_line(summary, self.out)
        elif self.format == "json":
            self.out.write(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
            self.out.flush()
        else:
            changes = summary.get("changes") or {}
            usage = summary.get("usage") or {}
            by_purpose = usage.get("purpose_totals") or {}
            purpose_text = ",".join(
                f"{purpose}:{values.get('request_count')}"
                for purpose, values in by_purpose.items()
            )
            self.console.print(
                f"result={summary.get('result')} stop_reason={summary.get('stop_reason')} "
                f"conversation={summary.get('conversation_id')} "
                f"files={changes.get('files', 0)} "
                f"(+{changes.get('additions', 0)}/-{changes.get('deletions', 0)}) "
                f"elapsed={summary.get('elapsed_seconds')}s "
                f"tokens(in/out/cache)={usage.get('input_tokens')}/{usage.get('output_tokens')}"
                f"/{usage.get('cached_input_tokens')} requests={usage.get('request_count')} "
                f"purposes={purpose_text}"
            )


def _profile_config_override(name: str) -> dict[str, Any]:
    """Resolve one stored profile layer into a one-shot run config override.

    DSH's launcher flag selects the profile whose tree an app boots; Atlas keeps
    named profile layers in the plugin runtime state, so the closest honest
    mapping is to apply that layer to the one headless run instead of
    pretending the CLI can re-compose the running backend.
    """
    from atlas.project_context import validate_config_override

    normalized = str(name or "").strip()
    if not normalized:
        raise ValueError("--profile needs a name")
    try:
        layers = _plugin_runtime().config_layers(profile=normalized)
    except (OSError, ValueError) as exc:
        raise ValueError(f"cannot read the plugin profile state: {exc}") from exc
    layer = layers.get("profile") if isinstance(layers, dict) else None
    if not isinstance(layer, dict) or not layer:
        raise ValueError(f"unknown or empty profile: {normalized!r}")
    try:
        return validate_config_override(layer)
    except ValueError as exc:
        raise ValueError(f"profile {normalized!r} is not a valid config override: {exc}") from exc


async def _drive_turn(
    base_url: str,
    *,
    prompt: str,
    attachments: list[dict[str, str]] | None = None,
    workspace: str,
    model: str | None,
    permission_mode: str | None,
    conversation_id: str,
    max_turns: int | None,
    output_format: str,
    timeout: float,
    daybreak: bool,
    out: TextIO,
    config_override: dict[str, Any] | None = None,
    wait_background: bool = True,
    background_timeout: float = 30.0,
) -> tuple[int, dict[str, Any]]:
    """One headless turn over the existing /ws/chat Runtime Event Protocol."""
    import uuid

    from websockets.asyncio.client import connect

    from atlas.usage import aggregate_run_usage

    run_id = uuid.uuid4().hex
    renderer = _TurnRenderer(output_format, out)
    started = time.monotonic()
    approvals_denied = 0
    trust_denied = False
    plan_denied = False
    usage_events = 0
    usage_rows: list[dict[str, Any]] = []
    usage_request_ids: set[str] = set()
    stop_reason = ""
    result = ""
    detail = ""
    usage: dict[str, Any] = {}
    changes: dict[str, Any] = {}
    final_message = ""
    cancel_sent = False

    start_message: dict[str, Any] = {
        "type": "run.start", "run_id": run_id, "content": prompt,
        "conversation_id": conversation_id, "workspace": workspace,
    }
    if daybreak:
        start_message["daybreak"] = True
    if attachments:
        start_message["files"] = attachments
    if model:
        start_message["model"] = model
    if permission_mode:
        start_message["permission_mode"] = permission_mode
    if config_override:
        start_message["config_override"] = config_override

    async with connect(
        base_url.replace("http", "ws", 1) + "/ws/chat",
        additional_headers=_ws_headers(), max_size=8_000_000,
    ) as ws:
        await ws.send(json.dumps(start_message, ensure_ascii=False))
        deadline = time.monotonic() + timeout

        async def _send(payload: dict[str, Any]) -> None:
            await ws.send(json.dumps(payload, ensure_ascii=False))

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                result, detail, stop_reason = "timeout", "整体超时", "timeout"
                break
            try:
                raw = json.loads(await asyncio.wait_for(ws.recv(), timeout=remaining))
            except TimeoutError:
                result, detail, stop_reason = "timeout", "整体超时", "timeout"
                break
            if not isinstance(raw, dict):
                continue
            msg_type = raw.get("type", "")
            if msg_type == "error":
                result = "failed"
                detail = str(raw.get("detail", "未知错误"))
                break
            if msg_type != "agent_event":
                continue
            event = str(raw.get("event", ""))
            data = raw.get("data") or {}
            renderer.envelope(raw)

            if event == "approval.required":
                # Non-interactive: nobody can approve, so per the taskbook the
                # request is treated as rejected and the run keeps going.
                approvals_denied += 1
                renderer.notice(
                    f"approval: {data.get('tool', '')} 需要审批；非交互模式已自动拒绝"
                    f"（退出码将取 {EXIT_APPROVAL}）"
                )
                await _send({"type": "approval.response",
                             "event_id": data.get("approval_id", ""), "choice": "deny"})
            elif event == "rules.trust_required":
                trust_denied = True
                renderer.notice(
                    "trust: 工作区规则目录未被信任；非交互模式拒绝信任"
                    f"（退出码将取 {EXIT_APPROVAL}）"
                )
                await _send({"type": "rules.trust", "run_id": run_id, "trust": False})
            elif event == "run.plan.proposed":
                # Non-interactive: nobody can approve the proposed plan, so per
                # the taskbook the proposal is treated as rejected. The run is
                # parked server-side (run_drive waits on plan_future, polling
                # cancel_event), so `run.cancel` is the sanctioned way to end it:
                # the backend emits a clean run.cancelled instead of this CLI
                # sitting silent until --timeout (the scenario-08 live hang).
                plan_denied = True
                stop_reason = "plan_needs_approval"
                renderer.notice(
                    "plan: 已收到计划（run.plan.proposed）；非交互模式无人审批，"
                    f"按拒绝处理并结束本轮（退出码将取 {EXIT_APPROVAL}）"
                )
                await _send({"type": "run.cancel", "run_id": run_id})
            elif event == "run.usage":
                if isinstance(data, dict):
                    row = dict(data)
                    usage_rows.append(row)
                    request_id = str(row.get("request_id") or "")
                    if not request_id or request_id not in usage_request_ids:
                        usage_events += 1
                        if request_id:
                            usage_request_ids.add(request_id)
                    usage = aggregate_run_usage(usage_rows)
                if max_turns is not None and usage_events >= max_turns and not cancel_sent:
                    cancel_sent = True
                    stop_reason = "max_turns"
                    renderer.notice(f"limit: 已到 --max-turns {max_turns}，请求取消本轮")
                    await _send({"type": "run.cancel", "run_id": run_id})
            elif event == "message.completed":
                content = data.get("content")
                if isinstance(content, str):
                    final_message = content
            elif event == "run.completed":
                result = "completed"
                if usage_rows:
                    usage = aggregate_run_usage(usage_rows)
                elif isinstance(data.get("usage"), dict):
                    usage = data["usage"]
                if isinstance(data.get("changes"), dict):
                    changes = data["changes"]
                break
            elif event == "run.failed":
                result = "failed"
                detail = str(data.get("detail", ""))
                if usage_rows:
                    usage = aggregate_run_usage(usage_rows)
                elif isinstance(data.get("usage"), dict):
                    usage = data["usage"]
                break
            elif event in ("run.cancelled",):
                result = "cancelled"
                break
            elif event in _TERMINAL_EVENTS:  # pragma: no cover — covered above
                result = "failed"
                break

    elapsed = round(time.monotonic() - started, 3)
    if not result:
        result, detail = "failed", "事件流在结束前关闭"
    background_wait: dict[str, Any] = {"enabled": wait_background, "count": 0, "timed_out": False}
    if wait_background and result == "completed":
        background_wait = await _wait_for_background_subtasks(
            base_url, run_id, timeout=background_timeout,
        )
        if background_wait.get("timed_out"):
            renderer.notice(
                f"background: 等待 {background_timeout:g}s 后仍有 "
                f"{background_wait.get('count', 0)} 个后台子任务运行；本轮将按时退出"
            )
    summary = {
        "type": "summary",
        "result": result,
        "run_id": run_id,
        "conversation_id": conversation_id,
        "stop_reason": stop_reason or result,
        "elapsed_seconds": elapsed,
        "usage": usage,
        "changes": changes,
        "approvals_denied": approvals_denied,
        "trust_denied": trust_denied,
        "plan_denied": plan_denied,
        "message": final_message,
        "background_wait": background_wait,
    }
    if detail:
        summary["detail"] = detail
    renderer.summary(summary)
    if daybreak:
        _daybreak_terminal_notice("已完成" if result == "completed" else "遇到错误" if result == "failed" else "已停止")
    if result == "failed":
        _error_line("run", detail or "run failed")
    elif result == "timeout":
        _error_line("run", f"turn exceeded --timeout {timeout}s")
    elif result == "cancelled" and stop_reason not in ("max_turns", "plan_needs_approval"):
        _error_line("run", "run was cancelled")

    if approvals_denied or trust_denied or (plan_denied and result == "cancelled"):
        return EXIT_APPROVAL, summary
    if result == "completed" or (result == "cancelled" and stop_reason == "max_turns"):
        return EXIT_OK, summary
    if result == "cancelled":
        # A cancellation nobody approved is not a runtime failure: scripts need
        # to tell "the turn broke" (1) from "the turn was cancelled" (130).
        return EXIT_CANCELLED, summary
    return EXIT_RUN_FAILED, summary


async def _wait_for_background_subtasks(
    base_url: str, run_id: str, *, timeout: float,
) -> dict[str, Any]:
    """Let detached child agents spawned by this one-shot run settle before exit."""
    import httpx
    from urllib.parse import quote

    deadline = time.monotonic() + max(0.0, timeout)
    path = f"/api/runs/{quote(run_id, safe='')}/subtasks"
    last_count = 0
    async with httpx.AsyncClient(base_url=base_url, headers=_ws_headers(), timeout=5) as client:
        while True:
            try:
                response = await client.get(path)
                response.raise_for_status()
                items = response.json().get("items", [])
            except (httpx.HTTPError, ValueError, TypeError, AttributeError):
                # Older or externally managed servers may not expose this
                # endpoint; the completed turn remains successful.
                return {"enabled": True, "count": last_count, "timed_out": False, "available": False}
            running = [
                item for item in items if isinstance(item, dict)
                and str(item.get("status", "")).lower() in {"running", "closing", "waiting"}
            ]
            last_count = len(running)
            if not running:
                return {"enabled": True, "count": 0, "timed_out": False, "available": True}
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {"enabled": True, "count": last_count, "timed_out": True, "available": True}
            await asyncio.sleep(min(0.25, remaining))


async def _run_headless(
    *,
    prompt: str,
    attachments: list[dict[str, str]],
    workspace: str,
    model: str | None,
    permission_mode: str | None,
    conversation_id: str | None,
    output_format: str,
    max_turns: int | None,
    server_url: str | None,
    timeout: float,
    daybreak: bool,
    out: TextIO,
    config_override: dict[str, Any] | None = None,
    wait_background: bool = True,
    background_timeout: float = 30.0,
) -> int:
    import httpx
    from websockets import exceptions as websockets_exceptions

    headless: _HeadlessServer | None = None
    try:
        if server_url:
            try:
                base_url = _normalize_server_url(server_url).replace("ws", "http", 1)
            except ValueError as exc:
                _error_line("arguments", str(exc))
                return EXIT_USAGE
        else:
            try:
                headless = _HeadlessServer()
            except (ImportError, OSError, RuntimeError) as exc:
                _error_line("server", f"内置运行时启动失败：{exc}")
                return EXIT_RUN_FAILED
            base_url = headless.base_url
        try:
            conv_id = conversation_id or await _ensure_conversation(base_url)
        except (httpx.HTTPError, RuntimeError, ValueError) as exc:
            _error_line("server", str(exc))
            return EXIT_RUN_FAILED
        try:
            exit_code, _summary = await _drive_turn(
                base_url,
                prompt=prompt, workspace=workspace, model=model,
                attachments=attachments,
                permission_mode=permission_mode, conversation_id=conv_id,
                max_turns=max_turns, output_format=output_format, timeout=timeout,
                daybreak=daybreak,
                out=out,
                config_override=config_override,
                wait_background=wait_background,
                background_timeout=background_timeout,
            )
        except (OSError, ValueError, websockets_exceptions.WebSocketException) as exc:
            _error_line("server", f"运行时通信失败 {base_url}：{exc}")
            return EXIT_RUN_FAILED
        return exit_code
    finally:
        if headless is not None:
            headless.stop()


def _validate_run_arguments(workspace: Path, max_turns: int | None, timeout: float) -> str | None:
    if not workspace.is_absolute():
        return f"工作区必须是绝对路径：{workspace}"
    if not workspace.is_dir():
        return f"工作区目录不存在：{workspace}"
    if max_turns is not None and max_turns < 1:
        return f"--max-turns 必须 >= 1，收到：{max_turns}"
    if timeout <= 0:
        return f"--timeout 必须 > 0，收到：{timeout}"
    return None


@main.command()
@click.option("--print", "-p", "prompt_text", default=None,
              help="本轮任务描述；缺省时从 stdin 读取；传 `-` 显式读取 stdin")
@click.option("--attach", "attachments", multiple=True, type=click.Path(path_type=Path, exists=True, dir_okay=False),
              help="附加文件到首条消息（可重复指定；总大小最多 5 MiB）")
@click.option("--workspace", default=None, help="工作目录（默认当前目录，须为绝对路径）")
@click.option("--model", "-m", default=None, help="模型 ID（默认用配置的默认模型）")
@click.option("--permission-mode", "permission_mode", default=None,
              type=click.Choice(PERMISSION_MODES), help="本轮权限模式（默认 full_access）")
@click.option("--output-format", "output_format", default="text",
              type=click.Choice(OUTPUT_FORMATS), help="输出格式（默认 text）")
@click.option("--max-turns", "max_turns", default=None, type=int,
              help="最多模型请求轮数，达到即取消（不填为不限）")
@click.option("--resume", "resume_id", default=None, help="继续既有会话的 conversation id")
@click.option("--server", "server_url", default=None,
              help="连接已运行的后端 URL（默认进程内直接启动运行时）")
@click.option("--profile", "profile_name", default=None, metavar="NAME",
              help="应用一个命名配置 profile 层到本轮（同 `dsh --profile` 的无头用法）")
@click.option("--timeout", default=1800.0, show_default=True, help="单轮整体超时秒数")
@click.option("--background-timeout", default=30.0, show_default=True,
              help="单轮完成后等待后台子任务收尾的秒数")
@click.option("--no-wait-background", is_flag=True,
              help="单轮完成后不等待后台子任务")
@click.pass_context
def run(ctx: click.Context, prompt_text: str | None, attachments: tuple[Path, ...], workspace: str | None,
        model: str | None, permission_mode: str | None, output_format: str, max_turns: int | None,
        resume_id: str | None, server_url: str | None, profile_name: str | None,
        timeout: float, background_timeout: float, no_wait_background: bool) -> None:
    """Headless one-shot run: start the Atlas runtime and serve one task.

    Exit codes: 0 成功；1 运行失败；2 参数错误；3 非交互模式下需要审批（按拒绝处理）；
    130 本轮被取消（非 max-turns 的客户端/服务端取消）。
    """
    if prompt_text == "-":
        prompt = sys.stdin.read()
    else:
        prompt = prompt_text
        if prompt is None and not sys.stdin.isatty():
            prompt = sys.stdin.read()
    if not prompt or not prompt.strip():
        _error_line("arguments", "缺少任务：用 -p \"<任务>\" 或通过 stdin 传入")
        sys.exit(EXIT_USAGE)

    if resume_id is not None and not resume_id.strip():
        _error_line("arguments", "--resume requires a non-empty conversation id")
        sys.exit(EXIT_USAGE)

    selected_profile = (
        profile_name if profile_name is not None else (ctx.obj or {}).get("profile")
    )
    try:
        config_override = (
            _profile_config_override(selected_profile) if selected_profile is not None else None
        )
    except ValueError as exc:
        _error_line("arguments", str(exc))
        sys.exit(EXIT_USAGE)

    workspace_path = Path(workspace or os.getcwd()).expanduser().resolve()
    problem = _validate_run_arguments(workspace_path, max_turns, timeout)
    if not problem and background_timeout <= 0 and not no_wait_background:
        problem = f"--background-timeout 必须 > 0，收到：{background_timeout}"
    if problem:
        _error_line("arguments", problem)
        sys.exit(EXIT_USAGE)

    attached_files: list[dict[str, str]] = []
    attached_bytes = 0
    try:
        for path in attachments:
            resolved = path.expanduser().resolve(strict=True)
            raw = resolved.read_bytes()
            attached_bytes += len(raw)
            if attached_bytes > _CLI_ATTACH_MAX_BYTES:
                raise ValueError("附件合计超过 5 MiB（Base64 后需要通过运行协议传输）")
            attached_files.append({
                "name": resolved.name,
                "mime": mimetypes.guess_type(resolved.name)[0] or "application/octet-stream",
                "data_base64": base64.b64encode(raw).decode("ascii"),
            })
    except (OSError, ValueError) as exc:
        _error_line("arguments", f"无法读取 --attach 文件：{exc}")
        sys.exit(EXIT_USAGE)

    # In-process mode: the engine prints via sys.stdout, so reserve the real
    # stdout for CLI data (--server mode has no engine in this process).
    if server_url:
        out: TextIO = sys.stdout
    else:
        guard = _StdoutGuard()
        out = guard.__enter__()
    try:
        exit_code = asyncio.run(_run_headless(
            prompt=prompt,
            attachments=attached_files,
            workspace=str(workspace_path),
            model=model,
            permission_mode=permission_mode,
            conversation_id=resume_id,
            output_format=output_format,
            max_turns=max_turns,
            server_url=server_url,
            timeout=timeout,
            daybreak=_daybreak_enabled(),
            out=out,
            config_override=config_override,
            wait_background=not no_wait_background,
            background_timeout=background_timeout,
        ))
    finally:
        if not server_url:
            guard.__exit__()
    sys.exit(exit_code)


# ---------------------------------------------------------------------------
# `atlas doctor` — config / sessions / model connectivity / MCP status
# ---------------------------------------------------------------------------

def _check_config() -> dict[str, Any]:
    from atlas.config import DATA_ROOT, load_config

    cfg = load_config()
    db_path = cfg.db_path
    db_ok = True
    db_detail = ""
    db_exists = db_path.exists()
    if db_exists:
        try:
            import sqlite3

            # Read-only probe: a diagnostics command must not create the DB.
            with sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True) as conn:
                conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
        except (OSError, sqlite3.Error) as exc:
            db_ok = False
            db_detail = str(exc)
    return {
        "ok": db_ok,
        "config_path": str(DATA_ROOT / "config" / "atlas.toml"),
        "data_root": str(DATA_ROOT),
        "db_path": str(db_path),
        "db_exists": db_exists,
        "db_error": db_detail,
        "scheduler_enabled": cfg.scheduler_enabled,
        "default_model": cfg.default_model,
    }


def _check_sessions() -> dict[str, Any]:
    """Read-only audit of transcript ownership, counts and tool-call pairing."""
    import sqlite3
    from contextlib import closing

    from atlas.config import DATA_ROOT, get_config

    atlas_db = get_config().db_path
    # The engine home is always <data>/engine (AtlasRuntime pins it); a user-level
    # HERMES_HOME belongs to a standalone Hermes install and must not be audited here.
    atlas_home = DATA_ROOT / "engine"
    state_db = atlas_home / "state.db"
    metadata_ids: set[str] = set()
    atlas_ids: set[str] = set()
    conversations_total = 0
    atlas_message_count = 0
    db_error = ""
    if atlas_db.exists():
        try:
            with closing(sqlite3.connect(f"file:{atlas_db.as_posix()}?mode=ro", uri=True)) as conn:
                # A fresh store may not have its tables yet: that counts as empty.
                tables = {
                    str(row[0]) for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'")
                }
                if "conversations" in tables:
                    conversations_total = conn.execute(
                        "SELECT count(*) FROM conversations").fetchone()[0]
                    metadata_ids = {
                        str(row[0]) for row in conn.execute("SELECT id FROM conversations")
                    }
                if "messages" in tables:
                    atlas_message_count = int(conn.execute("SELECT count(*) FROM messages").fetchone()[0])
                    atlas_ids = {
                        str(row[0]) for row in conn.execute(
                            "SELECT DISTINCT conversation_id FROM messages")
                    }
        except sqlite3.Error as exc:
            db_error = str(exc)
    legacy_ids: set[str] = set()
    atlas_session_ids: set[str] = set()
    legacy_message_count = 0
    count_mismatches: list[str] = []
    orphan_tool_results = 0
    state_error = ""
    if state_db.exists():
        try:
            with closing(sqlite3.connect(f"file:{state_db.as_posix()}?mode=ro", uri=True)) as conn:
                tables = {
                    str(row[0]) for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'")
                }
                if "sessions" in tables:
                    session_rows = conn.execute("SELECT id, source, message_count FROM sessions").fetchall()
                    legacy_ids = {str(row[0]) for row in session_rows}
                    atlas_sources = {"api_server", "cli", "channel", "telegram", "atlas_import", "atlas", "hub"}
                    atlas_session_ids = {
                        str(row[0]) for row in session_rows if str(row[1] or "") in atlas_sources
                    }
                    active_counts = {
                        str(row[0]): int(row[1]) for row in conn.execute(
                            "SELECT session_id, count(*) FROM messages WHERE active=1 GROUP BY session_id"
                        )
                    } if "messages" in tables else {}
                    if "messages" in tables:
                        messages = conn.execute(
                            "SELECT session_id, role, tool_calls, tool_call_id FROM messages WHERE active=1"
                        ).fetchall()
                        legacy_message_count = len(messages)
                        calls_by_session: dict[str, set[str]] = {}
                        for row in messages:
                            if row[1] != "assistant" or not row[2]:
                                continue
                            try:
                                calls = json.loads(row[2]) if isinstance(row[2], str) else row[2]
                            except (TypeError, ValueError):
                                calls = []
                            for call in calls if isinstance(calls, list) else []:
                                call_id = call.get("id") if isinstance(call, dict) else None
                                if call_id:
                                    calls_by_session.setdefault(str(row[0]), set()).add(str(call_id))
                        orphan_tool_results = sum(
                            1 for row in messages if row[1] == "tool" and row[3]
                            and str(row[3]) not in calls_by_session.get(str(row[0]), set())
                        )
                    count_mismatches = sorted(
                        str(row[0]) for row in session_rows
                        if int(row[2] or 0) != active_counts.get(str(row[0]), 0)
                    )
                else:
                    atlas_session_ids = set()
        except sqlite3.Error as exc:
            state_error = str(exc)
    # A metadata-only conversation with no transcript is valid. Require SessionDB only
    # for Atlas conversations whose legacy message rows prove that history exists.
    # Legacy rows remain read-only for one release, including rows whose metadata
    # was intentionally deleted. Only live metadata conversations require a session.
    missing = sorted((atlas_ids & metadata_ids) - legacy_ids)
    orphans = sorted((legacy_ids - metadata_ids) & atlas_session_ids)
    ok = not missing and not orphans and not count_mismatches and not orphan_tool_results and not db_error and not state_error
    return {
        "ok": ok,
        "atlas_db": str(atlas_db),
        "conversations_total": conversations_total,
        "conversations_with_messages": len(atlas_ids),
        "atlas_legacy_messages": atlas_message_count,
        "atlas_home": str(atlas_home),
        "legacy_sessions": len(legacy_ids),
        "legacy_messages": legacy_message_count,
        # Deprecated output aliases retained for one compatibility cycle.
        "hermes_sessions": len(legacy_ids),
        "hermes_messages": legacy_message_count,
        "session_message_count_mismatches": count_mismatches,
        "unpaired_tool_results": orphan_tool_results,
        "missing_in_engine": missing,
        "orphans_in_engine": orphans,
        "transcript_owner": "SessionDB",
        "legacy_rows_policy": "保留旧 Atlas 消息行只读；同 ID 的现存 SessionDB 历史具有权威性。",
        "atlas_db_error": db_error,
        "state_db_error": state_error,
    }


def _check_models() -> dict[str, Any]:
    """Probe the configured gateway with a models listing (key never printed)."""
    import httpx

    from atlas.config import get_config

    cfg = get_config()
    base_url = cfg.gateway_base_url.rstrip("/")
    api_key = cfg.gateway_api_key
    detail: dict[str, Any] = {
        "gateway_base_url": base_url,
        "default_model": cfg.default_model,
        "api_key_configured": bool(api_key),
    }
    try:
        response = httpx.get(
            base_url + "/models",
            headers={"Authorization": f"Bearer {api_key}"} if api_key else {},
            timeout=8.0,
        )
        detail["http_status"] = response.status_code
        detail["ok"] = response.status_code == 200
        if response.status_code != 200:
            detail["error"] = f"网关返回 HTTP {response.status_code}"
    except httpx.HTTPError as exc:
        detail["ok"] = False
        detail["error"] = f"网关不可达：{exc}"
    return detail


def _check_mcp() -> dict[str, Any]:
    """Configured MCP servers and node runtime state (no server is started)."""
    try:
        from atlas.mcp.legacy_client import MCPClient

        status = MCPClient().get_runtime_status()
    except (ImportError, OSError, RuntimeError, ValueError) as exc:
        return {"ok": False, "error": f"MCP 状态查询失败：{exc}", "servers": []}
    return {
        "ok": bool(status.get("available")),
        "node_required": status.get("node_required"),
        "blocking_reason": status.get("blocking_reason"),
        "servers": status.get("servers", []),
    }


#: CLI runtime distributions whose absence would make `atlas` a broken install.
#: Version floors mirror the ones declared in core/pyproject.toml.
_CLI_DISTRIBUTIONS: tuple[tuple[str, str], ...] = (
    ("click", "8.1"),
    ("httpx", "0.27"),
    ("websockets", "13.0"),
    ("structlog", "24.4"),
    ("rich", "13.9"),
    ("pydantic", "2.9"),
    ("jsonschema", "4.0"),
    ("uvicorn", "0.30"),
    ("fastapi", "0.115"),
    ("psutil", "6.0"),
)


def _distribution_version(name: str) -> str | None:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


def _version_at_least(installed: str, minimum: str) -> bool:
    """Compare packaging versions without making `packaging` a doctor hard dependency."""
    try:
        from packaging.version import Version

        return Version(installed) >= Version(minimum)
    except (ImportError, ValueError):
        def parts(value: str) -> tuple[int, ...]:
            numeric = []
            for piece in value.split("."):
                digits = "".join(ch for ch in piece if ch.isdigit())
                if not digits:
                    break
                numeric.append(int(digits))
            return tuple(numeric)

        return parts(installed) >= parts(minimum)


def _check_environment() -> dict[str, Any]:
    """Report the live interpreter, platform and desktop prerequisites."""
    from atlas.config import DATA_ROOT, PROJECT_ROOT

    supported = sys.version_info[:2] >= (3, 11)
    node_path = shutil.which("node")
    node_version = ""
    if node_path:
        try:
            completed = subprocess.run(
                [node_path, "--version"], capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=3,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            node_version = (completed.stdout or "").strip()
        except (OSError, subprocess.SubprocessError):
            node_version = ""
    return {
        "ok": supported,
        "python_version": platform.python_version(),
        "python_executable": sys.executable,
        "python_supported": supported,
        "requires_python": ">=3.11",
        "platform": platform.platform(),
        "machine": platform.machine(),
        "os_name": os.name,
        "cwd": str(Path.cwd()),
        "project_root": str(PROJECT_ROOT),
        "data_root": str(DATA_ROOT),
        "safe_mode": os.environ.get("ATLAS_SAFE_MODE") == "1",
        "node_executable": node_path or "",
        "node_version": node_version,
        "node_available": bool(node_path),
    }


def _check_ports() -> dict[str, Any]:
    """Probe the configured API port on loopback; never binds it for the app."""
    from atlas.config import get_config
    from atlas.port_guard import describe, probe

    cfg = get_config()
    host = cfg.server_host
    raw_port = os.environ.get("ATLAS_PORT", "").strip()
    port = int(raw_port) if raw_port.isdigit() and 0 < int(raw_port) < 65536 else cfg.server_port
    result = probe(host, port)
    atlas_pids = list(result.get("atlas_pids") or [])
    pids = list(result.get("pids") or [])
    foreign_pids = [pid for pid in pids if pid not in atlas_pids]
    # An Atlas backend holding its own port is healthy; a foreign process on it
    # is the condition that makes the next `atlas serve` fail late and opaquely.
    ok = not foreign_pids
    return {
        "ok": ok,
        "host": result.get("host", host),
        "port": result.get("port", port),
        "listening": bool(result.get("listening")),
        "bindable": bool(result.get("bindable")),
        "pids": pids,
        "atlas_pids": atlas_pids,
        "foreign_pids": foreign_pids,
        "bind_error": str(result.get("bind_error") or ""),
        "detail": describe(result),
    }


def _check_dependencies() -> dict[str, Any]:
    """Verify the CLI's real installed runtime versions against declared floors."""
    packages: dict[str, str] = {}
    missing: list[dict[str, str]] = []
    outdated: list[dict[str, str]] = []
    for name, minimum in _CLI_DISTRIBUTIONS:
        installed = _distribution_version(name)
        if installed is None:
            missing.append({"module": name, "required": minimum})
            continue
        packages[name] = installed
        if not _version_at_least(installed, minimum):
            outdated.append({"module": name, "installed": installed, "required": minimum})
    return {
        "ok": not missing and not outdated,
        "checked": [name for name, _ in _CLI_DISTRIBUTIONS],
        "packages": packages,
        "missing": missing,
        "outdated": outdated,
        "node_required_for_desktop": True,
    }


def _check_sandbox() -> dict[str, Any]:
    """Report which real execution boundary this host can enforce (PACK-27)."""
    try:
        from atlas.windows_job_sandbox import sandbox_capabilities

        capabilities = sandbox_capabilities()
    except Exception as exc:  # noqa: BLE001 - diagnostics must report, not crash
        return {"ok": False, "error": f"无法查询沙箱能力：{type(exc).__name__}: {exc}"}
    docker_path = shutil.which("docker")
    acl_module = importlib.util.find_spec("atlas.safety.windows_acl_sandbox") is not None
    acl_available = bool(acl_module and os.name == "nt")
    job_available = bool(capabilities.get("available"))
    # A Windows host with neither a Job Object backend nor Docker cannot enforce
    # any tool boundary: that is a real degraded state, not a style preference.
    # Non-Windows hosts are expected to have no Job Object and stay informational.
    ok = job_available or bool(docker_path) or os.name != "nt"
    return {
        "ok": ok,
        "job_object": capabilities,
        "docker_executable": docker_path or "",
        "docker_available": bool(docker_path),
        "acl_module_importable": acl_module,
        "acl_available": acl_available,
    }


_DOCTOR_CHECKS = {
    "config": _check_config,
    "environment": _check_environment,
    "ports": _check_ports,
    "dependencies": _check_dependencies,
    "sandbox": _check_sandbox,
    "sessions": _check_sessions,
    "models": _check_models,
    "mcp": _check_mcp,
}


@main.command()
@click.argument("check", required=False, type=click.Choice(tuple(_DOCTOR_CHECKS)))
@click.option("--json", "as_json", is_flag=True, help="输出机器可读 JSON")
def doctor(as_json: bool, check: str | None) -> None:
    """Diagnose environment, ports, dependencies, sandbox and runtime state.

    Exit codes: 0 全部检查通过；1 存在未通过的检查。
    """
    names = [check] if check else list(_DOCTOR_CHECKS)
    checks = {name: _DOCTOR_CHECKS[name]() for name in names}
    all_ok = all(item.get("ok") is True for item in checks.values())
    if as_json:
        _write_line({
            "schema_version": 1, "type": "doctor", "ok": all_ok, "checks": checks,
        }, sys.stdout)
    else:
        for name, detail in checks.items():
            mark = "[green]ok[/green]" if detail.get("ok") else "[red]fail[/red]"
            console.print(f"{mark} {name}")
            for key, value in detail.items():
                if key == "ok":
                    continue
                console.print(f"  {key}: {value}")
    sys.exit(EXIT_OK if all_ok else EXIT_RUN_FAILED)



@main.group("remote")
def remote_group() -> None:
    """Open or close a short-lived mobile session to this Atlas machine."""


@remote_group.command("start")
@click.option("--host", default=None, help="Address phones use to reach this machine (default: detected LAN address)")
@click.option("--ttl-hours", type=click.IntRange(1, 24), default=8, show_default=True)
@click.option("--port", type=click.IntRange(1, 65535), default=None, help="Atlas API port")
def remote_start(host: str | None, ttl_hours: int, port: int | None) -> None:
    """Start the local API if needed and print a temporary mobile URL."""
    import httpx
    import subprocess
    import time
    from atlas.config import get_config
    from atlas.remote_access import local_network_address

    selected_port = port or get_config().server_port
    base = f"http://127.0.0.1:{selected_port}"
    try:
        response = httpx.get(f"{base}/api/health", timeout=1.0)
        response.raise_for_status()
    except httpx.HTTPError:
        flags = 0x00000008 | 0x00000200 if os.name == "nt" else 0
        # The child holds its own duplicated handle; the parent must not leak
        # one per `atlas remote start` invocation.
        with open(os.devnull, "ab") as out:
            subprocess.Popen([sys.executable, "-m", "atlas.cli", "serve", "--port", str(selected_port)],
                             stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                             creationflags=flags, start_new_session=os.name != "nt")
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            try:
                if httpx.get(f"{base}/api/health", timeout=1.0).is_success:
                    break
            except httpx.HTTPError:
                time.sleep(0.4)
        else:
            raise click.ClickException("Atlas 服务启动失败；运行 atlas serve 查看详细错误。")
    try:
        grant = httpx.post(f"{base}/api/remote/access", json={
            "host": host or local_network_address(), "ttl_seconds": ttl_hours * 3600,
        }, timeout=5.0).json()
    except (httpx.HTTPError, ValueError) as exc:
        raise click.ClickException(f"远程入口启动失败：{exc}") from exc
    if not grant.get("url"):
        raise click.ClickException("Atlas 未能创建远程访问链接。")
    console.print(f"Remote URL (valid {ttl_hours}h): {grant['url']}")
    console.print("在同一网络的手机浏览器打开链接；运行 atlas remote stop 可立即撤销。")


@remote_group.command("status")
@click.option("--port", type=click.IntRange(1, 65535), default=None, help="Atlas API port")
def remote_status(port: int | None) -> None:
    """Show remote access state or the last connection error."""
    import httpx
    from atlas.config import get_config

    selected_port = port or get_config().server_port
    try:
        response = httpx.get(f"http://127.0.0.1:{selected_port}/api/remote/status", timeout=3.0)
        response.raise_for_status()
        state = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        console.print(f"Remote access unavailable: {exc}; retry after checking Atlas service.")
        raise click.ClickException("无法连接 Atlas 远程入口") from exc
    console.print(f"Remote access: {state['active_sessions']} active session(s); LAN address {state['host']}; "
                  f"latest expiry {state['latest_expiry'] or 'none'}.")


@remote_group.command("stop")
@click.option("--port", type=click.IntRange(1, 65535), default=None, help="Atlas API port")
def remote_stop(port: int | None) -> None:
    """Revoke every outstanding temporary mobile session."""
    import httpx
    from atlas.config import get_config

    selected_port = port or get_config().server_port
    try:
        response = httpx.post(f"http://127.0.0.1:{selected_port}/api/remote/stop", json={}, timeout=3.0)
        response.raise_for_status()
    except httpx.HTTPError as exc:
        console.print(f"Remote access stop failed: {exc}; retry after checking Atlas service.")
        raise click.ClickException("无法连接 Atlas 远程入口") from exc
    console.print(f"Remote access stopped; revoked {response.json().get('revoked', 0)} session(s).")


@main.group("github")
def github_group() -> None:
    """Preview and install GitHub repository integrations."""


@github_group.command("install-workflow")
@click.option("--workspace", type=click.Path(exists=True, file_okay=False, path_type=Path), default=Path.cwd())
# Choices come from the template registry itself. A hardcoded list here would be a
# second source of truth, and it already drifted: adding a template to
# atlas.github_workflows.WORKFLOW_TEMPLATES would leave it unreachable from the CLI.
@click.option(
    "--template",
    "template_name",
    type=click.Choice(sorted(WORKFLOW_TEMPLATES)),
    required=True,
)
@click.option("--overwrite", is_flag=True, help="确认后替换已有目标文件")
@click.option("--yes", is_flag=True, help="非交互安装；仍会打印完整预览")
def github_install_workflow(workspace: Path, template_name: str, overwrite: bool, yes: bool) -> None:
    """Show the selected workflow and required GitHub permissions before installation."""
    from atlas.github_workflows import install_workflow, workflow_preview
    try:
        preview = workflow_preview(workspace, template_name)
    except (OSError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"模板：{preview['label']}\n目标：{preview['destination']}\n所需 GitHub Actions 权限：{preview['permissions']}\n所需 Secrets：{preview['secret']}")
    if preview["exists"]:
        click.echo("目标文件已存在，安装会替换整个文件。当前文件预览：\n" + str(preview["existing_content"]))
        if not overwrite:
            raise click.ClickException("目标文件已存在；检查现有内容后显式使用 --overwrite。")
    click.echo("\n即将写入的 workflow：\n" + str(preview["content"]))
    if not yes and not click.confirm("确认安装这个 workflow？", default=False):
        click.echo("已取消，未写入文件。")
        return
    try:
        path = install_workflow(workspace, template_name, overwrite=overwrite)
    except (OSError, ValueError, FileExistsError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"已安装：{path}\nGitHub 端还需在仓库 Settings → Secrets and variables → Actions 配置上方列出的 secret（如有）。")


@main.group("logs")
def logs_group() -> None:
    """压缩轮转数据目录下的日志，并按保留策略清理归档。"""


@logs_group.command("maintain")
@click.option("--directory", type=click.Path(file_okay=False, path_type=Path), default=None)
@click.option("--max-mb", type=int, default=32, help="单个日志文件超过多少 MB 就轮转")
@click.option("--keep-days", type=int, default=14, help="归档保留天数")
@click.option("--keep-total-mb", type=int, default=512, help="归档总量上限（MB）")
@click.option("--dry-run", is_flag=True, help="只报告会做什么")
@click.option("--older-than-hours", type=int, default=48,
              help="会话日志超过这个小时数才压缩（正在跑的那一轮不能动）")
def logs_maintain(directory: Path | None, max_mb: int, keep_days: int, keep_total_mb: int,
                  dry_run: bool, older_than_hours: int) -> None:
    """把超限日志压成 zstd 归档，再按天数和总量清理旧归档。"""
    from atlas.config import PROJECT_ROOT
    from atlas.log_rotation import maintain_logs

    # Both branches must resolve the same default, otherwise ``--dry-run`` reports
    # on one directory and the real run rotates another. That is exactly how this
    # command first reported "0 oversized" while data/logs held a 23 MB file: the
    # dry run used ``Path.cwd()`` (core/) and the real run used config's root.
    default_dir = PROJECT_ROOT / "data" / "logs"

    if dry_run:
        target = directory or default_dir
        oversized = [
            f"  {item.name}  {item.stat().st_size / 1024 / 1024:.1f} MB"
            for item in sorted(target.glob("*.log"))
            if item.is_file() and item.stat().st_size > max_mb * 1024 * 1024
        ] if target.is_dir() else []
        click.echo(f"目录：{target}\n超过 {max_mb} MB 的日志：{len(oversized)} 个")
        for line in oversized:
            click.echo(line)

        # The real run also compresses finished session logs; the dry run used
        # to ignore them entirely (and `--older-than-hours` with them), so it
        # reported "nothing to do" while the actual run archived files.
        runs = target / "runs"
        cutoff = time.time() - max(0, older_than_hours) * 3600
        scanned = 0
        archivable: list[tuple[Path, int]] = []
        if runs.is_dir():
            for item in sorted(runs.glob("*/*.jsonl")):
                scanned += 1
                try:
                    stat = item.stat()
                except OSError:
                    continue
                if stat.st_mtime < cutoff:
                    archivable.append((item, stat.st_size))
        total_mb = sum(size for _, size in archivable) / 1024 / 1024
        click.echo(
            f"会话日志：扫描 {scanned} 个，超过 {older_than_hours} 小时可压缩 "
            f"{len(archivable)} 个（{total_mb:.1f} MB）"
        )
        for item, size in archivable:
            try:
                shown = item.relative_to(target)
            except ValueError:
                shown = item
            click.echo(f"  {shown}  {size / 1024 / 1024:.1f} MB")
        click.echo("（dry-run：没有压缩或删除任何文件）")
        return

    report = maintain_logs(
        directory,
        max_bytes=max_mb * 1024 * 1024,
        keep_days=keep_days,
        keep_total_bytes=keep_total_mb * 1024 * 1024,
    )
    click.echo(f"目录：{report['directory']}\n扫描：{report['scanned']} 个日志文件")
    for item in report["rotated"]:
        click.echo(f"  轮转 {Path(item['path']).name} → {Path(item['archive']).name}"
                   f"  {item['original_bytes']} → {item['compressed_bytes']} 字节"
                   f"（压缩比 {item['ratio']}）")
    pruned = report["pruned"]
    if pruned["removed"]:
        click.echo(f"  清理 {len(pruned['removed'])} 个归档，释放 {pruned['freed_bytes']} 字节")
    click.echo(f"本轮共省下 {report['saved_bytes']} 字节；归档现存 {pruned['kept']} 字节。")

    from atlas.log_rotation import maintain_run_logs

    runs = maintain_run_logs(directory, older_than_hours=older_than_hours)
    click.echo(f"会话日志：扫描 {runs['scanned']} 个，压缩 {len(runs['archived'])} 个，"
               f"省下 {runs['saved_bytes']} 字节。")


@logs_group.command("spill")
@click.option("--keep-days", type=int, default=14, help="溢出文件保留天数")
@click.option("--keep-total-mb", type=int, default=512, help="溢出文件总量上限（MB）")
@click.option("--min-age-hours", type=int, default=24, help="这个小时数内的文件一律不动（可能还在被引用）")
@click.option("--dry-run", is_flag=True, help="只报告会做什么")
def logs_spill(keep_days: int, keep_total_mb: int, min_age_hours: int, dry_run: bool) -> None:
    """清理溢出的工具输出（超大工具结果被写到内容寻址文件后没人回收）。"""
    from atlas import spill_store

    click.echo(spill_store.describe())
    report = spill_store.prune(
        keep_days=keep_days,
        keep_total_bytes=keep_total_mb * 1024 * 1024,
        min_age_hours=min_age_hours,
        dry_run=dry_run,
    )
    prefix = "将清理" if dry_run else "已清理"
    click.echo(
        f"{prefix} {report['removed_count']} 个文件，释放 {report['freed_bytes'] / 1024 / 1024:.1f} MB；"
        f"现存 {report['kept_bytes'] / 1024 / 1024:.1f} MB，跳过 {report['skipped']} 个。"
    )
    if dry_run:
        click.echo("（dry-run：没有删除任何文件）")


@main.group("plugins")
def plugins_group() -> None:
    """查看与热重载本地插件，不需要重启后端。"""


def _plugin_runtime():
    """Build a runtime over the same roots the backend uses.

    Kept identical to ``atlas/server.py`` on purpose: a reload driven from the CLI
    must see the same plugin set as the app, or "it loaded here but not there"
    becomes unexplainable.
    """
    from atlas.config import PROJECT_ROOT, get_config
    from atlas.plugins import PluginRuntime

    data_plugins = get_config().db_path.parent / "plugins"
    return PluginRuntime([PROJECT_ROOT / "plugins", data_plugins], data_plugins / "state.json")


@plugins_group.command("list")
def plugins_list() -> None:
    """列出发现到的插件及其组件数量。"""
    items = _plugin_runtime().discover()
    if not items:
        click.echo("没有发现插件。")
        return
    click.echo(f"共 {len(items)} 个插件：")
    for item in items:
        state = "已启用" if item.get("enabled") else "已停用"
        click.echo(
            f"  {item['name']}  v{item.get('version', '?')}  {state}"
            f"  技能 {len(item.get('skills') or [])}"
            f"  命令 {len(item.get('commands') or [])}"
            f"  Hook {item.get('hooks', 0)}"
            f"  MCP {len(item.get('mcp_servers') or [])}"
        )


@plugins_group.command("reload")
@click.argument("name")
def plugins_reload(name: str) -> None:
    """Ask the running backend to re-read one plugin (no fake local reload)."""
    from urllib.parse import quote

    import httpx

    from atlas.config import get_config

    port = os.environ.get("ATLAS_PORT") or str(get_config().server_port)
    base = f"http://127.0.0.1:{port}"
    url = f"{base}/api/plugins/{quote(name, safe='')}/reload"
    try:
        # Loopback traffic must not follow HTTP(S)_PROXY: on a machine with a
        # system proxy set, httpx otherwise sends 127.0.0.1 through it and
        # reports the proxy's 502 as "backend rejected the plugin".
        response = httpx.post(url, headers=_ws_headers(), timeout=30.0, trust_env=False)
    except httpx.HTTPError as exc:
        raise click.ClickException(
            f"Atlas 后端未运行或不可达（{base}，{type(exc).__name__}）。"
            "插件只能由持有运行时的后端重载；请先启动 `atlas serve` 或桌面端后重试。"
        ) from exc
    detail = ""
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    detail = str(payload.get("detail") or payload.get("error") or "")
    if not response.is_success:
        raise click.ClickException(
            f"后端拒绝重载插件 {name!r}（HTTP {response.status_code}）："
            f"{detail or response.text[:200]}"
        )
    loaded = (payload.get("loaded") if isinstance(payload, dict) else None) or {}
    click.echo(
        f"已请求运行中的后端重载 {name}：技能 {len(loaded.get('skills') or [])}"
        f" 命令 {len(loaded.get('commands') or [])}"
        f" Hook {loaded.get('hooks', 0)}"
        f"；清理旧能力 {payload.get('capabilities_removed', 0)} 项、"
        f"旧 Hook {payload.get('hooks_cleared', 0)} 个。"
    )


@plugins_group.command("dump-config")
@click.option("--profile", "profile_name", default=None, help="先应用指定 profile 层。")
@click.option("--bundle", "bundle_name", default=None, help="再应用指定 bundle 层。")
def plugins_dump_config(profile_name: str | None, bundle_name: str | None) -> None:
    """打印 profile → bundle → row patch 的有效配置，不回显凭据字段。"""
    import json
    from atlas.secrets_store import scrub

    result = scrub(_plugin_runtime().config_layers(profile_name, bundle_name))
    click.echo(json.dumps(result, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    cli_main()
