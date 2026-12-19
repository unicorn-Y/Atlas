from __future__ import annotations

import sqlite3
from pathlib import Path

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .db import CortexDB


_JOURNALS = [

    # 2026-12-19：基于今天真实会话与工程产出提纯的记忆日记
    {
        "date": "2026-12-19",
        "title": "Atlas Cortex 从空壳 UI 转向真数据采集与记忆日记/习惯双引擎",
        "narrative": (
            "今天的主线是彻底理顺并落地自己的跨设备、跨 Agent 统一个人记忆系统（Atlas Cortex）。"
            "凌晨到下午先在旧会话里推进了两版前端界面，但会话拉到 26 万 tokens 后出现明显膨胀——堆了 6,865 行前端和 11 个页面，其中 1,364 行全是手编假数据，还没接通 1 字节真实记录。\n\n"
            "傍晚果断切新会话复盘纠偏，决定立刻停画空壳，转而直接探查本机与远端笔记本的真实落盘结构。"
            "实测挖出两台电脑里已经沉睡着约 4,000 场真实会话、超过 100 万条结构化事件：其中 Hermes 主库（2.61 GB，52.5 万条消息）藏在 %LOCALAPPDATA%\\hermes\\state.db 而非 ~/.hermes；ZCode（1.25 GB）和 Codex（889 MB）都是极规整的只读 SQLite；DSH（214 场）是 Zstd 压缩 JSONL；反重力（主机 28 + 笔记本 97 场）有原生摘要库与 transcript.jsonl。\n\n"
            "看清底牌后放弃盲套笨重的第三方全家桶，用不到 400 行纯 Python 写完 6 个只读增量采集器 + 强制 DLP 密钥脱敏 + SQLite FTS5（trigram）索引库与本地 API（8787 端口）。"
            "首轮导入最近 45 天真数据一次性零报错跑通：入库 336 场会话、88,575 条轨迹，并在入库前自动拦截脱敏了 425 处真实敏感凭据。\n\n"
            "晚上亲自体验界面后，进一步否掉了矫情的“生命长卷”和大纲目录式排版，确立了最终真正好用的 4 块主力结构："
            "底层留住按天累加的「每日流水」和「完整会话馆」，上面独立做「记忆日记」（有因果、有细节、可手动补充的每日提纯）和「我的习惯」（跨 Agent 开新会话自动生效、可更新演化）。"
            "最后还冒出一个很硬核的后续方向：利用记忆系统记录的强模型完整干活轨迹，做经验蒸馏给弱模型（如 DS）复用。"
        ),
        "decisions": [
            "冻住 11 页假数据 UI，改为真数据驱动：只重点做通「记忆日记」「每日流水」「完整会话馆」「我的习惯」四大主力模块。",
            "5 大 Agent 采集器采用极薄自研只读 Python 适配器，不盲装 claude-mem / origin 全家桶；后续电脑时长直接复用 ActivityWatch，冷归档复用笔记本 rclone。",
            "彻底废除“生命长卷”命名和书本大纲排版，拆清「每日流水（原始底账）」与「记忆日记（提纯叙事）」。",
            "把「我的习惯」单独建库做管理界面，通过安全托管区块自动编译同步到各 Agent 全局规则，让新会话无需重复交代。",
        ],
        "findings": [
            "Hermes 最大数据源（2.61 GB / 525,600 条消息）在 %LOCALAPPDATA%\\hermes\\state.db，~/.hermes 下几乎为空，常规开源采集器会直接漏采。",
            "Codex 新版历史已全部结构化投影在 ~/.codex/thread_history_1.sqlite（21.8 万条 thread_items），sessions/ 下是 .jsonl.zst 压缩卷而非纯 .jsonl。",
            "DLP 脱敏拦截极具必要性：仅 336 场历史里就真实截获 223 个 sk- 密钥、194 处密文键值对与 6 个 GitHub Token。",
        ],
        "open_loops": [
            "将 Atlas Cortex 后端部署到 24h 远端笔记本（<REMOTE_HOST_IP>），打通主机与笔记本双机汇聚及统一 MCP 召回。",
            "配置日记自动整理模型 API，实现每天夜间/空闲定时自动生成记忆日记并抽提候选习惯。",
            "深入研究“强模型干活经验蒸馏给弱模型（如 DS）复用”的具体落地架构（Playbook / 轨迹范例检索 / 避坑清单注入）。",
        ],
        "user_notes": "",
        "citations": [
            {
                "session_id": "antigravity:c0cd6fb5-312e-4cd2-a34c-87a915966301",
                "agent": "antigravity",
                "time": "19:01",
                "title": "New Conversation For Fresh Ideas（新会话复盘、真数据采集与双引擎落地）",
            },
            {
                "session_id": "antigravity:734d12da-0b16-493b-9670-b83568594bc4",
                "agent": "antigravity",
                "time": "17:46",
                "title": "Super Agent Memory System Design（初版架构与 UI 讨论）",
            },
            {
                "session_id": "antigravity:f7253fc4-faf2-4fdb-97be-65b84355ac8a",
                "agent": "antigravity",
                "time": "01:22",
                "title": "SSH Laptop Agent Progress Review",
            },
        ],
        "model_used": "seed",
        "status": "draft",
    },


    # 2026-12-18：简明真实日记样本
    {
        "date": "2026-12-18",
        "title": "反重力账号网络链路调试与安全隔离配置",
        "narrative": (
            "今天凌晨主要围绕反重力（Antigravity）账号登录与网络环境安全展开，在 Hermes 中连续排查了历史反代账号记录，并为新购谷歌账号配置了 Clash 链式代理链路，完成连通性与登录测试。"
            "全天以基础设施环境准备为主，共产生 5 场会话，主要集中在 00:06–05:30 时段。"
        ),
        "decisions": [
            "反重力新号登录统一走 Clash 链式代理隔离网络出口，降低环境关联风险。",
        ],
        "findings": [
            "链式代理配置与账号登录测试已在 Hermes 侧跑通记录。",
        ],
        "open_loops": [
            "后续可将稳定的代理排查步骤沉淀成环境类习惯或排障脚本，避免重复折腾。",
        ],
        "user_notes": "",
        "citations": [
            {
                "session_id": "hermes:20261218_050431_f70c7e7c",
                "agent": "hermes",
                "time": "05:16",
                "title": "配置Clash链式代理登录反重力",
            },
        ],
        "model_used": "seed",
        "status": "draft",
    },


]


