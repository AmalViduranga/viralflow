"""Offline tests for VF-032 publishing destinations APIs and VF-031 DST review regressions.

Covers:
1. YouTube Shorts and Facebook Reels pre-OAuth destination configuration,
   multi-destination per-channel setup (independent of daily_target),
   platform-specific allowlisted config validation, and daily_publish_limit sync.
2. Pre-OAuth safety: always created pending, zero invented external IDs or
   credentials, strict rejection of OAuth tokens/secrets/credential_ref and
   status='active' (422 oauth_connection_required), credential_ref redaction
   across responses/errors/audits, historical identity preservation on local
   disconnect without claiming provider-side disconnection.
3. Duplicate destination prevention (409 destination_platform_exists) and
   re-registration after disconnect while preserving historical rows.
4. Enhanced execution_readiness distinguishing configured, pending, verified
   connected, publishing-eligible, and actual publishing capability.
5. Cross-channel isolation (404), ownership, authentication (401), CSRF/Origin
   (403), background poll non-extension, archived channel guards (409),
   optimistic version conflicts (409), rollback safety, and sanitized audits.
6. VF-031 review DST regressions: spring-forward slot collision deduplication
   and mid-fall-back non-retriggering.
"""

from __future__ import annotations

from datetime import UTC, datetime, time
import json
from typing import Any
from unittest.mock import patch
import uuid

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.channels.exceptions import (
    ChannelNotFoundError,
    ChannelStorageUnavailableError,
    DestinationNotFoundError,
)
from app.channels.platforms import PLATFORM_REGISTRY
from app.channels.schemas import project_upcoming_schedule_slots
from app.channels.service import (
    get_channel_destination,
    list_channel_destinations,
)
from app.models.audit_log import AuditLog
from app.models.auth_session import AuthSession
from app.models.channel import Channel, ChannelStatus
from app.models.channel_schedule_slot import ChannelScheduleSlot, ScheduleSlotSource
from app.models.social_account import SocialAccount, SocialAccountStatus
from app.models.user import User
from tests.test_channel_settings_api import (
    _create_authenticated_session,
    _create_draft_channel,
)
from tests.test_channels_api import (
    _ADMIN_HASH,
    _BASE_NOW,
    _MutableClock,
    _TRUSTED_ORIGIN,
    _send,
    _sqlite_pg_array_shim,  # noqa: F401
    env,  # noqa: F401
)


