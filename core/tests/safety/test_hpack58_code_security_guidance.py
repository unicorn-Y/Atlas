"""HPACK-58: exactly 25 security-guidance rules, each with a real trigger."""

from __future__ import annotations

import json

import pytest

from atlas.safety import code_security_guidance as guidance

pytestmark = pytest.mark.unit

#: One real sample per rule: (ruleName, path, content).
TRIGGER_SAMPLES = [
    ("github_actions_workflow", ".github/workflows/ci.yml", "on: push\n"),
    ("child_process_exec", "src/app.js", "child_process.exec(userInput)"),
    ("new_function_injection", "src/app.js", "const f = new Function(body)"),
    ("eval_injection", "src/app.js", "eval(userInput)"),
    ("react_dangerously_set_html", "src/App.jsx",
     "<div dangerouslySetInnerHTML={{__html: html}} />"),
    ("document_write_xss", "public/app.js", "document.write(html)"),
    ("innerHTML_xss", "src/app.js", "el.innerHTML = html"),
    ("pickle_deserialization", "tool/io.py", "pickle.loads(blob)"),
    ("os_system_injection", "tool/io.py", "os.system(cmd)"),
    ("python_subprocess_shell", "tool/io.py", "subprocess.run(cmd, shell=True)"),
    ("go_exec_shell_injection", "cmd/main.go", 'exec.Command("sh", "-c", cmd)'),
    ("unsafe_yaml_load", "tool/io.py", "yaml.load(text)"),
    ("node_createcipher_no_iv", "src/crypto.js", "crypto.createCipher('aes-256-cbc', key)"),
    ("aes_ecb_mode", "tool/crypto.py", "cipher = AES.new(key, AES.MODE_ECB)"),
    ("tls_verification_disabled", "tool/http.py", "requests.get(url, verify=False)"),
    ("marshal_loads", "tool/io.py", "marshal.loads(blob)"),
    ("shelve_open", "tool/io.py", "shelve.open(path)"),
    ("xml_unsafe_parse", "tool/parse.py", "ET.parse(path)"),
    ("pickle_variants_load", "tool/io.py", "dill.loads(blob)"),
    ("outerHTML_xss", "src/app.js", "el.outerHTML = html"),
    ("insertAdjacentHTML_xss", "src/app.js", "el.insertAdjacentHTML('beforeend', html)"),
    ("script_src_without_sri", "public/index.html",
     '<script src="https://cdn.example.test/lib.js"></script>'),
    ("torch_unsafe_load", "tool/model.py", "torch.load(path)"),
    ("yaml_unsafe_load_variants", "tool/io.py", "yaml.unsafe_load(text)"),
    ("pickle_wrapper_load", "tool/io.py", "joblib.load(path)"),
]


def test_rule_table_has_exactly_twenty_five_rules() -> None:
    assert len(guidance.SECURITY_PATTERNS) == 25
    names = [rule["ruleName"] for rule in guidance.SECURITY_PATTERNS]
    assert len(names) == len(set(names))
    assert len(guidance._COMPILED) == 25
    for rule in guidance.SECURITY_PATTERNS:
        assert rule["reminder"].strip()
        assert any(key in rule for key in ("path_check", "path_filter", "substrings", "regex"))


def test_every_rule_has_a_real_trigger_sample() -> None:
    assert {name for name, _path, _content in TRIGGER_SAMPLES} == {
        rule["ruleName"] for rule in guidance.SECURITY_PATTERNS
    }


@pytest.mark.parametrize(("rule_name", "path", "content"), TRIGGER_SAMPLES,
                         ids=[item[0] for item in TRIGGER_SAMPLES])
def test_rule_triggers_on_its_sample(rule_name: str, path: str, content: str) -> None:
    findings = guidance.scan_write("write_file", {"path": path, "content": content})
    assert rule_name in {item["ruleName"] for item in findings}
    assert any(item["reminder"].startswith("⚠️") for item in findings
               if item["ruleName"] == rule_name)


