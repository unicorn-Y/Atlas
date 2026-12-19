# Cortex v2 · 精准门禁记录

隔离 Linux、Python 3.12.16、Node 24.24.0，锁文件安装前端依赖，后端用仓库 `core[dev]`（pytest 9.2.0、FastAPI 0.168.3、Starlette 1.11.2、HTTPX 0.28.1）。固定 v1 和候选用同一环境、独立测试 HOME 与合成数据。本文只保留可公开摘要，不附原始日志。

## 按机主指定范围 + 真实回环传输验收

固定基线：`8edaf6ca3195bc57f683872b99c1a322bc32a95a`。从固定基线计算的最终源码和测试差异（`git diff --cached HEAD -- core frontend`）SHA-256：`081098271e44bb6dc4eb6e4569b40659f4f9d2ef2cac349a46b37cee0d99d3a1`。

七份 Cortex 后端（v1 五份加本次两份）、`test_api_runtime.py`、完整 `test_agent_run_phases.py`、直接关联应用生命周期节点。候选的真实回环门禁：

```sh
PYTHONPATH="$CORTEX_HARNESS_DIR:core" ATLAS_CORTEX_SYNC_ENABLED=0 ATLAS_LIVE=0 CORTEX_TEST_LOOPBACK=127.0.0.1 \
python -m pytest -q -p cortex_real_loopback core/tests/test_cortex_*.py core/tests/test_api_runtime.py core/tests/test_agent_run_phases.py core/tests/test_r1_api_security_and_ws.py::test_lifespan_starts_and_stops_owned_background_services
```

上方命令加插件的结果与移除 `-p cortex_real_loopback` 后的裸 pytest **分开**：

| 对象 | 结果（各次独立运行，不加总） |
|---|---|
| 最终候选，正式精准范围，真实 IPv4 回环 | `101 passed, 6 warnings in 15.55s` |
| 最终候选，相同范围，仓库默认 TestClient | `3 failed, 98 passed, 6 warnings in 15.08s` |
| 固定 v1，相同范围（仅 v1 已有的 Cortex 文件），默认 TestClient | `3 failed, 60 passed, 6 warnings in 9.93s` |
| 最终候选，直接关联的 kernel 模型输入、媒体/结果 finalizer | `25 passed in 7.47s` |

直接关联的 kernel 验证命令：`python -m pytest -q core/tests/test_kernel_volatile_context_projection.py::test_multiturn_wire_projects_sources_and_reads_kernel_persisted_audit core/tests/test_tool_result_media_projection.py core/tests/test_tool_result_finalize.py`。这里验证改动所到的模型输入、结果投影与既有结果处理，并非所有 kernel 功能。

机主指定的 `test_memory_page_replace.py` 在固定 Git 树和候选中均不存在，不计通过。现有 `test_apply_only_managed_block_preserve_crlf_backup` 验证的是外部总览的托管区替换及备份，不冒充任意记忆页替换。

## 三条原 v1 失败，最小修复后原断言通过

- `core/tests/test_cortex_experience.py::test_auto_hint_respects_memory_scope`：补回经验提示接线。
- `core/tests/test_cortex_projects.py::test_automatic_injection_respects_permissions_and_existing_chat`：补回短提示项目交接接线。两个接线均沿用记忆范围，拒绝 worker、project-only、关闭记忆和 `/clean`；已有历史不自动交接。原生引用 ID 经格式过滤再进引用清单；召回正文是有界、转义、非指令的当前轮参考。
- `core/tests/test_cortex_experience.py::test_failed_tool_briefing_reaches_model_but_not_saved_output`：失败案例仅投影至主模型请求中的工具消息副本，原工具内容、回执、通知、持久消息和压缩输入不变。用本机假模型捕获成功请求并检查已保存记录，不接真实模型。

C 单跑三节点 `3 passed in 7.47s`，B 用相同源码另跑 `3 passed in 7.16s`。初始交接、经验和 L2 仍走现有用户轮动态上下文审计；该机制会保存用户轮审计元数据，不等同于工具失败提示的仅请求副本语义。

## 三个旧 HTTP 断言，传输层对照

```text
core/tests/test_cortex_experience.py::test_lookup_over_http_and_stdio
core/tests/test_cortex_integration.py::test_pagination_and_mcp
core/tests/test_cortex_projects.py::test_http_stdio_and_active
```

裸 pytest 的默认无凭据 TestClient 发来的 peer 是非 IP 名称，授权拒绝后旧测试读取 JSON-RPC `result` 失败。本次真实回环验收仅给以上三例换成真实动态端口的 Uvicorn TCP 客户端；业务代码、旧测试文件和断言均不变。服务端 `proxy_headers=False`，观测 TCP 栈给出的对端地址，不改写 ASGI scope，不注入验证头。

IPv4 三例已含在正式精准运行；IPv6 用上述相同命令改为 `CORTEX_TEST_LOOPBACK=::1` 且只列这三个节点：`3 passed in 5.67s`。无 Token 只允许实际回环；配置 Token 后两个回环均拒无凭据和错凭据、接受合法合成凭据。额外独立验证：IPv4 `1 passed in 0.98s` 、IPv6 `1 passed in 1.03s`。每次也以保留测试网段的 ASGI peer 对照（不建立非回环连接），伪造转发头不能获得本机授权。原项目 `test_hub_http_authenticated_verified_receipt` 在精准范围内另验证 OriginGuard 拒绝和 Hub 持久回执。