def test_youtube_facebook_destinations_lifecycle_config_and_readiness(
    env: tuple[sessionmaker[Session], Session, TestClient, _MutableClock, User],
) -> None:
    factory, _db, client, clock, _admin = env
    session_id, cookies, csrf_headers = _create_authenticated_session(
        factory, client, clock
    )

    ch = _create_draft_channel(
        client,
        cookies,
        csrf_headers,
        display_name="TwistLoop MultiDest",
        slug="twistloop-multidest",
    )
    ch_id = ch["id"]

    # Initially 0 configured destinations -> truthful readiness.
    r_s0 = _send(client, "GET", f"/api/v1/channels/{ch_id}/settings", cookies=cookies)
    assert r_s0.status_code == 200
    rd0 = r_s0.json()["execution_readiness"]
    assert rd0["configured_destinations"] == 0
    assert rd0["pending_authorization_destinations"] == 0
    assert rd0["connected_destinations"] == 0
    assert rd0["publishing_eligible_destinations"] == 0
    assert rd0["oauth_integrations_available"] is False
    assert rd0["can_auto_publish_now"] is False
    assert "no_configured_destinations" in rd0["blocking_reasons"]

    # Register YouTube Shorts destination (always pending, never oauth_connected).
    clock.advance(minutes=2)
    r_yt = _send(
        client,
        "POST",
        f"/api/v1/channels/{ch_id}/destinations",
        cookies=cookies,
        headers=csrf_headers,
        json_body={
            "platform": "YouTube",
            "display_name": "TwistLoop YouTube Shorts",
            "external_handle": "@twistloop",
            "daily_publish_limit": 3,
            "platform_config": {
                "schema_version": 1,
                "auto_publish": False,
                "default_privacy": "unlisted",
                "made_for_kids": False,
                "notify_subscribers": True,
                "allow_comments": True,
                "default_category_id": "23",
            },
        },
    )
    assert r_yt.status_code == 201, r_yt.text
    assert "no-store" in r_yt.headers.get("cache-control", "")
    yt = r_yt.json()
    assert yt["platform"] == "youtube"
    assert yt["platform_label"] == "YouTube Shorts"
    assert yt["status"] == "pending"
    assert yt["oauth_connected"] is False
    assert yt["publishing_eligible"] is False
    assert yt["can_publish_now"] is False
    assert yt["external_account_id"] is None
    assert yt["token_expires_at"] is None
    assert yt["last_verified_at"] is None
    assert yt["last_error_code"] is None
    assert yt["daily_publish_limit"] == 3
    assert yt["platform_config"]["daily_publish_limit"] == 3
    assert yt["platform_config"]["default_privacy"] == "unlisted"
    assert yt["platform_config"]["default_category_id"] == "23"
    assert "credential_ref" not in yt

    # Register Facebook Reels destination on the SAME logical channel.
    r_fb = _send(
        client,
        "POST",
        f"/api/v1/channels/{ch_id}/destinations",
        cookies=cookies,
        headers=csrf_headers,
        json_body={
            "platform": "facebook",
            "display_name": "TwistLoop Facebook Reels",
            "external_handle": "twistloop.official",
            "platform_config": {
                "default_privacy": "private",
                "allow_remix": True,
                "crosspost_to_feed": False,
                "daily_publish_limit": 4,
            },
        },
    )
    assert r_fb.status_code == 201, r_fb.text
    fb = r_fb.json()
    assert fb["platform"] == "facebook"
    assert fb["platform_label"] == "Facebook Reels"
    assert fb["status"] == "pending"
    assert fb["daily_publish_limit"] == 4
    assert fb["platform_config"]["allow_remix"] is True
    assert fb["platform_config"]["crosspost_to_feed"] is False

    # Generation daily_target stays 2 (never multiplied by 2 destinations).
    r_s1 = _send(client, "GET", f"/api/v1/channels/{ch_id}/settings", cookies=cookies)
    assert r_s1.json()["daily_target"] == 2
    rd1 = r_s1.json()["execution_readiness"]
    assert rd1["configured_destinations"] == 2
    assert rd1["pending_authorization_destinations"] == 2
    assert rd1["connected_destinations"] == 0
    assert rd1["publishing_eligible_destinations"] == 0
    assert "destinations_pending_oauth_authorization" in rd1["blocking_reasons"]
    assert "oauth_integrations_not_configured" in rd1["blocking_reasons"]

    # Duplicate non-disconnected YouTube destination on the same channel is rejected (409).
    r_dup = _send(
        client,
        "POST",
        f"/api/v1/channels/{ch_id}/destinations",
        cookies=cookies,
        headers=csrf_headers,
        json_body={"platform": "youtube", "display_name": "Duplicate YT"},
    )
    assert r_dup.status_code == 409
    assert r_dup.json()["detail"]["code"] == "destination_platform_exists"

    # GET list & single detail (background poll does NOT extend session).
    clock.advance(minutes=2)
    with factory() as check_db:
        last_act_before = check_db.get(AuthSession, session_id).last_activity_at  # type: ignore[union-attr]

    r_list = _send(
        client,
        "GET",
        f"/api/v1/channels/{ch_id}/destinations",
        cookies=cookies,
        headers={"X-ViralFlow-Background-Poll": "1"},
    )
    assert r_list.status_code == 200
    assert "no-store" in r_list.headers.get("cache-control", "")
    assert r_list.json()["total"] == 2
    assert [i["platform"] for i in r_list.json()["items"]] == ["facebook", "youtube"]
    with factory() as check_db:
        assert (
            check_db.get(AuthSession, session_id).last_activity_at  # type: ignore[union-attr]
            == last_act_before
        )

    r_get_yt = _send(
        client,
        "GET",
        f"/api/v1/channels/{ch_id}/destinations/{yt['id']}",
        cookies=cookies,
    )
    assert r_get_yt.status_code == 200
    assert r_get_yt.json()["id"] == yt["id"]

    # PATCH non-sensitive preferences + disable + return to pending (pre-OAuth).
    r_patch1 = _send(
        client,
        "PATCH",
        f"/api/v1/channels/{ch_id}/destinations/{yt['id']}",
        cookies=cookies,
        headers=csrf_headers,
        json_body={
            "version": 1,
            "display_name": "TwistLoop YT Main",
            "status": "disabled",
            "platform_config": {"default_privacy": "public", "daily_publish_limit": 5},
        },
    )
    assert r_patch1.status_code == 200, r_patch1.text
    p1 = r_patch1.json()
    assert p1["version"] == 2
    assert p1["status"] == "disabled"
    assert p1["daily_publish_limit"] == 5
    assert p1["platform_config"]["default_privacy"] == "public"
    assert p1["platform_config"]["default_category_id"] == "23"  # unrelated key preserved

    # Stale version returns 409 version_conflict.
    assert (
        _send(
            client,
            "PATCH",
            f"/api/v1/channels/{ch_id}/destinations/{yt['id']}",
            cookies=cookies,
            headers=csrf_headers,
            json_body={"version": 1, "display_name": "Stale"},
        ).json()["detail"]["code"]
        == "version_conflict"
    )

    # Pre-OAuth disabled destination can return to pending, but NEVER active.
    assert (
        _send(
            client,
            "PATCH",
            f"/api/v1/channels/{ch_id}/destinations/{yt['id']}",
            cookies=cookies,
            headers=csrf_headers,
            json_body={"version": 2, "status": "active"},
        ).json()["detail"]["code"]
        == "oauth_connection_required"
    )
    r_patch2 = _send(
        client,
        "PATCH",
        f"/api/v1/channels/{ch_id}/destinations/{yt['id']}",
        cookies=cookies,
        headers=csrf_headers,
        json_body={"version": 2, "status": "pending"},
    )
    assert r_patch2.status_code == 200
    assert r_patch2.json()["status"] == "pending"
    assert r_patch2.json()["version"] == 3

    # Simulate a future server-side verified active YouTube row in DB to prove:
    # (a) credential_ref is NEVER exposed anywhere,
    # (b) execution_readiness accurately reflects verified vs publishing-eligible vs can_publish_now=False,
    # (c) local disconnect preserves external_account_id & last_verified_at and does NOT claim provider revocation.
    secret_cred_ref = "secret-vault://oauth/youtube/never-leak-token-ref"
    verified_at = datetime(2026, 12, 21, 16, 30, 0, tzinfo=UTC)
    with factory() as sim_db:
        row = sim_db.get(SocialAccount, uuid.UUID(yt["id"]))
        assert row is not None
        row.status = SocialAccountStatus.ACTIVE.value
        row.external_account_id = "UC_VERIFIED_CHANNEL_123"
        row.credential_ref = secret_cred_ref
        row.last_verified_at = verified_at
        row.token_expires_at = datetime(2026, 12, 22, 16, 30, 0, tzinfo=UTC)
        cfg = dict(row.platform_config)
        cfg["auto_publish"] = True
        row.platform_config = cfg
        sim_db.commit()

    r_verified = _send(
        client,
        "GET",
        f"/api/v1/channels/{ch_id}/destinations/{yt['id']}",
        cookies=cookies,
    )
    assert r_verified.status_code == 200
    assert secret_cred_ref not in r_verified.text
    assert r_verified.json()["oauth_connected"] is True
    assert r_verified.json()["publishing_eligible"] is True
    assert r_verified.json()["can_publish_now"] is False

    r_s2 = _send(client, "GET", f"/api/v1/channels/{ch_id}/settings", cookies=cookies)
    rd2 = r_s2.json()["execution_readiness"]
    assert rd2["configured_destinations"] == 2
    assert rd2["pending_authorization_destinations"] == 1
    assert rd2["connected_destinations"] == 1
    assert rd2["publishing_eligible_destinations"] == 1
    assert rd2["can_auto_publish_now"] is False
    assert "worker_pipeline_not_deployed" in rd2["blocking_reasons"]

    # Local disconnect preserves historical identity & row, disables auto_publish, clears token_expires_at,
    # and honestly reports provider_disconnect_performed=False.
    r_disc = _send(
        client,
        "POST",
        f"/api/v1/channels/{ch_id}/destinations/{yt['id']}/disconnect",
        cookies=cookies,
        headers=csrf_headers,
        json_body={"version": 3, "reason": "Rotating channel branding"},
    )
    assert r_disc.status_code == 200, r_disc.text
    disc = r_disc.json()
    assert secret_cred_ref not in r_disc.text
    assert disc["status"] == "disconnected"
    assert disc["oauth_connected"] is False
    assert disc["publishing_eligible"] is False
    assert disc["external_account_id"] == "UC_VERIFIED_CHANNEL_123"
    assert disc["last_verified_at"] is not None
    assert disc["token_expires_at"] is None
    assert disc["platform_config"]["auto_publish"] is False
    assert disc["provider_disconnect_performed"] is False
    assert disc["disconnect_scope"] == "local_configuration_only"
    assert disc["version"] == 4

    # Disconnecting an already disconnected destination fails 409; editing it also fails 409.
    assert (
        _send(
            client,
            "POST",
            f"/api/v1/channels/{ch_id}/destinations/{yt['id']}/disconnect",
            cookies=cookies,
            headers=csrf_headers,
            json_body={"version": 4},
        ).status_code
        == 409
    )
    assert (
        _send(
            client,
            "PATCH",
            f"/api/v1/channels/{ch_id}/destinations/{yt['id']}",
            cookies=cookies,
            headers=csrf_headers,
            json_body={"version": 4, "display_name": "Edit Historical"},
        ).status_code
        == 409
    )

    # Re-registering YouTube after disconnect succeeds while preserving the historical disconnected row!
    r_yt_new = _send(
        client,
        "POST",
        f"/api/v1/channels/{ch_id}/destinations",
        cookies=cookies,
        headers=csrf_headers,
        json_body={"platform": "youtube", "display_name": "TwistLoop YT Replacement"},
    )
    assert r_yt_new.status_code == 201
    r_all = _send(
        client,
        "GET",
        f"/api/v1/channels/{ch_id}/destinations?include_disconnected=true",
        cookies=cookies,
    )
    assert r_all.json()["total"] == 3  # 1 disconnected YT + 1 new pending YT + 1 pending FB
    r_active_only = _send(
        client,
        "GET",
        f"/api/v1/channels/{ch_id}/destinations?include_disconnected=false",
        cookies=cookies,
    )
    assert r_active_only.json()["total"] == 2

    # Audit logs recorded sanitized events without credential_ref.
    with factory() as audit_db:
        audits = list(
            audit_db.execute(
                select(AuditLog)
                .where(
                    AuditLog.channel_id == uuid.UUID(ch_id),
                    AuditLog.entity_type == "social_account",
                )
                .order_by(AuditLog.created_at.asc())
            )
            .scalars()
            .all()
        )
        actions = [a.action for a in audits]
        assert "channel.destination_added" in actions
        assert "channel.destination_updated" in actions
        assert "channel.destination_disconnected" in actions
        assert secret_cred_ref not in json.dumps([a.details for a in audits])

    assert set(PLATFORM_REGISTRY.keys()) == {"youtube", "facebook"}