_HABITS = [
    {
        "id": "hab-zh-direct",
        "category": "communication",
        "title": "简体中文直给结论，不敷衍不吹嘘",
        "content": "一律使用简体中文回复；有依据才说，直接给结论，不确定就坦诚说明，禁止官话、鸡汤和自我表扬。",
        "strength": "must",
        "scope_agents": ["all"],
        "status": "candidate",
        "source": "seed",
        "locked": False,
    },
    {
        "id": "hab-plan-small-step",
        "category": "coding",
        "title": "先规划再动手，小步修改立刻实测",
        "content": "改代码前先理清改动范围与文件列表；小步推进，改完立刻本地构建与实测，不伪造未跑过的验收结果。",
        "strength": "must",
        "scope_agents": ["codex", "zcode", "dsh", "antigravity"],
        "status": "candidate",
        "source": "seed",
        "locked": False,
    },
    {
        "id": "hab-no-fake-acceptance",
        "category": "coding",
        "title": "验收必须凭真实运行证据",
        "content": "构建通过不等于成品交付；涉及界面或服务的改动必须贴真实命令输出、端口状态或真实浏览器截图验证。",
        "strength": "must",
        "scope_agents": ["all"],
        "status": "candidate",
        "source": "seed",
        "locked": False,
    },
    {
        "id": "hab-no-secrets-commit",
        "category": "security",
        "title": "严禁泄露与提交任何密钥凭据",
        "content": "绝不把 API Key、Token、密码、私钥写入代码或提交到 Git；采集日志入库前必须过 DLP 自动脱敏。",
        "strength": "must",
        "scope_agents": ["all"],
        "status": "candidate",
        "source": "seed",
        "locked": False,
    },
    {
        "id": "hab-destructive-confirm",
        "category": "security",
        "title": "破坏性操作执行前必须明确确认",
        "content": "删除重要文件、改写外部配置文件、数据库大范围写入或部署变更前，必须先说明影响并征得确认（写配置前保留备份）。",
        "strength": "must",
        "scope_agents": ["all"],
        "status": "candidate",
        "source": "seed",
        "locked": False,
    },
    {
        "id": "hab-win-env",
        "category": "environment",
        "title": "双机 Windows 环境与远端笔记本节点约定",
        "content": "主机与 24h 远端笔记本（SSH 别名 laptop / ZeroTier <REMOTE_HOST_IP>）均为 Windows PowerShell 5.1，不用 && 链式语法；夸克冷归档走 rclone，不把活跃 SQLite 放进虚拟网盘 Q:。",
        "strength": "prefer",
        "scope_agents": ["codex", "zcode", "dsh", "antigravity"],
        "status": "candidate",
        "source": "seed",
        "locked": False,
    },
    {
        "id": "hab-reuse-before-build",
        "category": "coding",
        "title": "造轮子前先调研并实测本机真实底牌",
        "content": "做复杂系统前先摸清本机已有数据/代码与业界成熟开源方案，实测验证后再决定复用还是自研，不闭门造车。",
        "strength": "prefer",
        "scope_agents": ["all"],
        "status": "candidate",
        "source": "ai_extracted",
        "source_session_id": "antigravity:734d12da-0b16-493b-9670-b83568594bc4",
        "source_note": "提炼自 12-19 对“还没研究过别人做过的东西、避免重复造轮子”的明确反馈",
        "locked": False,
    },
    # 待用户确认的 3 条候选习惯（来自今天真实对话纠偏）
    {
        "id": "hab-cand-no-fluff-ui",
        "category": "ui_taste",
        "title": "界面与文案直白去废话，拒绝矫情文艺腔",
        "content": "页面不要放自我介绍式副标题和大段解释废话；命名直接好懂（如“每日记忆/记忆日记”），拒绝“生命长卷”这类矫情包装和书本大纲感。",
        "strength": "must",
        "scope_agents": ["all"],
        "status": "candidate",
        "source": "ai_extracted",
        "source_session_id": "antigravity:c0cd6fb5-312e-4cd2-a34c-87a915966301",
        "source_note": "今天连续两次提出“去掉无意义的介绍废话”与“生命长卷名字不好听、不要像书的大纲目录”",
        "locked": False,
    },
    {
        "id": "hab-cand-data-first",
        "category": "coding",
        "title": "优先接通真实数据闭环，绝不长期堆砌假数据 UI",
        "content": "先用最小真实数据把核心链路跑通再迭代界面，不先写几千行假数据空壳页面。",
        "strength": "prefer",
        "scope_agents": ["codex", "zcode", "antigravity"],
        "status": "candidate",
        "source": "ai_extracted",
        "source_session_id": "antigravity:c0cd6fb5-312e-4cd2-a34c-87a915966301",
        "source_note": "提炼自 12-19 复盘空壳 UI 膨胀后的架构纠偏决策",
        "locked": False,
    },
    {
        "id": "hab-cand-dual-detail",
        "category": "ui_taste",
        "title": "总结既要提纯成完整叙事，也要保留可穿透的原始细节",
        "content": "拒绝敷衍的一句话概括；重要汇总采用有前因后果的日记/复盘体，同时保留一键跳回原始对话与工具细节的入口。",
        "strength": "prefer",
        "scope_agents": ["all"],
        "status": "candidate",
        "source": "ai_extracted",
        "source_session_id": "antigravity:c0cd6fb5-312e-4cd2-a34c-87a915966301",
        "source_note": "提炼自 12-19 对“不仅要原内容记录，还要类似日记的提纯总结，不要一句话概括”的需求",
        "locked": False,
    },
]


