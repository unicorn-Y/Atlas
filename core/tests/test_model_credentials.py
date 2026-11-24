"""AtlasCredentialPool（C5 B2）——多密钥轮换池单元测试 + hermes 协议兼容测试。

注入内存假凭据库（FakeKeyringStore）与假时钟（FakeClock），不碰真实 keyring 与
真实 settings；密钥原文只存在于内存假库里，绝不落 settings/输出。
"""

from __future__ import annotations

import json

import pytest

from atlas.config import load_user_settings, save_user_settings
from atlas.models.credentials import (
    EXHAUSTED_TTL_401_SECONDS,
    EXHAUSTED_TTL_429_SECONDS,
    EXHAUSTED_TTL_SOLE_CREDENTIAL_SECONDS,
    AtlasCredentialPool,
)

PID = "deepseek"  # catalog id == hermes provider id，便于协议测试对齐


class FakeClock:
    """注入 AtlasCredentialPool(now=...) 的假时钟（epoch 秒）。"""

    def __init__(self, start: float = 1_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeKeyringStore:
    """内存假凭据库（接口同 atlas.telegram.KeyringCredentialStore）。"""

    def __init__(self) -> None:
        self._secrets: dict[str, str] = {}

    def get(self, key: str) -> str | None:
        return self._secrets.get(key)

    def set(self, key: str, value: str) -> None:
        self._secrets[key] = value

    def delete(self, key: str) -> None:
        self._secrets.pop(key, None)


class StubAgent:
    """按 hermes client_lifecycle.py:951 _swap_credential 实际读取的属性构造的 agent 替身。"""

    def __init__(
        self, pool: AtlasCredentialPool, *, api_key: str, provider: str,
        base_url: str, model: str | None,
    ) -> None:
        self._credential_pool = pool
        self._credential_pool_entry_id = None
        self.provider = provider
        self.model = model
        self.api_key = api_key
        self.base_url = base_url

    def _swap_credential(self, entry) -> bool:
        # 与 hermes _swap_credential 相同的属性读取与赋值（替身不重建 HTTP 客户端）。
        self.api_key = getattr(entry, "runtime_api_key", None) or getattr(entry, "access_token", "")
        base = getattr(entry, "runtime_base_url", None) or getattr(entry, "base_url", None)
        self.base_url = base or self.base_url
        self._credential_pool_entry_id = getattr(entry, "id", None)
        return True


@pytest.fixture
def isolated(tmp_path, monkeypatch) -> None:
    """settings 读写隔离到临时文件（credentials 模块经 atlas.config 读写）。"""
    from atlas import config

    monkeypatch.setattr(config, "USER_SETTINGS_PATH", tmp_path / "user-settings.json")


def make_pool(
    key_ids: list[str],
    *,
    pid: str = PID,
    clock: FakeClock | None = None,
    store: FakeKeyringStore | None = None,
) -> tuple[AtlasCredentialPool, FakeClock, FakeKeyringStore]:
    """预置 settings（含一个无关键验证合并写）+ 假凭据库原文，返回建好的池。"""
    clock = clock or FakeClock()
    store = store or FakeKeyringStore()
    doc: dict = {"custom_models": [{"id": "keep-me"}], "selected_model": "claude-opus-4"}
    providers = doc.setdefault("providers", {})
    providers[pid] = {
        "base_url": None,
        "keys": [
            {"id": key_id, "label": f"密钥{index + 1}", "added_at": "2026-10-02T00:00:00+00:00"}
            for index, key_id in enumerate(key_ids)
        ],
    }
    save_user_settings(doc)
    for key_id in key_ids:
        store.set(f"atlas.provider.{pid}.key.{key_id}", f"sk-secret-{key_id}")
    pool = AtlasCredentialPool(pid, store=store, now=clock)
    return pool, clock, store


def settings_key_row(pid: str, key_id: str) -> dict:
    keys = load_user_settings()["providers"][pid]["keys"]
    return next(row for row in keys if row["id"] == key_id)


def entry(pool: AtlasCredentialPool, key_id: str):
    return next(e for e in pool.entries() if e.id == key_id)


# ---------------------------------------------------------------------------
# ① 双 key：select → key1；429 → mark_exhausted_and_rotate 返回 key2 且 key1 进入冷却
# ---------------------------------------------------------------------------

def test_select_fill_first_and_429_rotation(isolated) -> None:
    pool, clock, _store = make_pool(["k1", "k2"])

    assert pool.provider == PID
    assert pool.has_credentials() and pool.has_available()
    first = pool.select()
    assert first is not None and first.id == "k1"
    assert first.runtime_api_key == "sk-secret-k1"
    assert first.request_count == 1
    assert settings_key_row(PID, "k1")["request_count"] == 1

    next_entry = pool.mark_exhausted_and_rotate(
        status_code=429, api_key_hint=first.runtime_api_key, credential_id=first.id,
        error_context={"message": "rate limited"},
    )
    assert next_entry is not None and next_entry.id == "k2"
    assert next_entry.runtime_api_key == "sk-secret-k2"
    assert next_entry.request_count == 1
    assert pool.current() is not None and pool.current().id == "k2"
    assert pool.peek().id == "k2"

    k1 = entry(pool, "k1")
    assert k1.last_status == "exhausted"
    assert k1.cooldown_until == clock() + EXHAUSTED_TTL_429_SECONDS
    assert k1.last_error is not None and "429" in k1.last_error

    row = settings_key_row(PID, "k1")
    assert row["last_status"] == "exhausted"
    assert row["cooldown_until"] == clock() + EXHAUSTED_TTL_429_SECONDS
    assert row["request_count"] == 1

    # 合并写：无关键完好；密钥原文永不落 settings
    doc = load_user_settings()
    assert doc["custom_models"] == [{"id": "keep-me"}]
    assert doc["selected_model"] == "claude-opus-4"
    assert "sk-secret-" not in json.dumps(doc)


# ---------------------------------------------------------------------------
# ② 冷却到期恢复（fake now 前进）+ next_available_at
# ---------------------------------------------------------------------------

def test_cooldown_expiry_recovery(isolated) -> None:
    pool, clock, _store = make_pool(["k1", "k2"])
    pool.select()
    assert pool.mark_exhausted_and_rotate(status_code=429, api_key_hint="sk-secret-k1").id == "k2"
    # 双 key 全部冷却 → 无可用；next_available_at 给出最早恢复时刻
    assert pool.mark_exhausted_and_rotate(status_code=429, api_key_hint="sk-secret-k2") is None
    assert not pool.has_available()
    assert pool.next_available_at() == pytest.approx(clock() + EXHAUSTED_TTL_429_SECONDS)

    clock.advance(2 * 3600)
    assert pool.has_available()
    assert pool.next_available_at() is None
    recovered = pool.select()
    assert recovered is not None and recovered.id == "k1"
    assert recovered.last_status == "ok"
    assert recovered.cooldown_until is None
    assert recovered.runtime_api_key == "sk-secret-k1"
    row = settings_key_row(PID, "k1")
    assert row["last_status"] == "ok"
    assert "cooldown_until" not in row and "last_error" not in row


# ---------------------------------------------------------------------------
# ③ 现网协议：AtlasKernel 401 凭据池轮换（原 hermes agent 恢复函数已删除）
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_atlas_kernel_credential_pool_swaps_key_on_401(
    isolated, tmp_path, monkeypatch,
) -> None:
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from atlas.agent import AgentOrchestrator
    from atlas.config import AtlasConfig
    from atlas.memory import MemoryStore
    from atlas.models.router import ModelRouter
    from atlas.tools.local_execution import LocalExecutionRuntime
    from tests.fakes.fake_llm_provider import Error, FakeLLMServer, Text, write_atlas_home

    pool, clock, _store = make_pool(["k1", "k2"])
    with FakeLLMServer(
        [Error(401, "credential rejected"), Text("rotated answer")],
        api_key=["sk-secret-k1", "sk-secret-k2"],
    ) as fake:
        data_root = tmp_path / "atlas-data"
        monkeypatch.setenv("ATLAS_DATA_DIR", str(data_root))
        monkeypatch.setattr("atlas.config.DATA_ROOT", data_root)
        monkeypatch.setattr("atlas.config._config", AtlasConfig({
            "tools": {"servers": {}, "auto_start": []},
            "agent": {"verify_before_stop": False},
            "memory": {"db_path": str(tmp_path / "store.db")},
        }))
        home = data_root / "engine"
        write_atlas_home(home, fake.base_url)
        monkeypatch.setenv("HERMES_HOME", str(home))

        models = SimpleNamespace(
            current_model="parent-model",
            current_litellm_model="deepseek/deepseek-chat",
            gateway_base_url=fake.base_url,
            _api_key="sk-secret-k1",
            list_models=lambda: [{
                "id": "parent-model", "provider": PID, "atlas_provider": PID,
                "litellm_model": "deepseek/deepseek-chat", "native_model": "deepseek-chat",
                "max_output_tokens": 256, "context_window": 128000,
            }],
        )
        models._find_model = lambda model_id: next(
            (item for item in models.list_models() if item.get("id") == model_id), None,
        )
        models.output_tokens_for_model = lambda model, requested, default=None: (
            requested or default or 256
        )
        models.provider_config = lambda _pid: {
            "base_url": fake.base_url, "keys": [{"id": "k1"}, {"id": "k2"}],
        }
        models.resolve_api_key = lambda _pid: "sk-secret-k1"
        models.credential_pool = lambda _pid: pool
        models.get_api_mode_override = lambda _pid: None
        models.get_api_mode_probe = lambda _pid: None
        models.set_api_mode_probe = lambda *_args: None
        models.model_router = ModelRouter(models)

        memory = MemoryStore(db_path=tmp_path / "memory.sqlite3")
        await memory.init()
        mcp = MagicMock()
        mcp.get_tools_for_llm.return_value = []
        mcp.list_tools.return_value = []
        mcp.tool_count = 0
        local = LocalExecutionRuntime()
        agent = AgentOrchestrator(models, memory, mcp_client=mcp, local_execution=local)
        try:
            events = [event async for event in agent.run(
                "answer after credential rotation", "credential-session",
                model="parent-model", workspace=str(tmp_path),
            )]
        finally:
            await local.shutdown()
            await memory.close()

        auths = [
            request["auth"] for request in fake.requests if request["kind"] == "main"
        ]
        assert auths == ["Bearer sk-secret-k1", "Bearer sk-secret-k2"]
        chunks = "".join(
            str(event.get("content") or "") for event in events if event.get("type") == "chunk"
        )
        assert chunks == "rotated answer"
        assert any(event.get("type") == "done" for event in events)
        k1 = entry(pool, "k1")
        assert k1.last_status == "exhausted"
        assert k1.cooldown_until == clock() + EXHAUSTED_TTL_401_SECONDS


# ---------------------------------------------------------------------------
# ④ 模型级冷却只影响该 model
# ---------------------------------------------------------------------------

def test_model_scoped_cooldown_only_affects_that_model(isolated) -> None:
    pool, clock, _store = make_pool(["k1", "k2"], pid="anthropic")
    assert pool.provider == "anthropic"
    pool.select()

    next_entry = pool.mark_exhausted_and_rotate(
        status_code=429, api_key_hint="sk-secret-k1",
        model="claude-opus-4", error_context={"message": "rate limited"},
    )
    assert next_entry is not None and next_entry.id == "k2"

    k1 = entry(pool, "k1")
    assert k1.cooldown_until is None and k1.last_status is None  # 凭据级状态未动
    assert set(k1.model_cooldowns) == {"claude-opus-4"}
    assert k1.model_cooldowns["claude-opus-4"] == clock() + EXHAUSTED_TTL_429_SECONDS
    persisted_cooldown = settings_key_row("anthropic", "k1")["model_cooldowns"]["claude-opus-4"]
    assert persisted_cooldown == clock() + EXHAUSTED_TTL_429_SECONDS

    # 只影响该 model：兄弟模型照常用 k1，该模型只能换 k2
    assert pool.has_available(model="claude-sonnet-4")
    assert pool.next_available_at(model="claude-sonnet-4") is None
    assert pool.select(model="claude-sonnet-4").id == "k1"
    assert pool.has_available(model="claude-opus-4")
    assert pool.select(model="claude-opus-4").id == "k2"
    # 不指定 model 的保守查询被任何活跃模型冷却阻塞（hermes 语义），k2 仍可用
    assert pool.has_available()


# ---------------------------------------------------------------------------
# ⑤ 401/403 → 5min；billing → 1h；唯一 key 非 billing → 60s
# ---------------------------------------------------------------------------

def test_401_403_short_and_billing_full_hour(isolated) -> None:
    pool, clock, _store = make_pool(["k1", "k2", "k3"])
    pool.select()

    assert pool.mark_exhausted_and_rotate(status_code=401, api_key_hint="sk-secret-k1").id == "k2"
    assert entry(pool, "k1").cooldown_until == clock() + EXHAUSTED_TTL_401_SECONDS

    assert pool.mark_exhausted_and_rotate(status_code=403, api_key_hint="sk-secret-k2").id == "k3"
    assert entry(pool, "k2").cooldown_until == clock() + EXHAUSTED_TTL_401_SECONDS

    assert pool.mark_exhausted_and_rotate(
        status_code=403, failure_reason="billing", api_key_hint="sk-secret-k3",
    ) is None  # 三个 key 全部冷却
    assert entry(pool, "k3").cooldown_until == clock() + EXHAUSTED_TTL_429_SECONDS


def test_sole_key_short_cooldown_unless_billing(isolated) -> None:
    pool, clock, _store = make_pool(["k1"])
    pool.select()
    # 唯一 key 非 billing：60s 短冷却，无处可换返回 None
    assert pool.mark_exhausted_and_rotate(status_code=429, api_key_hint="sk-secret-k1") is None
    assert entry(pool, "k1").cooldown_until == clock() + EXHAUSTED_TTL_SOLE_CREDENTIAL_SECONDS
    assert not pool.has_available()

    clock.advance(EXHAUSTED_TTL_SOLE_CREDENTIAL_SECONDS + 1)
    assert pool.has_available()
    assert pool.select().id == "k1"

    # billing（402 / failure_reason="billing"）不吃 60s 短冷却，整段 bench
    assert pool.mark_exhausted_and_rotate(
        status_code=429, failure_reason="billing", api_key_hint="sk-secret-k1",
    ) is None
    assert entry(pool, "k1").cooldown_until == clock() + EXHAUSTED_TTL_429_SECONDS


# ---------------------------------------------------------------------------
# 上游 reset 时刻优先于默认 TTL
# ---------------------------------------------------------------------------

def test_upstream_reset_at_and_retry_after_win(isolated) -> None:
    pool, clock, _store = make_pool(["k1", "k2"])
    pool.select()

    assert pool.mark_exhausted_and_rotate(
        status_code=429, api_key_hint="sk-secret-k1", error_context={"reset_at": clock() + 120},
    ).id == "k2"
    assert entry(pool, "k1").cooldown_until == clock() + 120

    assert pool.mark_exhausted_and_rotate(
        status_code=429, api_key_hint="sk-secret-k2",
        error_context={"message": "Please retry after 90 seconds"},
    ) is None
    assert entry(pool, "k2").cooldown_until == clock() + 90