def test_destination_security_validation_isolation_archive_rollback_and_dst_regressions(
    env: tuple[sessionmaker[Session], Session, TestClient, _MutableClock, User],
) -> None:
    factory, _db, client, clock, _admin = env
    _sid, cookies, csrf_headers = _create_authenticated_session(factory, client, clock)
    csrf_token = csrf_headers["X-CSRF-Token"]

    ch_a = _create_draft_channel(
        client, cookies, csrf_headers, display_name="Dest Guard A", slug="dest-guard-a"
    )
    ch_b = _create_draft_channel(
        client, cookies, csrf_headers, display_name="Dest Guard B", slug="dest-guard-b"
    )
    ch_a_id, ch_b_id = ch_a["id"], ch_b["id"]

    # Unauthenticated fails closed with 401.
    assert client.get(f"/api/v1/channels/{ch_a_id}/destinations").status_code == 401
    assert client.post(f"/api/v1/channels/{ch_a_id}/destinations", json={}).status_code == 401

    # Missing CSRF and bad Origin fail 403.
    assert (
        _send(
            client,
            "POST",
            f"/api/v1/channels/{ch_a_id}/destinations",
            cookies=cookies,
            headers={"Origin": _TRUSTED_ORIGIN},
            json_body={"platform": "youtube", "display_name": "No CSRF"},
        ).status_code
        == 403
    )
    assert (
        _send(
            client,
            "POST",
            f"/api/v1/channels/{ch_a_id}/destinations",
            cookies=cookies,
            headers={"Origin": "https://attacker.example", "X-CSRF-Token": csrf_token},
            json_body={"platform": "youtube", "display_name": "Bad Origin"},
        ).status_code
        == 403
    )

    # Unsupported platforms, platform-specific mismatches, credentials, and protected fields rejected 422.
    invalid_creates: list[dict[str, Any]] = [
        {"platform": "tiktok", "display_name": "Unsupported Platform"},
        {"platform": "youtube", "display_name": "Secret", "credential_ref": "vault://leaked-secret"},
        {"platform": "youtube", "display_name": "ExtID", "external_account_id": "UC123"},
        {"platform": "youtube", "display_name": "Active", "status": "active"},
        {"platform": "youtube", "display_name": "Verified", "last_verified_at": "2026-12-21T00:00:00Z"},
        {"platform": "youtube", "display_name": "Limit0", "daily_publish_limit": 0},
        {"platform": "youtube", "display_name": "Limit11", "daily_publish_limit": 11},
        {"platform": "youtube", "display_name": "BoolLimit", "daily_publish_limit": True},
        {
            "platform": "youtube",
            "display_name": "LimitMismatch",
            "daily_publish_limit": 3,
            "platform_config": {"daily_publish_limit": 5},
        },
        {
            "platform": "youtube",
            "display_name": "OAuthSecretInConfig",
            "platform_config": {"access_token": "ya29.super-secret-oauth-token"},
        },
        {
            "platform": "facebook",
            "display_name": "FBUnlistedInvalid",
            "platform_config": {"default_privacy": "unlisted"},
        },
        {
            "platform": "facebook",
            "display_name": "FBYoutubeKeyInvalid",
            "platform_config": {"made_for_kids": False},
        },
        {
            "platform": "youtube",
            "display_name": "YTBadCategory",
            "platform_config": {"default_category_id": "999"},
        },
    ]
    for bad in invalid_creates:
        resp = _send(
            client,
            "POST",
            f"/api/v1/channels/{ch_a_id}/destinations",
            cookies=cookies,
            headers=csrf_headers,
            json_body=bad,
        )
        assert resp.status_code == 422, f"Expected 422 for {bad!r}, got {resp.status_code}: {resp.text}"
        assert "ya29.super-secret-oauth-token" not in resp.text
        assert "vault://leaked-secret" not in resp.text

    # Create valid destination on Channel A and verify cross-channel isolation via Channel B -> 404.
    r_dest_a = _send(
        client,
        "POST",
        f"/api/v1/channels/{ch_a_id}/destinations",
        cookies=cookies,
        headers=csrf_headers,
        json_body={"platform": "youtube", "display_name": "Channel A YT"},
    )
    assert r_dest_a.status_code == 201
    dest_a_id = r_dest_a.json()["id"]

    assert (
        _send(
            client,
            "GET",
            f"/api/v1/channels/{ch_b_id}/destinations/{dest_a_id}",
            cookies=cookies,
        ).status_code
        == 404
    )
    assert (
        _send(
            client,
            "PATCH",
            f"/api/v1/channels/{ch_b_id}/destinations/{dest_a_id}",
            cookies=cookies,
            headers=csrf_headers,
            json_body={"version": 1, "display_name": "Cross Channel Hijack"},
        ).status_code
        == 404
    )
    assert (
        _send(
            client,
            "POST",
            f"/api/v1/channels/{ch_b_id}/destinations/{dest_a_id}/disconnect",
            cookies=cookies,
            headers=csrf_headers,
            json_body={"version": 1},
        ).status_code
        == 404
    )

    # Foreign owner channel returns 404 channel_not_found.
    with factory() as foreign_db:
        other = User(
            id=uuid.uuid4(),
            email="other-dest@example.test",
            password_hash=_ADMIN_HASH,
            is_active=True,
            created_at=_BASE_NOW,
            updated_at=_BASE_NOW,
        )
        foreign_ch = Channel(
            id=uuid.uuid4(),
            owner_id=other.id,
            slug="foreign-dest-ch",
            display_name="Foreign Dest",
            status=ChannelStatus.DRAFT.value,
            branding_config={},
            version=1,
            created_at=_BASE_NOW,
            updated_at=_BASE_NOW,
        )
        foreign_db.add_all([other, foreign_ch])
        foreign_db.commit()
        foreign_ch_id = str(foreign_ch.id)

    assert (
        _send(
            client, "GET", f"/api/v1/channels/{foreign_ch_id}/destinations", cookies=cookies
        ).status_code
        == 404
    )

    # Commit failure rolls back destination creation + audit completely.
    with patch.object(
        Session,
        "commit",
        side_effect=OperationalError("COMMIT", {}, Exception("simulated dest commit failure")),
    ):
        r_fail = _send(
            client,
            "POST",
            f"/api/v1/channels/{ch_a_id}/destinations",
            cookies=cookies,
            headers=csrf_headers,
            json_body={"platform": "facebook", "display_name": "Rollback FB"},
        )
    assert r_fail.status_code == 503
    r_after = _send(client, "GET", f"/api/v1/channels/{ch_a_id}/destinations", cookies=cookies)
    assert r_after.json()["total"] == 1  # only YouTube exists

    # Archived channel blocks create, patch, and disconnect with 409 channel_archived.
    assert (
        _send(
            client,
            "POST",
            f"/api/v1/channels/{ch_a_id}/archive",
            cookies=cookies,
            headers=csrf_headers,
            json_body={"version": 1},
        ).status_code
        == 200
    )
    assert (
        _send(
            client,
            "POST",
            f"/api/v1/channels/{ch_a_id}/destinations",
            cookies=cookies,
            headers=csrf_headers,
            json_body={"platform": "facebook", "display_name": "Archived Create"},
        ).json()["detail"]["code"]
        == "channel_archived"
    )
    assert (
        _send(
            client,
            "PATCH",
            f"/api/v1/channels/{ch_a_id}/destinations/{dest_a_id}",
            cookies=cookies,
            headers=csrf_headers,
            json_body={"version": 1, "display_name": "Archived Patch"},
        ).json()["detail"]["code"]
        == "channel_archived"
    )
    assert (
        _send(
            client,
            "POST",
            f"/api/v1/channels/{ch_a_id}/destinations/{dest_a_id}/disconnect",
            cookies=cookies,
            headers=csrf_headers,
            json_body={"version": 1},
        ).json()["detail"]["code"]
        == "channel_archived"
    )

    # --- VF-031 Review Regressions: DST collision deduplication & mid-fall-back non-retrigger ---
    # 1. Spring-forward collision: 02:30 (shifted to 03:30 EDT = 07:30Z) + 03:30 (07:30Z)
    # must NEVER emit duplicate projected UTC timestamps!
    slot_gap = ChannelScheduleSlot(
        id=uuid.uuid4(),
        channel_id=uuid.uuid4(),
        day_of_week=6,
        slot_time_local=time(2, 30),
        enabled=True,
        source=ScheduleSlotSource.MANUAL.value,
        created_at=_BASE_NOW,
        updated_at=_BASE_NOW,
    )
    slot_exact = ChannelScheduleSlot(
        id=uuid.uuid4(),
        channel_id=slot_gap.channel_id,
        day_of_week=6,
        slot_time_local=time(3, 30),
        enabled=True,
        source=ScheduleSlotSource.MANUAL.value,
        created_at=_BASE_NOW,
        updated_at=_BASE_NOW,
    )
    collided = project_upcoming_schedule_slots(
        slots=[slot_gap, slot_exact],
        timezone_name="America/New_York",
        now=datetime(2026, 3, 8, 5, 0, 0, tzinfo=UTC),
        max_results=4,
    )
    projected_utcs = [p.scheduled_utc for p in collided]
    assert len(projected_utcs) == len(set(projected_utcs))
    assert projected_utcs[0] == datetime(2026, 3, 8, 7, 30, 0, tzinfo=UTC)
    assert projected_utcs[1] == datetime(2026, 3, 15, 6, 30, 0, tzinfo=UTC)

    # 2. Mid-fall-back check: at 05:45Z (between fold=0 05:30Z and fold=1 06:30Z),
    # a 01:30 slot must NOT re-trigger at fold=1 (06:30Z); next run is 2026-11-08 06:30Z.
    fall_slot = ChannelScheduleSlot(
        id=uuid.uuid4(),
        channel_id=uuid.uuid4(),
        day_of_week=6,
        slot_time_local=time(1, 30),
        enabled=True,
        source=ScheduleSlotSource.MANUAL.value,
        created_at=_BASE_NOW,
        updated_at=_BASE_NOW,
    )
    mid_fall = project_upcoming_schedule_slots(
        slots=[fall_slot],
        timezone_name="America/New_York",
        now=datetime(2026, 11, 1, 5, 45, 0, tzinfo=UTC),
        max_results=1,
    )
    assert mid_fall[0].scheduled_utc == datetime(2026, 11, 8, 6, 30, 0, tzinfo=UTC)