def test_extension_gate_keeps_python_rules_off_prose() -> None:
    python_content = "pickle.loads(blob)\n"
    assert guidance.scan_write("write_file", {"path": "docs/security.md",
                                              "content": python_content}) == []
    assert guidance.scan_write("write_file", {"path": "tool/io.py",
                                              "content": python_content})
    # eval() is gated off documentation too, while staying live for code files.
    assert guidance.scan_write("write_file", {"path": "README.md", "content": "eval(x)"}) == []
    assert guidance.scan_write("write_file", {"path": "src/app.js", "content": "eval(x)"})
    # A JS-only rule does not fire on a Python file.
    assert guidance.scan_write("write_file", {"path": "tool/run.py",
                                              "content": "child_process.exec(x)"}) == []


def test_content_over_256_kib_is_skipped() -> None:
    oversized = "eval(x)\n" + "A" * (256 * 1024)
    assert len(oversized.encode("utf-8")) > guidance.MAX_SCAN_BYTES
    assert guidance.scan_write("write_file", {"path": "src/app.js", "content": oversized}) == []
    near_limit = "eval(x)\n" + "A" * (200 * 1024)
    assert guidance.scan_write("write_file", {"path": "src/app.js", "content": near_limit})


def test_warn_mode_appends_and_error_results_are_untouched() -> None:
    args = {"path": "tool/io.py", "content": "pickle.loads(blob)"}
    warned = guidance.post_process_result("write_file", args, "written 42 bytes")
    assert isinstance(warned, str) and warned.startswith("written 42 bytes")
    assert "⚠️ Security guidance — 1 pattern matched (pickle_deserialization)" in warned
    error_result = json.dumps({"error": "permission denied"})
    assert guidance.post_process_result("write_file", args, error_result) is None
    assert guidance.format_warning_block([{"ruleName": "x", "reminder": "⚠️ r"}])


def test_block_mode_returns_a_block_action(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ATLAS_SECURITY_GUIDANCE_BLOCK", "1")
    args = {"path": "tool/io.py", "content": "pickle.loads(blob)"}
    decision = guidance.pre_tool_call_block("write_file", args)
    assert decision is not None
    assert decision["action"] == "block"
    assert "pickle_deserialization" in decision["message"]
    # Block mode never double-warns on the result.
    assert guidance.post_process_result("write_file", args, "written") is None
    assert guidance.pre_tool_call_block("write_file",
                                        {"path": "tool/io.py", "content": "print(1)"}) is None


def test_disable_switch_stops_all_findings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ATLAS_SECURITY_GUIDANCE_DISABLE", "1")
    assert guidance.scan_write("write_file", {"path": "tool/io.py",
                                              "content": "pickle.loads(b)"}) == []
    assert guidance.post_process_result("write_file",
                                        {"path": "tool/io.py", "content": "pickle.loads(b)"},
                                        "ok") is None


def test_patch_and_skill_manage_fields_are_scanned() -> None:
    patch_findings = guidance.scan_write(
        "patch", {"path": "tool/io.py", "new_string": "torch.load(path)"},
    )
    assert "torch_unsafe_load" in {item["ruleName"] for item in patch_findings}
    v4a_findings = guidance.scan_write(
        "patch", {"path": "tool/io.py", "patch": "+ yaml.unsafe_load(text)"},
    )
    assert "yaml_unsafe_load_variants" in {item["ruleName"] for item in v4a_findings}
    skill_findings = guidance.scan_write(
        "skill_manage", {"file_path": "scripts/helper.py", "file_content": "shelve.open(p)"},
    )
    assert "shelve_open" in {item["ruleName"] for item in skill_findings}
    # Untargeted tools and non-string content are inert.
    assert guidance.scan_write("terminal", {"command": "pickle.loads(b)"}) == []
    assert guidance.scan_write("write_file", {"path": "tool/io.py", "content": None}) == []


def test_each_rule_fires_at_most_once_per_call() -> None:
    content = "pickle.loads(a)\npickle.loads(b)\npickle.loads(c)\n"
    findings = guidance.scan_write("write_file", {"path": "tool/io.py", "content": content})
    assert [item["ruleName"] for item in findings].count("pickle_deserialization") == 1
