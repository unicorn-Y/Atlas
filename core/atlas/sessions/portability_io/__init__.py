"""会话可携带性：外部 JSONL 导入、HTML/Markdown 导出、会话回顾。

公共入口：

* :func:`atlas.sessions.portability_io.foreign.import_session_into_atlas`
* :func:`atlas.sessions.portability_io.export_html.export_session_html`
* :func:`atlas.sessions.portability_io.export_md.export_session_markdown`
* :func:`atlas.sessions.portability_io.recap.build_recap`

所有导出在写入前都经过 ``redact_for_egress``；导入只读取外部文件，绝不修改来源。
"""

from __future__ import annotations

__all__: list[str] = []