def test_destination_service_exception_propagation_and_storage_error_sanitization(
    env: tuple[sessionmaker[Session], Session, TestClient, _MutableClock, User],
) -> None:
    """Regression test for list_channel_destinations & get_channel_destination error handlers."""
    factory, _db, client, clock, admin = env
    _sid, cookies, csrf_headers = _create_authenticated_session(factory, client, clock)
    ch = _create_draft_channel(
        client, cookies, csrf_headers, display_name="Err Handler Brand", slug="err-handler-brand"
    )
    owned_ch_id = uuid.UUID(ch["id"])
    missing_ch_id = uuid.uuid4()
    missing_dest_id = uuid.uuid4()

    with factory() as db:
        # 1. Missing/foreign channel propagates ChannelNotFoundError directly (via except ChannelError).
        with pytest.raises(ChannelNotFoundError):
            list_channel_destinations(db, owner_id=admin.id, channel_id=missing_ch_id)

        with pytest.raises(ChannelNotFoundError):
            get_channel_destination(
                db,
                owner_id=admin.id,
                channel_id=missing_ch_id,
                destination_id=missing_dest_id,
            )

        # 2. Owned channel + missing destination propagates DestinationNotFoundError.
        with pytest.raises(DestinationNotFoundError):
            get_channel_destination(
                db,
                owner_id=admin.id,
                channel_id=owned_ch_id,
                destination_id=missing_dest_id,
            )

        # 3. Underlying SQLAlchemyError translates to sanitized ChannelStorageUnavailableError.
        raw_db_secret = "psycopg://sensitive-internal-host/secret_table_detail"
        with patch.object(
            db,
            "execute",
            side_effect=OperationalError("SELECT 1", {}, Exception(raw_db_secret)),
        ):
            with pytest.raises(ChannelStorageUnavailableError) as exc_list:
                list_channel_destinations(db, owner_id=admin.id, channel_id=owned_ch_id)
            assert raw_db_secret not in exc_list.value.message
            assert exc_list.value.status_code == 503
            assert exc_list.value.code == "service_unavailable"

            with pytest.raises(ChannelStorageUnavailableError) as exc_get:
                get_channel_destination(
                    db,
                    owner_id=admin.id,
                    channel_id=owned_ch_id,
                    destination_id=missing_dest_id,
                )
            assert raw_db_secret not in exc_get.value.message
            assert exc_get.value.status_code == 503
            assert exc_get.value.code == "service_unavailable"
