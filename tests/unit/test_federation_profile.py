"""Unit tests for per-machine federation profiles, surgical leases, and token budgets."""

from datetime import datetime, timedelta, timezone

from pipecatapp.federation_profile import (
    FederationMachineProfile,
    GardenerAutonomy,
    MachineTier,
    OffloadStrategy,
    can_spend_cloud_tokens,
    default_loki_omega_profile,
    get_active_surgical_lease,
    grant_surgical_lease,
    load_machine_profile,
    record_cloud_tokens_spent,
    revoke_surgical_lease,
    save_machine_profile,
    select_local_inference_endpoint,
)


def test_profile_tiers_and_yaml_roundtrip(tmp_path):
    cfg = tmp_path / "machine.yaml"
    prof = default_loki_omega_profile(str(tmp_path))
    assert prof.tier == MachineTier.COMPANION_LAN
    assert prof.gardener_autonomy == GardenerAutonomy.ZONE_AUTO
    assert prof.inference.cloud_token_daily_quota == 0
    assert prof.folders["downloads"].offload_strategy == OffloadStrategy.APPROVAL_DIGEST

    save_machine_profile(prof, str(cfg))
    loaded = load_machine_profile(str(cfg))
    assert loaded.machine_id == "loki-omega"
    assert loaded.tier == MachineTier.COMPANION_LAN

    for tier in (MachineTier.AUTONOMOUS_SWARM, MachineTier.COMPANION_MESH, MachineTier.SURGICAL_ASSISTED):
        p = FederationMachineProfile(machine_id=f"node-{tier.value}", tier=tier)
        assert p.tier == tier


def test_surgical_lease_grant_expiry_and_revocation(tmp_path):
    cfg = tmp_path / "machine.yaml"
    prof = default_loki_omega_profile(str(tmp_path))
    now = datetime(2026, 12, 29, 8, 0, tzinfo=timezone.utc)

    lease = grant_surgical_lease(prof, issue="fix-laptop-wifi", ttl_minutes=15, path=str(cfg), now=now)
    assert lease.active is True
    assert get_active_surgical_lease(prof, now=now + timedelta(minutes=10)) is not None
    assert get_active_surgical_lease(prof, now=now + timedelta(minutes=20)) is None

    assert revoke_surgical_lease(prof, path=str(cfg)) is True
    assert get_active_surgical_lease(prof, now=now) is None


def test_cloud_token_quota_and_local_inference_routing(tmp_path):
    state = tmp_path / "budget.json"
    prof = default_loki_omega_profile(str(tmp_path))
    assert can_spend_cloud_tokens(prof, 10, state_path=str(state), today="2026-12-29") is False

    prof.inference.cloud_token_daily_quota = 500
    assert can_spend_cloud_tokens(prof, 200, state_path=str(state), today="2026-12-29") is True
    assert record_cloud_tokens_spent(450, state_path=str(state), today="2026-12-29") == 450
    assert can_spend_cloud_tokens(prof, 100, state_path=str(state), today="2026-12-29") is False
    assert can_spend_cloud_tokens(prof, 100, state_path=str(state), today="2026-12-30") is True

    npu = select_local_inference_endpoint(prof, "classify")
    igpu = select_local_inference_endpoint(prof, "code")
    assert npu["backend"] == "strix_npu"
    assert igpu["backend"] == "strix_igpu"
