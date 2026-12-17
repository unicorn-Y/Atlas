# Atlas 应用操控研究：Gemini 接班

## 目标
继续收集常用软件已有的接入方式和开源实现，供后续 Agent 原生吸收到 Atlas。研究阶段不改业务源码、不开发一软件一插件、不把搜索结果当实机覆盖。收集和详细源码分析分开，先把来源、能力边界和原始证据留全。

## 起点
- [既有研究目录](https://github.com/unicorn-Y/Atlas/tree/main/docs/research/app-control/2026-12-17)。第 1–8 批按既有研究目录衔接，不从头重搜。
- 验证过第 8 批总账实际有 816 行：288 项 `PRIOR_SOURCE` + 125 项 `NEW_DIRECT_SOURCE` = 413 / 816；P0 为 236 + 12 = 248 / 258。还剩 403 项没有直接来源，其中 10 项 P0（2 项已搜未找到、2 项仅相邻证据、6 项仅线索）。不是实机可控率。
- 第 9 批只提交了两个阶段文件，已从仓库回读，不算第 9 批完成。先合并去重，尤其 DataGrip 同一个软件的两条证据，不把这些增量直接加到旧覆盖数字。

- [batch-08-coverage-queue.tsv](https://github.com/unicorn-Y/Atlas/blob/main/docs/research/app-control/2026-12-17/batch-08-coverage-queue.tsv) · Git blob `ec0c4e40270bb4581021e28374cb5016a3e27d27`
- [batch-09-partial-devtools.tsv](https://github.com/unicorn-Y/Atlas/blob/main/docs/research/app-control/2026-12-17/batch-09-partial-devtools.tsv) · Git blob `80abf27362a80c1c6f4bf9e4bd7cae81b57f3cfd`
- [batch-09-partial-devtools-02.tsv](https://github.com/unicorn-Y/Atlas/blob/main/docs/research/app-control/2026-12-17/batch-09-partial-devtools-02.tsv) · Git blob `2468873691c52d396e8517a6cfb92e2096465f28`

## 下一轮怎么做
1. 先复核仓库最新目录和第 9 批是否有新提交；以软件 ID 比对最新档案，补 10 项优先未覆盖，再从其余未覆盖继续。
2. 按批收集：软件 ID、版本/端、方法、官方或源码链接、读写能力、后台条件、已有证据和许可证线索；把直接证据、相邻证据和线索分开，别把一种方法的多个封装当成新能力。
3. 对本批源文件去重、回读验证、报新增和剩余。深入评估与 Atlas 原生实现留给后续 Agent。只研究合法授权用法，不操作真实账号、不试图规避安全控制或批量发布。

## 会话原文

1. [大模型社交自动化原理](01-social-automation-transcript.md)
2. [接班研究进度](02-research-continuation-transcript.md)
3. [原始文字数据（JSON）](transcripts.raw.json)

两段合计 36 条记录，其中 35 条有可读文字。原文不是技术推荐清单；其中尚未验证的能力要以官方文档、固定源码和实测为准。图片组及部分富组件不在导出内，第二段最后一条助手记录无正文。
