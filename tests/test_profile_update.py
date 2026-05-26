from pathlib import Path

from cron import profile_update


def _config(tmp_path: Path) -> profile_update.ProfileUpdateConfig:
    return profile_update.ProfileUpdateConfig(
        control_channel_id="1504020211194662994",
        discord_allowed_user_ids=("user-1",),
        output_dir=tmp_path / "weekly-profile-update",
    )


def test_workspace_initial_state_disables_automatic_publish(tmp_path):
    cfg = _config(tmp_path)

    profile_update.ensure_workspace(cfg)
    state = profile_update.load_state(cfg)

    assert (cfg.output_dir / "00_state.yaml").exists()
    assert state["control_channel_id"] == "1504020211194662994"
    assert state["platforms"]["linkedin"]["publish_enabled"] is False
    assert state["platforms"]["facebook"]["publish_enabled"] is False
    assert state["platforms"]["instagram"]["publish_enabled"] is False


def test_approve_and_reject_draft_record_approval_events(tmp_path):
    cfg = _config(tmp_path)

    profile_update.approve_draft(cfg, actor_user_id="user-1")
    approved = profile_update.load_state(cfg)
    assert approved["approvals"]["draft"] is True
    assert approved["approval_events"][-1]["action"] == "approve_draft"
    assert approved["approval_events"][-1]["actor_user_id"] == "user-1"

    profile_update.reject_draft(cfg, actor_user_id="user-1")
    rejected = profile_update.load_state(cfg)
    assert rejected["approvals"]["draft"] is False
    assert rejected["status"] == "draft_rejected"
    assert rejected["approval_events"][-1]["action"] == "reject_draft"


def test_asset_and_publish_approvals_record_state_without_enabling_publish(tmp_path):
    cfg = _config(tmp_path)
    profile_update.ensure_workspace(cfg)
    profile_update.record_submitted_assets(["/tmp/candidate.png"], ["image/png"], cfg)
    profile_update.approve_draft(cfg, actor_user_id="user-1")
    profile_update.approve_assets(cfg, actor_user_id="user-1")
    state = profile_update.load_state(cfg)
    state["platforms"]["linkedin"]["publish_enabled"] = True
    profile_update.save_state(state, cfg)

    profile_update.approve_publish("all", cfg, actor_user_id="user-1")
    saved = profile_update.load_state(cfg)

    assert saved["approvals"]["assets"] is True
    assert saved["approvals"]["publish"] == ["facebook", "instagram", "linkedin"]
    assert saved["approved_assets"][0]["path"] == "/tmp/candidate.png"
    assert saved["platforms"]["linkedin"]["publish_enabled"] is False
    publish_events = [
        event for event in saved["approval_events"]
        if event["action"] == "approve_publish"
    ]
    assert {event["platform"] for event in publish_events} == {
        "facebook",
        "instagram",
        "linkedin",
    }
