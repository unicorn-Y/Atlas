"""Docker-backed per-run command sandbox.

Container execution is the whole-run boundary.  When a run has no container
(Docker absent or not started) the manager still must not run a tool bare: it
falls back to the host boundary in :mod:`atlas.windows_job_sandbox`, whose ACL
rung is the single truth source (:mod:`atlas.safety.windows_acl_sandbox`).  The
report says which backend actually ran, and every refusal carries a structured
``sandbox_diagnosis`` (see :mod:`atlas.safety.sandbox_escalation`) so an agent
can tell a retry-able policy denial from a broken runner.
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import structlog

from atlas.safety.sandbox_policy import SANDBOX_MODES

log = structlog.get_logger()


def _sandbox_error_payload(
    detail: str,
    *,
    mode: str | None,
    backend: str | None,
    diagnosis: dict[str, Any] | None,
) -> dict[str, Any]:
    """A tool-result-shaped refusal carrying a structured sandbox diagnosis."""
    data: dict[str, Any] = {
        "error": detail,
        "sandbox_permissions": mode,
        "sandbox_enforced": False,
        "sandbox_diagnosis": diagnosis,
    }
    if backend is not None:
        data["sandbox_backend"] = backend
    return {
        "data": data,
        "content": [{"type": "text", "text": detail}],
        "is_error": True,
        "sandbox_enforced": False,
    }


class DockerSandboxManager:
    def __init__(self) -> None:
        self._status: tuple[float, dict[str, Any]] | None = None
        self._containers: dict[str, tuple[str, str]] = {}
        self._roots: dict[str, str] = {}

    @staticmethod
    def _require_local_workspace(workspace: str) -> None:
        if workspace.strip().casefold().startswith("ssh://"):
            raise RuntimeError(
                "Remote SSH sandbox requires a target-native confinement runner; "
                "local Docker/Job execution is not permitted."
            )

    async def status(self) -> dict[str, Any]:
        now = time.monotonic()
        if self._status and now - self._status[0] < 60:
            return dict(self._status[1])
        docker = shutil.which("docker")
        if not docker:
            result = {"available": False, "version": None,
                      "detail": "未找到 Docker 命令，请安装并启动 Docker Desktop 后重试。"}
        else:
            try:
                completed = await asyncio.to_thread(
                    subprocess.run, [docker, "version", "--format", "json"],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=8,
                )
                if completed.returncode == 0:
                    try:
                        payload = json.loads(completed.stdout or "{}")
                    except json.JSONDecodeError:
                        payload = {}
                    version = (payload.get("Client") or {}).get("Version") or \
                              (payload.get("Server") or {}).get("Version") or "unknown"
                    result = {"available": True, "version": str(version), "detail": "Docker 可用。"}
                else:
                    result = {"available": False, "version": None,
                              "detail": "Docker 命令可用，但 Docker 服务未运行或不可访问。"}
            except (OSError, subprocess.TimeoutExpired):
                result = {"available": False, "version": None,
                          "detail": "查询 Docker 状态超时或失败，请检查 Docker Desktop。"}
        self._status = (now, result)
        return dict(result)

    async def start(self, run_id: str, workspace: str, sandbox: dict[str, Any]) -> dict[str, str]:
        self._require_local_workspace(str(workspace))
        existing = self._containers.get(run_id)
        if existing:
            return {"container_id": existing[0], "image": existing[1]}
        root = str(Path(workspace).expanduser().resolve())
        image = str(sandbox.get("image") or "python:3.12-slim")
        if not image or image.startswith("-"):
            raise ValueError("Docker image is invalid")
        command = shutil.which("docker") or "docker"
        argv = [command, "run", "-d", "--rm", "--name",
                f"atlas-{re.sub('[^a-zA-Z0-9_.-]', '-', run_id)[:48]}",
                "-v", f"{root}:/workspace", "-w", "/workspace"]
        if not sandbox.get("network", False):
            argv.extend(["--network", "none"])
        argv.extend([image, "sh", "-lc", "while true; do sleep 3600; done"])
        completed = await asyncio.to_thread(
            subprocess.run, argv, cwd=root, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=60,
        )
        if completed.returncode:
            detail = (completed.stderr or completed.stdout).strip()[-2000:]
            raise RuntimeError(detail or "Docker 无法启动容器。")
        container_id = completed.stdout.strip().splitlines()[0]
        self._containers[run_id] = (container_id, image)
        self._roots[run_id] = root
        return {"container_id": container_id, "image": image}

    async def stop(self, run_id: str) -> None:
        entry = self._containers.pop(run_id, None)
        self._roots.pop(run_id, None)
        if not entry:
            return
        await asyncio.to_thread(
            subprocess.run, [shutil.which("docker") or "docker", "rm", "-f", entry[0]],
            capture_output=True, text=True, timeout=30,
        )

    async def _host_job_fallback(self, run_id: str, name: str,
                                 args: dict[str, Any]) -> dict[str, Any] | None:
        """Run a local execution tool inside the tightest host boundary available.

        Order of preference: the write-restricted ACL token from
        :mod:`atlas.safety.windows_acl_sandbox` (the one truth source, reached
        through :func:`atlas.windows_job_sandbox.run_in_job`) and, when that
        backend is unavailable, a Job Object (process-tree containment only).
        ``sandbox_backend`` names the one that ran, and ``read-only`` is refused
        when neither can enforce a write boundary -- a host without Docker no
        longer has to pretend.

        Every failure carries :mod:`atlas.safety.sandbox_escalation`'s structured
        ``sandbox_diagnosis`` so the agent can tell a *policy denial* (retry once
        with a wider mode) from a *runner spawn failure* or an *ACL preparation
        failure* (retrying with ``sandbox_permissions`` cannot fix either).
        """
        from atlas.safety.sandbox_escalation import (
            SandboxPreparationError,
            diagnose_acl_preparation_failure,
            runner_unavailable_diagnosis,
            sandbox_denial_marker,
        )
        from atlas.safety.windows_acl_sandbox import windows_acl_available
        from atlas.windows_job_sandbox import (
            JobSandboxUnavailable,
            run_in_job,
            sandbox_capabilities,
        )

        mode = str(args.get("sandbox_permissions") or "workspace-write").strip()
        if mode not in SANDBOX_MODES:
            # An unknown mode must never fall through to the weaker Job-Object
            # path as if it were a valid policy.
            return _sandbox_error_payload(
                f"unknown sandbox mode: {mode!r}; expected one of {', '.join(SANDBOX_MODES)}",
                mode=None, backend=None, diagnosis=None,
            )
        workspace = Path(self._roots.get(run_id) or args.get("cwd") or ".").resolve()
        cwd = Path(str(args.get("cwd") or workspace)).expanduser().resolve()
        if not cwd.is_relative_to(workspace):
            raise PermissionError("沙箱命令的工作目录必须位于工作目录内。")

        provider_name: str | None = None
        if mode in ("read-only", "workspace-write"):
            # The provider facade is the one place that decides which backend
            # can enforce this policy; validating here means a missing/invalid
            # root is a structured fail-closed answer rather than a mid-child
            # surprise.  Confinement itself still goes through run_in_job below
            # so the captured-stdio contract of this executor is preserved.
            from atlas.safety.sandbox_escalation import (
                SandboxInvalidRootError,
                diagnose_acl_preparation_failure,
            )
            from atlas.safety.sandbox_policy import SandboxExecutionPolicy
            from atlas.safety.sandbox_provider import resolve_sandbox_provider

            policy = SandboxExecutionPolicy(mode=mode, workspace_root=str(workspace))
            provider = resolve_sandbox_provider(policy)
            provider_name = provider.provider_name
            try:
                provider.validate_policy(policy)
            except SandboxInvalidRootError as exc:
                diagnosis = diagnose_acl_preparation_failure(
                    exc, mode=mode, blocked_path=str(workspace),
                ).as_dict()
                return _sandbox_error_payload(
                    str(exc), mode=mode, backend=provider_name, diagnosis=diagnosis,
                )

        shell_command: str | None = None
        argv: list[str] = []
        if name == "local_shell":
            shell_command = str(args.get("command", ""))
        elif name == "local_exec":
            argv = [str(args.get("executable", "")), *[str(a) for a in args.get("args", [])]]
        elif name == "local_git":
            action = str(args.get("action", "status"))
            raw_git_paths = args.get("paths", ["."])
            raw_git_args = args.get("args", [])
            if not isinstance(raw_git_paths, (list, tuple)):
                raise ValueError("Git paths must be an array of strings")
            if not isinstance(raw_git_args, (list, tuple)):
                raise ValueError("Git args must be an array of strings")
            read_only_actions = {"status", "diff", "log", "branch", "show"}
            if mode == "read-only" and action not in read_only_actions:
                detail = (
                    f"local_git action {action!r} is not allowed under read-only; "
                    "only status/diff/log/branch/show are available."
                )
                return _sandbox_error_payload(
                    detail, mode=mode, backend="win32acl", diagnosis=None,
                )
            operations = {
                "status": ["status", "--short", "--branch"],
                "diff": ["diff"],
                "log": ["log", "-10", "--oneline", "--decorate"],
                "branch": ["branch", "--list"] if mode == "read-only"
                else ["branch", "--show-current"],
                "show": ["show"],
                "add": ["add", "--", *[str(item) for item in raw_git_paths]],
                "commit": ["commit", "-m", str(args.get("message", "Atlas change"))],
                "pull": ["pull"],
                "fetch": ["fetch"],
                "push": ["push"],
            }
            if action not in operations:
                raise ValueError(f"Unsupported Git action: {action}")
            for token in [*operations[action], *[str(item) for item in raw_git_args]]:
                lowered = token.casefold()
                if lowered.startswith((
                    "--upload-pack", "--receive-pack", "--ext-diff", "--config",
                    "--exec-path", "--git-dir", "--work-tree", "--output", "--no-index",
                )) or lowered.startswith("-c"):
                    raise ValueError(
                        f"Git option {token!r} is refused: it can execute code or "
                        "write outside the repository."
                    )
            argv = ["git", *operations[action], *[str(item) for item in raw_git_args]]
        else:
            return None
        timeout = float(args.get("timeout") or 120)

        acl_diagnosis: dict[str, Any] | None = None
        if mode in ("read-only", "workspace-write") and windows_acl_available():
            # Materialize the bundled diagnosis skill once per process so an
            # agent that hits an ACL failure can read the same troubleshooting
            # steps the structured diagnosis references.
            from atlas.safety.windows_acl_sandbox import ensure_acl_diagnosis_skill

            try:
                ensure_acl_diagnosis_skill()
            except Exception:  # noqa: BLE001 - diagnostics must not block the run
                log.debug("sandbox.acl_diagnosis_skill_unavailable", exc_info=True)
            try:
                result = await run_in_job(
                    argv, mode=mode, cwd=cwd, timeout=timeout,
                    acl_sandbox=True, workspace_root=str(workspace),
                    shell_command=shell_command,
                )
            except JobSandboxUnavailable as exc:
                # The runner itself is unusable. Keep the capability by falling
                # back to the Job boundary below, but tell the caller why.
                acl_diagnosis = runner_unavailable_diagnosis(
                    str(exc), mode=mode, blocked_path=str(workspace),
                ).as_dict()
            except SandboxPreparationError as exc:
                # Host grants could not be prepared: fail closed instead of
                # silently weakening the boundary to a Job Object.
                diagnosis = diagnose_acl_preparation_failure(
                    exc, mode=mode, blocked_path=str(workspace),
                ).as_dict()
                return _sandbox_error_payload(
                    str(exc), mode=mode, backend="win32acl", diagnosis=diagnosis,
                )
            else:
                payload = result.as_dict()
                payload["sandbox_backend"] = "win32acl"
                payload["sandbox_provider"] = provider_name or "windows-acl"
                payload["sandbox_permissions"] = mode
                text = payload["stdout"] or payload["stderr"] or f"exit {payload['exit_code']}"
                denial = payload.get("sandbox_diagnosis")
                if denial is not None and denial["category"] == "policy_denial":
                    # The marker is the vocabulary both enforcing families teach,
                    # so the model recognises this refusal identically wherever
                    # it comes from; the suggested fix carries the one sanctioned
                    # retry (or the stop instruction) into text-only consumers.
                    text = f"{text}\n{sandbox_denial_marker(mode)}\n{denial['suggested_fix']}"
                return {
                    "data": payload,
                    "content": [{"type": "text", "text": text}],
                    "is_error": bool(payload["exit_code"]) or payload["timed_out"],
                    "sandbox_enforced": payload["enforced"],
                }

        caps = sandbox_capabilities()
        if not caps.get("available"):
            detail = (
                "no host sandbox backend is usable: the Windows ACL restricted-token "
                "backend is unavailable and no Job Object backend exists; refusing to "
                "run the command unconfined"
            )
            return _sandbox_error_payload(
                detail, mode=mode, backend=None,
                diagnosis=acl_diagnosis or runner_unavailable_diagnosis(
                    detail, mode=mode, blocked_path=str(workspace),
                ).as_dict(),
            )
        if mode == "read-only":
            # Without the ACL layer a Job Object cannot enforce a filesystem
            # boundary. Refuse rather than run a "read-only" command that is
            # free to write.
            detail = (
                "read-only sandbox is not enforceable on this host; install "
                "Docker or use workspace-write."
            )
            return _sandbox_error_payload(
                detail, mode=mode, backend="win32job",
                diagnosis=acl_diagnosis or runner_unavailable_diagnosis(
                    detail, mode=mode, blocked_path=str(workspace),
                ).as_dict(),
            )

        if shell_command is not None:
            argv = ["cmd", "/c", shell_command]

        try:
            result = await run_in_job(argv, mode=mode, cwd=cwd, timeout=timeout)
        except JobSandboxUnavailable:
            return None

        payload = result.as_dict()
        payload["sandbox_backend"] = "win32job"
        payload["sandbox_provider"] = provider_name or "win32job"
        payload["sandbox_permissions"] = mode
        if acl_diagnosis is not None:
            # The ACL backend was unusable; the Job boundary ran instead. The
            # caller must be able to see the weaker backend and why.
            payload["detail"] = f"{payload['detail']}; acl backend unavailable: " \
                                f"{acl_diagnosis['detail']}"
            payload["sandbox_diagnosis"] = acl_diagnosis
        text = payload["stdout"] or payload["stderr"] or f"exit {payload['exit_code']}"
        return {
            "data": payload,
            "content": [{"type": "text", "text": text}],
            "is_error": bool(payload["exit_code"]) or payload["timed_out"],
            "sandbox_enforced": payload["enforced"],
        }

    async def call_tool(self, run_id: str, name: str, args: dict[str, Any]) -> dict[str, Any]:
        requested_cwd = str(args.get("cwd") or self._roots.get(run_id) or "")
        self._require_local_workspace(requested_cwd)
        entry = self._containers.get(run_id)
        if not entry:
            # No container for this run. On a host where Docker is absent or not
            # started, a per-call Job Object can still contain the process tree,
            # which is strictly better than running unsandboxed. The result says
            # which backend ran so a caller can never mistake the two.
            host = await self._host_job_fallback(run_id, name, args)
            if host is not None:
                return host
            raise RuntimeError("Docker 沙箱容器尚未启动。")
        container, image = entry
        workspace = Path(self._roots[run_id]).resolve()
        cwd = Path(str(args.get("cwd") or workspace)).expanduser().resolve()
        if not cwd.is_relative_to(workspace):
            raise PermissionError("Docker 沙箱命令的工作目录必须位于工作目录内。")
        relative = cwd.relative_to(workspace).as_posix()
        container_cwd = "/workspace" if relative == "." else f"/workspace/{relative}"
        if name == "local_shell":
            command = ["sh", "-lc", str(args.get("command", ""))]
        elif name == "local_exec":
            executable = str(args.get("executable", ""))
            if not executable or executable.startswith(("/", "\\")) or ".." in Path(executable).parts:
                raise ValueError("容器可执行文件必须使用镜像内安装的命令名。")
            command = [executable, *[str(arg) for arg in args.get("args", [])]]
        elif name == "local_git":
            action = str(args.get("action", "status"))
            actions = {"status": ["status", "--short", "--branch"], "diff": ["diff"],
                       "log": ["log", "-10", "--oneline", "--decorate"],
                       "branch": ["branch", "--show-current"],
                       "add": ["add", *args.get("paths", ["."])],
                       "commit": ["commit", "-m", str(args.get("message", "Atlas change"))],
                       "pull": ["pull"], "fetch": ["fetch"], "push": ["push"]}
            if action not in actions:
                raise ValueError("不支持的 Git 操作。")
            command = ["git", *actions[action], *[str(arg) for arg in args.get("args", [])]]
        else:
            detail = "沙箱模式下此工具不可用。"
            return {"data": {"error": detail}, "content": [{"type": "text", "text": detail}],
                    "is_error": True}
        requested_mode = args.get("sandbox_permissions")
        if requested_mode is not None and (
            not isinstance(requested_mode, str) or requested_mode not in {
                "read-only", "workspace-write", "danger-full-access",
            }
        ):
            detail = "sandbox_permissions must be read-only, workspace-write, or danger-full-access."
            return {"data": {"error": detail, "sandbox_permissions": requested_mode,
                             "sandbox_enforced": False},
                    "content": [{"type": "text", "text": detail}], "is_error": True}
        if requested_mode == "danger-full-access":
            detail = "Docker 沙箱不能安全授予 danger-full-access；此次调用已拒绝。"
            return {"data": {"error": detail, "sandbox_permissions": requested_mode,
                             "sandbox_enforced": False},
                    "content": [{"type": "text", "text": detail}], "is_error": True}
        docker = shutil.which("docker") or "docker"
        if requested_mode == "read-only":
            # A running Docker container cannot change a bind mount from rw to
            # ro for one exec. Run this call in a disposable container with a
            # read-only workspace mount so the requested boundary is real.
            argv = [docker, "run", "--rm", "--network", "none", "--mount",
                    f"type=bind,source={workspace},target=/workspace,readonly",
                    "-w", container_cwd, image, *command]
        else:
            argv = [docker, "exec", "-w", container_cwd, container, *command]
        started = time.monotonic()
        try:
            completed = await asyncio.to_thread(
                subprocess.run, argv, cwd=str(workspace), capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=float(args.get("timeout", 120)),
            )
            stdout, stderr, code = completed.stdout, completed.stderr, completed.returncode
        except subprocess.TimeoutExpired as exc:
            stdout = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
            stderr, code = "命令超时", 124
        duration = round(time.monotonic() - started, 3)
        output = (stdout + stderr).replace("/workspace", str(workspace))
        result_mode = requested_mode or "workspace-write"
        return {"data": {"command": " ".join(command), "cwd": str(cwd), "exit_code": code,
                         "stdout": stdout.replace("/workspace", str(workspace)),
                         "stderr": stderr.replace("/workspace", str(workspace)),
                         "duration_seconds": duration, "state": "completed",
                         "sandbox_permissions": result_mode, "sandbox_enforced": True},
                "content": [{"type": "text", "text": output}], "is_error": code != 0}