def repair_seed_metadata(conn: sqlite3.Connection) -> int:
    """Relabel only pristine legacy seeds. Leave edited rows alone."""
    before = conn.total_changes
    for j in _JOURNALS:
        conn.execute("""
            UPDATE journals SET model_used='seed', status='draft'
            WHERE date=? AND title=? AND narrative=? AND detailed_narrative=?
            AND model_used='gemini-neon-high' AND status='verified'
            AND user_notes='' AND created_at=updated_at
        """, (j["date"], j["title"], j["narrative"].strip(), j.get("detailed_narrative", "").strip()))
    for h in _HABITS:
        if h["source"] != "seed":
            continue
        conn.execute("""
            UPDATE habits SET source='seed'
            WHERE id=? AND title=? AND content=? AND category=? AND strength=?
            AND source='manual' AND status='active' AND version=1 AND created_at=updated_at
        """, (h["id"], h["title"], h["content"], h["category"], h["strength"]))
    return conn.total_changes - before


def seed_initial_data(db: CortexDB) -> dict[str, int]:
    """幂等初始化：仅当 journals / habits 为空时写入基于本机真实记录的首批内容。"""
    from .habits_sync import create_habit
    from .journals import upsert_journal

    j_cnt = db.conn.execute("SELECT COUNT(*) FROM journals").fetchone()[0]
    h_cnt = db.conn.execute("SELECT COUNT(*) FROM habits").fetchone()[0]
    created_journals = 0
    created_habits = 0

    if j_cnt == 0:
        for journal in _JOURNALS:
            upsert_journal(db, journal)
            created_journals += 1
    if h_cnt == 0:
        for h in _HABITS:
            create_habit(db, h)
            created_habits += 1

    return {"created_journals": created_journals, "created_habits": created_habits}


if __name__ == "__main__":
    from .db import CortexDB

    db_path = Path(__file__).resolve().parent.parent / "data" / "cortex.sqlite"
    db = CortexDB(db_path)
    res = seed_initial_data(db)
    db.close()
    print(res)
