# 真实测试记录（隔离候选）
Linux 云端隔离检出。基线为 `77d6067730500ba73c1294fcf94d70415f396174`。以下是真实命令和原始输出摘录；路径与环境身份不随代码公开。没有 Windows 真机或私有账户结果。默认 pytest 仍保留项目原生 conftest/marker 策略，不是运行线上模型的 live lane。

## 定向后端
```sh
PYTHONPATH=core python -m pytest -q core/tests/test_radar_collectors.py core/tests/test_radar_intelligence.py core/tests/test_cortex_sync_and_mcp.py
```
```text
..................................................................       [100%]
66 passed in 9.90s
```
28 个采集 fixture + 13 个智能处理用例 + 25 个已有 Cortex 回归。使用合成数据。仅 Cortex 自己的测试会建立受控本机回环；不把 mock 当成实站成功。

## 端到端 REST 冒烟
真实 FastAPI / OriginGuard / TestClient、SQLite WAL/FTS5、RadarScheduler 与 B 投影。仅 HTTP 采集器注入一个固定 JSON，模型网络禁用。通过 REST 新增/读取/删除源、手动刷新、全文检索、精确 cluster 定位、分类看板、规则预览与保存、简报、收藏/已读/屏蔽动作；原始流不会创建 Cortex DB，显式点击后真实写入临时 Cortex。
```text
PASS: OriginGuard/403; secret rejection; 16 presets; custom source CRUD; one synthetic fetch; cooldown; FTS feed; exact citation; boards; rules; digest; actions; no automatic Cortex write; explicit save saved; dismiss invalidates brief.
```
独立 B 回读（另一次测试）：
```text
B→C independent TestClient: legacy source/config and health redaction, credential rejection, manual mock poll, feeds+boards category, origin links, rule preview and persist, brief citation, star/dismiss invalidation: PASS; outbound stub calls: 1
```

实际 Atlas create_app 与自身中间件也已单独运行（合成临时 HOME、空应用生命周期依赖，禁外网；不是生产进程）：

```text
native host 200 16
foreign origin 403
```

## 交互和构建
```sh
cd frontend
npx vitest run src/renderer/pages/RadarPage.test.tsx
npm run build:web
```
```text
Test Files  1 passed (1)
     Tests  7 passed (7)
npm run build:web: tsc -p tsconfig.renderer.json --noEmit && vite build
✓ built in 2.86s
[atlas-web-pwa] version=0.1.1 emitted service-worker.js + web-icon-512.png
```
编译保留 Vite 的既有大 chunk 与动态/静态混用警告。新增实际宿主：在 happy-dom 中挂载未经替换的 App/Sidebar/HomeView/Composer，先点击侧栏进入，点击首页回退，再输入 /radar 并按 Enter，雷达 h2 两次实际出现。无网络后端使用 503 fixture；不像静态 grep，此用例会在缺少注册时失败。测试输出：

```text
✓ opens the actual App shell through the sidebar and /radar in the Composer 2027ms
Test Files  1 passed (1)
     Tests  7 passed (7)
```

备用无头 Chromium 的沙箱进程未成功启动，未关闭其沙箱重试，不宣称真机 GUI 通过。

## 全量门禁
在基线和候选各自的隔离检出、临时 HOME、独立 PID/网络命名空间运行 `python -m pytest -q core/tests --disable-warnings` 和 `vitest run --maxWorkers=2`。仅使用离线可运行的临时依赖集合，未伪装 Windows。
初始精确基线缺少依赖，收集即停止（200 errors）；补装后两边已实际开始执行。没有新增跳测或改写既有测试。两树全量后端出现既有失败且部分 SDK 模拟 HTTP/子进程用例等待回环，没有终局绿灯。完整运行日志与有界分片已另保留，见下方冻结快照。
基线前端：`Test Files 2 failed | 418 passed (420)`；`Tests 2 failed | 2676 passed | 3 skipped (2681)`。失败为 Linux 环境中的 Windows Python 优先级及 Windows desktop IPC 设备字段断言。候选真实输出：

```text
Test Files  2 failed | 419 passed (421)
     Tests  2 failed | 2683 passed | 3 skipped (2688)
```

精确对照两份输出的失败用例名称和断言一致；新增 7 个 Radar 交互测试全部通过；整套 Vitest 不是全绿。


### 后端冻结快照（不等于全绿）
后端源文件与通过 66 项定向门禁的候选字节一致。原生整套收集基线 9563/9783 个测试（220 由项目默认策略 deselect）；两树前 1904 个执行标记序列完全一致，含 160 个失败标记。旧 SDK 子进程测试会请求回环模拟模型，但隔离网络命名空间未提供可用回环路由；不为此修改宿主网络。原始整套没有最终通过回执。

