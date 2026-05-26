from hermes_cli.tools_config import _get_platform_tools


def test_discord_exposes_memory_when_memory_config_enabled():
    config = {
        "platform_toolsets": {"discord": ["web"]},
        "memory": {"memory_enabled": True, "user_profile_enabled": True},
        "agent": {"disabled_toolsets": []},
    }

    assert "memory" in _get_platform_tools(config, "discord")


def test_discord_memory_exposure_respects_global_disable():
    config = {
        "platform_toolsets": {"discord": ["web"]},
        "memory": {"memory_enabled": True, "user_profile_enabled": True},
        "agent": {"disabled_toolsets": ["memory"]},
    }

    assert "memory" not in _get_platform_tools(config, "discord")


def test_discord_does_not_force_memory_when_both_builtin_stores_disabled():
    config = {
        "platform_toolsets": {"discord": ["web"]},
        "memory": {"memory_enabled": False, "user_profile_enabled": False},
        "agent": {"disabled_toolsets": []},
    }

    assert "memory" not in _get_platform_tools(config, "discord")
