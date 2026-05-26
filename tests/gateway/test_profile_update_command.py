import pytest

from gateway.config import Platform
from gateway.platforms.base import MessageEvent, MessageType
from gateway.run import GatewayRunner
from gateway.session import SessionSource


def _event(text: str, *, chat_id: str, user_id: str = "user-1") -> MessageEvent:
    return MessageEvent(
        text=text,
        message_type=MessageType.COMMAND,
        source=SessionSource(
            platform=Platform.DISCORD,
            chat_id=chat_id,
            chat_type="group",
            user_id=user_id,
            user_name="Tester",
        ),
    )


@pytest.mark.asyncio
async def test_profile_status_is_limited_to_control_channel(tmp_path, monkeypatch):
    from cron import profile_update

    runner = GatewayRunner.__new__(GatewayRunner)
    cfg = profile_update.ProfileUpdateConfig(
        control_channel_id="1504020211194662994",
        output_dir=tmp_path / "weekly-profile-update",
    )
    monkeypatch.setattr(profile_update, "get_profile_update_config", lambda: cfg)

    result = await runner._handle_profile_command(
        _event("/profile status", chat_id="wrong-channel")
    )

    assert "restricted" in result
    assert cfg.control_channel_id in result


@pytest.mark.asyncio
async def test_profile_approval_requires_allowlisted_user(tmp_path, monkeypatch):
    from cron import profile_update

    runner = GatewayRunner.__new__(GatewayRunner)
    cfg = profile_update.ProfileUpdateConfig(
        control_channel_id="1504020211194662994",
        discord_allowed_user_ids=("allowed-user",),
        output_dir=tmp_path / "weekly-profile-update",
    )
    monkeypatch.setattr(profile_update, "get_profile_update_config", lambda: cfg)

    result = await runner._handle_profile_command(
        _event(
            "/profile approve draft",
            chat_id="1504020211194662994",
            user_id="other-user",
        )
    )

    assert "not allowed" in result
    assert not (cfg.output_dir / "00_state.yaml").exists()


@pytest.mark.asyncio
async def test_profile_status_does_not_require_allowlisted_user(tmp_path, monkeypatch):
    from cron import profile_update

    runner = GatewayRunner.__new__(GatewayRunner)
    cfg = profile_update.ProfileUpdateConfig(
        control_channel_id="1504020211194662994",
        discord_allowed_user_ids=("allowed-user",),
        output_dir=tmp_path / "weekly-profile-update",
    )
    monkeypatch.setattr(profile_update, "get_profile_update_config", lambda: cfg)

    result = await runner._handle_profile_command(
        _event(
            "/profile status",
            chat_id="1504020211194662994",
            user_id="other-user",
        )
    )

    assert "Weekly profile update" in result


@pytest.mark.asyncio
async def test_profile_approval_records_actor_and_keeps_publish_disabled(
    tmp_path, monkeypatch
):
    from cron import profile_update

    runner = GatewayRunner.__new__(GatewayRunner)
    cfg = profile_update.ProfileUpdateConfig(
        control_channel_id="1504020211194662994",
        discord_allowed_user_ids=("allowed-user",),
        output_dir=tmp_path / "weekly-profile-update",
    )
    monkeypatch.setattr(profile_update, "get_profile_update_config", lambda: cfg)
    profile_update.ensure_workspace(cfg)
    state = profile_update.load_state(cfg)
    state["platforms"]["linkedin"]["publish_enabled"] = True
    profile_update.save_state(state, cfg)

    result = await runner._handle_profile_command(
        _event(
            "/profile approve draft",
            chat_id="1504020211194662994",
            user_id="allowed-user",
        )
    )

    saved = profile_update.load_state(cfg)
    assert "Draft approved" in result
    assert saved["approvals"]["draft"] is True
    assert saved["approval_events"][-1]["actor_user_id"] == "allowed-user"
    assert saved["platforms"]["linkedin"]["publish_enabled"] is False
