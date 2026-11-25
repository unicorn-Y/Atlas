"""会话可携带性、提示词暂存与对话回退。

本包只包含会话侧的功能面：

* :mod:`atlas.sessions.portability_io` — 外部 JSONL 导入、HTML/Markdown 导出、会话回顾
* :mod:`atlas.sessions.prompt_stash` — 跨进程持久化的提示词暂存夹
* :mod:`atlas.sessions.backtrack` — 用户轮次回退与交接会话

导入本包不会读写磁盘、不会启动后台任务；所有副作用都发生在具体调用里。
"""

from __future__ import annotations

__all__: list[str] = []
