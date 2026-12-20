# 脱敏、边界与发布检查
审计范围是精确基线之后新增的差异，不把基线已含的历史内容冒称为本轮已清洗。交付包仅包含一个以该基线为前提的本地增量提交，不包含新的私有配置、运行数据库、登录态、日志库或用户的实时记录。

- 显式路径围栏和 Git 暂存清单；排除 data/、SQLite、配置/凭据文件、构建目录与缓存。只核对新增/变更行和新增提交元数据，不修改历史。
- 人工复查涉及 credential/token/cookie 的匹配位置。仅存环境变量名称、拒绝逻辑及合成测试；测试中出现的 synthetic/example 等不是用户凭据。文档只保留脱敏命令、摘要或合成 fixture 的可复现片段。
- 渲染层不执行文章 HTML 或 JS，不开放任意脚本、私有账号 Cookie、第三方网站登录拦截。服务端 URL 走公开目标限制；错误和写入后的源配置不回传自由文本 URL/查询字段。测试确认伪造跨站来源被拒绝。
- 主任务未调用真实社交账号、住宅代理、运行中的 Atlas/Cortex 或原始个人资料。Cortex 写入仅在合成临时数据库的显式点击路径测试；真实的 Claude/OpenAI 等后端模型不在该测试链路。
- 本地候选作者与提交者使用精确基线已公开的 GitHub noreply 身份；不在文件中放任何私有邮箱。远端发布前复核提交作者、父 SHA、目标分支、工作区状态与清单；没有可保证身份的传输就不推送。
- 清单自指规则：manifest 自行那一行按 64 个 0 规范化后计算 SHA-256，其他条目是实际 Git blob 原始字节的普通 SHA-256；整份 manifest 的真实性由提交树与独立包校验保证。

本次候选的基线到最终提交差异扫描输出：

```text
key_material 0
private_path 0
private_contact 0
token_or_cookie_literal 0
real_ip_literal 0
scoped paths 39 deliverables 5 manifest check OK
```
