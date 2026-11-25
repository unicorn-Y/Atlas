"""HPACK-60 config guard tests: key-level intent diff, segment locks, R7, secrets, real file CAS."""

from __future__ import annotations

import json

import pytest

from atlas import config_guards as cg


@pytest.mark.unit
def test_intent_diff_reapplies_on_changed_base_without_replaying_document():
    base = {"a": 1, "b": {"c": 2}}
    document = {"a": 1, "b": {"c": 3, "d": 4}}
    intent = cg.intent_diff(base, document)
    assert intent.sets == {("b", "c"): 3, ("b", "d"): 4}
    assert intent.unsets == ()
    # 另一个写入方在此期间改了 a 和 b.e：只重放 intent，它们必须保留。
    fresh = {"a": 9, "b": {"c": 2, "e": 5}}
    assert cg.apply_intent(fresh, intent) == {"a": 9, "b": {"c": 3, "e": 5, "d": 4}}


@pytest.mark.unit
def test_intent_expands_mapping_written_into_previously_scalar_key():
    base = {"terminal": "inherit"}
    document = {"terminal": {"timeout": 30}}
    intent = cg.intent_diff(base, document)
    assert intent.sets == {("terminal", "timeout"): 30}
    # 重试期间别的写入方补了 terminal.persistent：不能被套掉。
    fresh = {"terminal": {"persistent": True}}
    assert cg.apply_intent(fresh, intent) == {"terminal": {"persistent": True, "timeout": 30}}


@pytest.mark.unit
def test_intent_unsets_then_sets_and_replaces_list_whole():
    base = {"keep": {"x": 1, "y": 2}, "tags": ["a", "b"], "gone": {"deep": 1}}
    document = {"keep": {"x": 1}, "tags": ["c"]}
    intent = cg.intent_diff(base, document)
    assert intent.sets == {("tags",): ["c"]}
    assert set(intent.unsets) == {("keep", "y"), ("gone",)}
    assert cg.apply_intent({"keep": {"x": 7, "y": 8}}, intent) == {
        "keep": {"x": 7}, "tags": ["c"],
    }


@pytest.mark.unit
def test_lock_coverage_is_segment_wise_not_string_prefix():
    locks = [(("a", "b"), "admin")]
    # a.b 不覆盖 ab（字符串前缀会误伤）。
    cg.check_write(cg.intent_diff({}, {"ab": 1}), locks)
    # 也不覆盖 a.bc。
    cg.check_write(cg.intent_diff({}, {"a": {"bc": 1}}), locks)
    with pytest.raises(cg.ConfigLockError) as excinfo:
        cg.check_write(cg.intent_diff({}, {"a": {"b": 1}}), locks)
    assert excinfo.value.lock == ("a", "b")
    assert excinfo.value.level == "admin"
    with pytest.raises(cg.ConfigLockError):
        cg.check_write(cg.intent_diff({"a": {"b": 1}}, {}), locks)  # unset


@pytest.mark.unit
def test_r7_non_object_at_strict_ancestor_of_lock_is_rejected():
    locks = [(("model", "api_key"), "owner")]
    # 在锁的严格祖先前写标量会经深层合并替换整个锁子树。
    with pytest.raises(cg.ConfigLockError):
        cg.check_write(cg.intent_diff({}, {"model": "off"}), locks)
    # 写映射是合并，不是替换：允许。
    cg.check_write(cg.intent_diff({}, {"model": {"other": 1}}), locks)
    # 同层别的键也允许。
    cg.check_write(cg.intent_diff({}, {"model_extra": 1}), locks)


