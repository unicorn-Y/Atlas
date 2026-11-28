# Atlas 同步记录

来源：台式机 `D:\Atlas`（branch `wave3`，HEAD `955580a5`）
- commit: `955580a5 chore: land wave3 working tree — sandbox policy, parity tooling and receipts`
- 同步内容：**工作区实际文件**（含 123 个已修改未提交文件 + 有价值的新增文件），排除 `.tmp-*` 测试产物、`artifacts/`、`node_modules`、`.venv`
- 文件数：3,874
- 时间：2026-11-22

## 密钥（已同步，勿外传）
- `config/atlas.toml` — 模型 gateway、`[[models.custom]]` 的 api_key、`[web.keys] bocha`
- `data/config/atlas.toml` — 另一份配置（7,597 字节）

## 未同步（需本机重建）
- `core/.venv`、`service/.venv` — Python 虚拟环境
- `frontend/node_modules`、`node_modules` — Node 依赖
- `.tmp-*`、`artifacts/` — 测试产物，无价值

## 重建依赖
```powershell
cd C:\Users\youdu\Atlas
py -3.14 -m venv core/.venv
core/.venv/Scripts/python.exe core/scripts/setup_hermes.py
core/.venv/Scripts/python.exe -m pip install -e core
cd frontend; npm install
```

## 启动
```powershell
cd C:\Users\youdu\Atlas
node scripts/atlas-update.mjs --launch-only
```