<details><summary>正式真实回环插件全文（保存为 cortex_real_loopback.py）</summary>

```python
"""Use a real TCP peer in exactly three existing compatibility tests."""
import os
import socket
import threading
import time
from contextlib import contextmanager

import httpx
import pytest
import uvicorn

LEGACY = {
    ("test_cortex_experience.py", "test_lookup_over_http_and_stdio"),
    ("test_cortex_integration.py", "test_pagination_and_mcp"),
    ("test_cortex_projects.py", "test_http_stdio_and_active"),
}

@contextmanager
def real_client(app):
    address = os.environ.get("CORTEX_TEST_LOOPBACK", "127.0.0.1")
    assert address in {"127.0.0.1", "::1"}
    family = socket.AF_INET6 if address == "::1" else socket.AF_INET
    peers = set()
    with socket.socket(family) as sock:
        sock.bind((address, 0))
        sock.listen(16)

        async def observe(scope, receive, send):
            if scope["type"] == "http":
                peers.add(scope["client"][0])
            await app(scope, receive, send)

        config = uvicorn.Config(
            observe, lifespan="off", log_level="critical",
            proxy_headers=False, access_log=False,
        )
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(250):
                if server.started:
                    break
                time.sleep(.01)
            assert server.started
            host = f"[{address}]" if family == socket.AF_INET6 else address
            base_url = f"http://{host}:{sock.getsockname()[1]}"
            with httpx.Client(base_url=base_url, trust_env=False, timeout=10) as client:
                yield client
            assert peers == {address}, "wrong TCP peer"
        finally:
            server.should_exit = True
            thread.join(5)
            assert not thread.is_alive()

@pytest.fixture(autouse=True)
def use_tcp_for_legacy_cases(request, monkeypatch):
    if (request.path.name, request.node.name) in LEGACY:
        assert not os.getenv("ATLAS_CORTEX_HUB_TOKEN")
        monkeypatch.setattr(request.module, "TestClient", real_client)
```
</details>

<details><summary>独立权限负向测试（保存为 test_cortex_transport_deny.py）</summary>

将两文件放在同一隔离目录，设置 `CORTEX_HARNESS_DIR`，先为测试设置独立 `HOME`、`ATLAS_DATA_DIR`、`HERMES_HOME`，再分别以 `CORTEX_TEST_LOOPBACK=127.0.0.1` 和 `CORTEX_TEST_LOOPBACK=::1`、`PYTHONPATH="$CORTEX_HARNESS_DIR:core" python -m pytest -q "$CORTEX_HARNESS_DIR/test_cortex_transport_deny.py"` 运行。

```python
"""Local denial checks; RFC 5737 TEST-NET-1 never opens a real socket."""
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api import cortex_router
from cortex_real_loopback import real_client


def test_mcp_auth_denies_untrusted_peer_and_tokenless_loopback(monkeypatch):
    app = FastAPI()
    app.include_router(cortex_router.router)
    rpc = {"id": 1, "method": "tools/list"}
    monkeypatch.delenv("ATLAS_CORTEX_HUB_TOKEN", raising=False)
    with TestClient(app, client=("192.0.2.9", 5000)) as remote:
        assert remote.post("/mcp/cortex", json=rpc).status_code == 403
        assert remote.post(
            "/mcp/cortex", json=rpc,
            headers={"X-Forwarded-For": "127.0.0.1"},
        ).status_code == 403
    monkeypatch.setenv("ATLAS_CORTEX_HUB_TOKEN", "synthetic-local-hub")
    with real_client(app) as local:
        assert local.post("/mcp/cortex", json=rpc).status_code == 403
        assert local.post("/mcp/cortex", json=rpc, headers={
            "Authorization": "Bearer invalid",
        }).status_code == 403
        response = local.post("/mcp/cortex", json=rpc, headers={
            "Authorization": "Bearer synthetic-local-hub",
        })
        assert response.status_code == 200
        assert len(response.json()["result"]["tools"]) == 9
```
</details>

## 前端

从 `frontend` 运行 `vitest run src/renderer/components/cortex src/renderer/pages/MemoryPage.test.tsx`：**4 个文件、11/11 测试**，覆盖 ExperienceView、LiveSessionsView、ProjectLinesView 和 MemoryPage 的 Cortex 视图及健康时零提示。 `npm run build:web`：TypeScript 与 Vite 构建退出码 0，Vite `built in 2.37s`；有 bundle 大小及重复导入提示，无构建错误。

## 超出正式范围的诊断

- 额外跑整个 `test_kernel_volatile_context_projection.py` 时，`::test_recalled_reference_survives_compaction_tail_and_snapshot_restore` 在未改的 `session_sync.py::restore_session_snapshot` 报 `Invalid session snapshot: manifest integrity check failed`；固定基线单节点独立复现：`1 failed in 5.52s`。该测试单独直接构造 compaction snapshot，不进入本轮 kernel.run 工具模型投影。不把它算通过，不改 snapshot 源码和测试。
- 此前整仓诊断按机主纠偏停下，没有形成整仓验收结论，旧的两项 Linux 上 Windows 专属 Vitest 结果不在精准门禁内。没有运行用户桌面、真实两台设备断线/续传、真实 Hub TLS 服务、真实会话、外部指令文件写入、模型质量和 24 小时可靠性。远端 A/B 回读必须以真实最终 GitHub SHA 为准。
