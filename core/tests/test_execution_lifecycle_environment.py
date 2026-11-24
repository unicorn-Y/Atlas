from atlas.execution_lifecycle import dsh_compatible_child_env


def test_scrubs_inherited_secrets_and_stale_dsh_identity_but_keeps_ordinary_values():
    result = dsh_compatible_child_env({
        "PATH": "bin",
        "BRAVE_API_KEY": "parent-secret",
        "SERVICE_TOKEN": "parent-token",
        "LOGIN_PASSWORD": "parent-password",
        "DSH_SESSION_ID": "stale-session",
        "WORKSPACE": "project",
    }, platform_name="posix")

    assert result == {"PATH": "bin", "WORKSPACE": "project"}


def test_explicit_values_restore_required_environment_and_none_removes_inherited_value():
    result = dsh_compatible_child_env(
        {"PATH": "parent", "REMOVE_ME": "value", "OPENAI_API_KEY": "old"},
        {"PATH": "child", "REMOVE_ME": None, "OPENAI_API_KEY": "deliberate"},
        platform_name="posix",
    )

    assert result == {"PATH": "child", "OPENAI_API_KEY": "deliberate"}


def test_windows_explicit_override_is_case_insensitive():
    result = dsh_compatible_child_env(
        {"Path": "parent", "TEMP": "tmp"},
        {"PATH": "child", "temp": None},
        platform_name="win32",
    )

    assert result == {"PATH": "child"}


def test_posix_explicit_override_preserves_case_distinct_names():
    result = dsh_compatible_child_env(
        {"Path": "mixed", "PATH": "upper"},
        {"PATH": "child"},
        platform_name="posix",
    )

    assert result == {"Path": "mixed", "PATH": "child"}