独立在两棵工作树按 nodeid 重跑八个先出现的失败，确认以下八个在两边抛出的错误相同：缓存 HTTP worker 等待（assert False）、MoA 提议路由（All MoA proposal routes failed）、MoA 取消流（assert False）、Side question（provider failed）、Windows proactor（assert False）、三个既有出站 webhook 用例（assert False）。只归因已比对的节点，不推及其余失败。

另起独立 PID/网络命名空间做有界分片，每片 100 秒硬超时、显式记录退出码；并未跳过/重写现有测试。冻结快照的共同节点中至少 680 个两边状态一致，其中 38 个两边失败/报错；至少 5 片各自因时限退出。它们与原整套有重叠，**不可相加作全量通过率**；未完成节点、平台依赖及 Win11 真机回归均待终审。现有测试使用的 Linux/Windows 以及受限网络差异仍需在主机验证。

### 可复现的 REST 冒烟脚本
在仓库根以 `PYTHONPATH=core python <脚本文件>` 执行（仅临时数据）：

```python
"""Run with PYTHONPATH=core and the Atlas test dependencies."""
from dataclasses import replace
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi import FastAPI
from fastapi.testclient import TestClient
from atlas.origin_guard import OriginGuard
from atlas.api.radar_router import router
from atlas.radar.db import RadarDB
from atlas.radar.scheduler import RadarScheduler

with TemporaryDirectory() as temp:
    for key in ("HOME","USERPROFILE","ATLAS_DATA_DIR"):
        os.environ[key] = temp
    os.environ["ATLAS_CORTEX_DB"] = str(Path(temp)/"synthetic-memory.sqlite")
    db = RadarDB(Path(temp)/"synthetic-radar.db")
    app = FastAPI()
    app.include_router(router)
    app.add_middleware(OriginGuard)
    app.state.radar_db = db
    fetches = []
    async def fixture(url, *, headers=None):
        assert url == "https://feed.example/public" and not headers
        fetches.append(url)
        return json.dumps({"items":[{"id":"release","url":"https://news.example/event",
            "title":"Qwen model release: free credits","content_text":"AI public beta"}]}).encode()
    app.state.radar_scheduler = RadarScheduler(db,fetcher=fixture)
    for src in db.list_sources():
        db.save_source(replace(src,enabled=False))
    with TestClient(app) as client:
        def req(method,path,status=200,**kw):
            res=client.request(method,"/api/radar"+path,**kw)
            assert res.status_code==status,(method,path,res.status_code)
            return res.json()
        assert len(req("GET","/sources")["sources"])==16
        assert client.get("/api/radar/sources",headers={"origin":"https://outside.example"}).status_code==403
        bad=req("POST","/sources",422,json={"name":"rejected","kind":"rss","credentials":"fixture-only"})
        assert "fixture-only" not in str(bad)
        s=req("POST","/sources",201,json={"kind":"rss","name":"Fixture","config_json":{"url":"https://feed.example/public"}})
        assert not s["has_credentials"] and "url" not in s["config_json"]
        results=req("POST","/poll-all")["results"]
        assert len(results)==1 and results[0]["status"]=="ok" and len(fetches)==1
        assert req("POST","/sources/"+s["id"]+"/poll")["status"]=="cooldown"
        f=req("GET","/feed",params={"q":"Qwen","hours":1})["items"]
        assert len(f)==1 and f[0]["source_count"]==1
        cid,item=f[0]["cluster_id"],f[0]["id"]
        assert req("GET","/feed",params={"cluster_id":cid})["items"][0]["id"]==item
        assert sum(b["count"] for b in req("GET","/boards")["boards"])==1
        assert req("GET","/brief")["points"][0]["cluster_id"]==cid
        rules="[新事件]\n+Qwen\nrelease\n@2"
        assert req("POST","/rules/test",json={"rules_text":rules})["matched_count"]==1
        req("PUT","/rules",json={"rules_text":rules})
        assert req("GET","/rules")["rules_text"]==rules
        path="/items/"+item+"/action"
        for op in ["read","unread","star","unstar"]:
            assert req("POST",path,json={"action":op})["ok"]
        assert not Path(os.environ["ATLAS_CORTEX_DB"]).exists()
        saved=req("POST",path,json={"action":"save_to_cortex","note":"synthetic review"})
        assert saved["status"] in {"saved","starred_only"},saved["status"]
        assert req("GET","/feed",params={"starred_only":True})["items"][0]["id"]==item
        assert req("POST",path,json={"action":"dismiss","scope":"cluster"})["ok"]
        assert not req("GET","/brief")["points"]
        assert not req("GET","/health")["errors"]
        req("DELETE","/sources/"+s["id"])
        print("PASS: OriginGuard/403; secret rejection; 16 presets; custom source CRUD; one synthetic fetch; cooldown; FTS feed; exact citation; boards; rules; digest; actions; no automatic Cortex write; explicit save "+saved["status"]+"; dismiss invalidates brief.")
```