@pytest.mark.unit
def test_secret_literal_policy_allows_env_templates_only():
    bad = {"providers": {"acme": {"api_key": "sk-live-123"}}}
    with pytest.raises(cg.ConfigSecretError):
        cg.enforce_secret_literal_policy(bad)
    assert cg.secret_violations(bad) == [(("providers", "acme", "api_key"), "plaintext")]

    for key in ("api_key", "token", "password", "secret", "client_secret", "access_token"):
        good = {"providers": {"acme": {key: "${ACME_KEY}"}}}
        assert cg.secret_violations(good) == []
    # 中间段是 secret 形状时也按 secret 处理。
    assert cg.secret_violations({"token": {"value": "abc"}}) == [
        (("token", "value"), "plaintext"),
    ]
    # 非字符串同样拒绝。
    assert cg.secret_violations({"password": 123}) == [(("password",), "non_string")]
    # 非 secret 形状的计数键不受影响。
    assert cg.secret_violations({"limits": {"max_tokens": 4096}}) == []
    assert cg.secret_violations({"model": {"token_budget": 100}}) == []


@pytest.mark.unit
def test_path_and_document_limits():
    with pytest.raises(cg.ConfigPathError):
        cg.validate_document({"x" * (cg.MAX_SEGMENT_BYTES + 1): 1})
    with pytest.raises(cg.ConfigPathError):
        cg.decode_path(".".join(["s"] * (cg.MAX_SEGMENTS + 1)))
    with pytest.raises(cg.ConfigPathError):
        cg.decode_path("bad\x01segment")
    with pytest.raises(cg.ConfigPathError):
        cg.decode_path("__proto__")
    with pytest.raises(cg.ConfigPathError):
        cg.decode_path("a..b")
    assert cg.covers(("a", "b"), ("a", "b", "c"))
    assert not cg.covers(("a", "b"), ("ab",))


@pytest.mark.unit
def test_guarded_write_real_file_cas_retries_intent_with_two_writers(tmp_path):
    path = tmp_path / "user-settings.json"
    path.write_text(json.dumps({"a": 1, "b": 1}), encoding="utf-8")
    real_read, real_write = cg.file_cas(path)
    state = {"racing": True}

    def racing_read():
        """模拟冲突：把本写入方的读到的过期版本交出去，另一个写入方在读写之间落盘。"""
        stale_document, stale_version = real_read()
        if state["racing"]:
            state["racing"] = False
            cg.guarded_write(
                path, {"a": 1, "b": 2}, base_document=stale_document,
                read=real_read, write=real_write,
            )
        return stale_document, stale_version

    # 调用方只改 a，且手里是旧文档 {a:1,b:1}；冲突后只重放 intent，b=2 必须保留。
    report = cg.guarded_write(
        path, {"a": 2, "b": 1}, base_document={"a": 1, "b": 1},
        read=racing_read, write=real_write,
    )
    assert report.attempts == 2
    assert report.intent.sets == {("a",): 2}
    assert json.loads(path.read_text(encoding="utf-8")) == {"a": 2, "b": 2}


@pytest.mark.unit
def test_guarded_write_rejects_locked_and_secret_writes_without_touching_file(tmp_path):
    path = tmp_path / "user-settings.json"
    original = {"model": {"name": "x"}, "providers": {"acme": {"api_key": "${ACME_KEY}"}}}
    path.write_text(json.dumps(original), encoding="utf-8")

    with pytest.raises(cg.ConfigLockError):
        cg.guarded_write(
            path, {"model": "off"}, locks=[(("model", "name"), "admin")],
            base_document=original,
        )
    with pytest.raises(cg.ConfigSecretError):
        cg.guarded_write(
            path, {"providers": {"acme": {"api_key": "sk-plain"}}}, base_document=original,
        )
    assert json.loads(path.read_text(encoding="utf-8")) == original


@pytest.mark.unit
def test_guarded_write_busy_lock_is_fail_closed(tmp_path):
    path = tmp_path / "user-settings.json"
    path.write_text(json.dumps({"a": 1}), encoding="utf-8")
    busy = path.with_name(f".{path.name}.guard.lock")
    busy.write_text("held", encoding="utf-8")
    with pytest.raises(cg.ConfigWriteBusyError):
        cg.guarded_write(path, {"a": 2}, base_document={"a": 1})
    assert json.loads(path.read_text(encoding="utf-8")) == {"a": 1}
    busy.unlink()
    assert cg.guarded_write(path, {"a": 2}, base_document={"a": 1}).attempts == 1
