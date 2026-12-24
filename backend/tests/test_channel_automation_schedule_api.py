"""Offline tests for VF-031 automation controls, quotas & weekly schedule APIs.

Covers:
1. Safe automation defaults, complete valid/invalid automation mode matrix,
   daily_target & daily_generation_limit bounds, separation from per-destination
   publish limits, and truthful 5-gate execution_readiness reporting.
2. Weekly schedule retrieval & atomic replacement (GET/PUT /schedule):
   deterministic weekday/time ordering, multi-slot days, empty & disabled slots,
   duplicate_schedule_slot (422), per-day/total caps, malformed HH:MM & weekday
   inputs, analytics_suggested impersonation prevention, and legacy time_windows
   preservation.
3. IANA timezone & DST semantics: spring-forward gap shifting, fall-back
   first-occurrence deduplication (no duplicate publications), and live timezone
   changes updating UTC projections cleanly.
4. Multi-channel isolation, ownership (404), CSRF/Origin (403), background poll
   non-extension, paused & archived lifecycle guards, shared optimistic
   settings/schedule version conflicts (409), content/media preservation,
   commit-failure rollback, and sanitized audit logs.
"""

from __future__ import annotations

from datetime import UTC, datetime, time
from typing import Any
from unittest.mock import patch
import uuid

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.channels.schemas import DEFAULT_SHORTS_DURATION_POLICY, project_upcoming_schedule_slots
from app.models.audit_log import AuditLog
from app.models.auth_session import AuthSession
from app.models.channel import Channel, ChannelStatus
from app.models.channel_schedule_slot import ChannelScheduleSlot, ScheduleSlotSource
from app.models.channel_settings import AutomationMode, ChannelSettings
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


def test_automation_matrix_quotas_readiness_and_content_preservation(
    env: tuple[sessionmaker[Session], Session, TestClient, _MutableClock, User],
) -> None:
    factory, _db, client, clock, _admin = env
    _sid, cookies, csrf_headers = _create_authenticated_session(factory, client, clock)

    ch = _create_draft_channel(
        client,
        cookies,
        csrf_headers,
        display_name="Auto Matrix Brand",
        slug="auto-matrix-brand",
    )
    ch_id = ch["id"]

    # Seed rich VF-030 content/media preferences & two social accounts (YouTube + Facebook)
    # to prove automation updates preserve VF-030 preferences and never multiply daily_target by platform count.
    r_seed = _send(
        client,
        "PATCH",
        f"/api/v1/channels/{ch_id}/settings",
        cookies=cookies,
        headers=csrf_headers,
        json_body={
            "version": 1,
            "content_preferences": {"style": "storytelling", "tone": "suspenseful"},
            "media_preferences": {"music_mood": "suspense", "subtitles_enabled": True},
        },
    )
    assert r_seed.status_code == 200
    assert r_seed.json()["version"] == 2
    # Verify safe defaults and truthful execution readiness on draft channel.
    s0 = r_seed.json()
    assert s0["automation_mode"] == "manual"
    assert s0["auto_generate"] is False
    assert s0["auto_publish"] is False
    assert s0["require_manual_review"] is True
    assert s0["daily_target"] == 2
    assert s0["daily_generation_limit"] == 3
    assert s0["schedule_optimization_enabled"] is False
    assert s0["execution_readiness"]["channel_active"] is False
    assert s0["execution_readiness"]["worker_pipeline_operational"] is False
    assert s0["execution_readiness"]["can_auto_generate_now"] is False
    assert s0["execution_readiness"]["can_auto_publish_now"] is False
    assert "worker_pipeline_not_deployed" in s0["execution_readiness"]["blocking_reasons"]

    with factory() as setup_db:
        for platform in ("youtube", "facebook"):
            setup_db.add(
                SocialAccount(
                    id=uuid.uuid4(),
                    channel_id=uuid.UUID(ch_id),
                    platform=platform,
                    display_name=f"Auto {platform}",
                    status=SocialAccountStatus.PENDING.value,
                    daily_publish_limit=2,
                    platform_config={"schema_version": 1, "auto_publish": False},
                    version=1,
                    created_at=_BASE_NOW,
                    updated_at=_BASE_NOW,
                )
            )
        setup_db.commit()

    # Invalid automation combinations & quota boundary violations (all must fail 422).
    invalid_automation_payloads: list[dict[str, Any]] = [
        {"version": 2, "automation_mode": "manual", "auto_generate": True},
        {"version": 2, "automation_mode": "manual", "auto_publish": True},
        {
            "version": 2,
            "automation_mode": "semi_auto",
            "auto_generate": True,
            "auto_publish": True,
            "require_manual_review": True,
        },
        {
            "version": 2,
            "automation_mode": "semi_auto",
            "auto_generate": True,
            "auto_publish": False,
            "require_manual_review": False,
        },
        {
            "version": 2,
            "automation_mode": "full_auto",
            "auto_generate": False,
            "auto_publish": True,
            "require_manual_review": False,
        },
        {
            "version": 2,
            "automation_mode": "full_auto",
            "auto_generate": True,
            "auto_publish": True,
            "require_manual_review": True,
        },
        {"version": 2, "automation_mode": "autonomous"},
        {"version": 2, "auto_generate": "yes"},
        {"version": 2, "daily_target": 0},
        {"version": 2, "daily_target": 11},
        {"version": 2, "daily_target": True},
        {"version": 2, "daily_generation_limit": 16},
        {"version": 2, "daily_target": 5, "daily_generation_limit": 4},
        {"version": 2, "daily_target": 5},  # exceeds existing limit 3
        {"version": 2, "daily_generation_limit": 1},  # below existing daily_target 2
    ]
    for bad in invalid_automation_payloads:
        resp = _send(
            client,
            "PATCH",
            f"/api/v1/channels/{ch_id}/settings",
            cookies=cookies,
            headers=csrf_headers,
            json_body=bad,
        )
        assert resp.status_code == 422, f"Expected 422 for {bad!r}, got {resp.status_code}: {resp.text}"

    # Valid workflow 1: semi_auto (automatic generation + manual publishing approval) + quotas.
    r_semi = _send(
        client,
        "PATCH",
        f"/api/v1/channels/{ch_id}/settings",
        cookies=cookies,
        headers=csrf_headers,
        json_body={
            "version": 2,
            "automation_mode": "semi_auto",
            "auto_generate": True,
            "auto_publish": False,
            "require_manual_review": True,
            "daily_target": 4,
            "daily_generation_limit": 6,
            "schedule_optimization_enabled": True,
        },
    )
    assert r_semi.status_code == 200, r_semi.text
    b_semi = r_semi.json()
    assert b_semi["version"] == 3
    assert b_semi["automation_mode"] == "semi_auto"
    assert b_semi["auto_generate"] is True
    assert b_semi["auto_publish"] is False
    assert b_semi["require_manual_review"] is True
    assert b_semi["daily_target"] == 4  # never multiplied by 2 social accounts
    assert b_semi["daily_generation_limit"] == 6
    assert b_semi["schedule_optimization_enabled"] is True
    # Content & media preferences preserved completely.
    assert b_semi["content_preferences"]["style"] == "storytelling"
    assert b_semi["media_preferences"]["music_mood"] == "suspense"
    assert b_semi["execution_readiness"]["automation_configured"] is True
    assert b_semi["execution_readiness"]["auto_publish_configured"] is False
    assert b_semi["execution_readiness"]["can_auto_generate_now"] is False
    assert b_semi["execution_readiness"]["can_auto_publish_now"] is False

    # Activate channel and configure explicit full_auto + auto_publish=True + require_manual_review=False.
    assert (
        _send(
            client,
            "POST",
            f"/api/v1/channels/{ch_id}/activate",
            cookies=cookies,
            headers=csrf_headers,
            json_body={"version": 1},
        ).status_code
        == 200
    )
    r_full = _send(
        client,
        "PATCH",
        f"/api/v1/channels/{ch_id}/settings",
        cookies=cookies,
        headers=csrf_headers,
        json_body={
            "version": 3,
            "automation_mode": "full_auto",
            "auto_generate": True,
            "auto_publish": True,
            "require_manual_review": False,
        },
    )
    assert r_full.status_code == 200, r_full.text
    b_full = r_full.json()
    assert b_full["version"] == 4
    assert b_full["execution_readiness"]["channel_active"] is True
    assert b_full["execution_readiness"]["auto_publish_configured"] is True
    # Still honestly reports non-operational while workers & OAuth integrations are unavailable!
    assert b_full["execution_readiness"]["worker_pipeline_operational"] is False
    assert b_full["execution_readiness"]["can_auto_publish_now"] is False
    assert "no_connected_destinations" in b_full["execution_readiness"]["blocking_reasons"]
    assert "worker_pipeline_not_deployed" in b_full["execution_readiness"]["blocking_reasons"]

    # Pausing makes channel execution-ineligible immediately while preserving preferences.
    assert (
        _send(
            client,
            "POST",
            f"/api/v1/channels/{ch_id}/pause",
            cookies=cookies,
            headers=csrf_headers,
            json_body={"version": 2},
        ).status_code
        == 200
    )
    r_paused_s = _send(
        client,
        "GET",
        f"/api/v1/channels/{ch_id}/settings",
        cookies=cookies,
    )
    assert r_paused_s.status_code == 200
    assert r_paused_s.json()["execution_readiness"]["channel_active"] is False
    assert "channel_not_active" in r_paused_s.json()["execution_readiness"]["blocking_reasons"]

    # Downgrading to manual without turning off auto_generate/auto_publish fails closed (422).
    assert (
        _send(
            client,
            "PATCH",
            f"/api/v1/channels/{ch_id}/settings",
            cookies=cookies,
            headers=csrf_headers,
            json_body={"version": 4, "automation_mode": "manual"},
        ).status_code
        == 422
    )
    # Explicit transition back to manual succeeds.
    r_manual = _send(
        client,
        "PATCH",
        f"/api/v1/channels/{ch_id}/settings",
        cookies=cookies,
        headers=csrf_headers,
        json_body={
            "version": 4,
            "automation_mode": "manual",
            "auto_generate": False,
            "auto_publish": False,
            "require_manual_review": True,
        },
    )
    assert r_manual.status_code == 200
    assert r_manual.json()["version"] == 5

    # Centralized VF-030 duration policy sanity check.
    assert DEFAULT_SHORTS_DURATION_POLICY.min_seconds == 15
    assert DEFAULT_SHORTS_DURATION_POLICY.max_seconds == 60
    assert DEFAULT_SHORTS_DURATION_POLICY.db_min_seconds == 5
    assert DEFAULT_SHORTS_DURATION_POLICY.db_max_seconds == 600


def test_weekly_schedule_crud_validation_isolation_and_legacy_preservation(
    env: tuple[sessionmaker[Session], Session, TestClient, _MutableClock, User],
) -> None:
    factory, _db, client, clock, _admin = env
    session_id, cookies, csrf_headers = _create_authenticated_session(
        factory, client, clock
    )

    ch_a = _create_draft_channel(
        client, cookies, csrf_headers, display_name="Sched Alpha", slug="sched-alpha"
    )
    ch_b = _create_draft_channel(
        client, cookies, csrf_headers, display_name="Sched Beta", slug="sched-beta"
    )
    ch_a_id = ch_a["id"]
    ch_b_id = ch_b["id"]

    # Preserve legacy time_windows sentinel to prove PUT /schedule never touches it.
    legacy_sentinel = [{"legacy_day": "mon", "window": "09:00-11:00"}]
    with factory() as setup_db:
        cs_a = setup_db.get(ChannelSettings, uuid.UUID(ch_a_id))
        assert cs_a is not None
        cs_a.time_windows = legacy_sentinel
        setup_db.commit()

    # Unauthenticated & foreign-channel schedule requests fail closed (401 / 404).
    assert client.get(f"/api/v1/channels/{ch_a_id}/schedule").status_code == 401
    with factory() as foreign_db:
        other = User(
            id=uuid.uuid4(),
            email="other-sched@example.test",
            password_hash=_ADMIN_HASH,
            is_active=True,
            created_at=_BASE_NOW,
            updated_at=_BASE_NOW,
        )
        foreign_ch = Channel(
            id=uuid.uuid4(),
            owner_id=other.id,
            slug="foreign-sched-ch",
            display_name="Foreign Sched",
            status=ChannelStatus.DRAFT.value,
            branding_config={},
            version=1,
            created_at=_BASE_NOW,
            updated_at=_BASE_NOW,
        )
        foreign_db.add_all([other, foreign_ch])
        foreign_db.commit()
        foreign_id = str(foreign_ch.id)

    assert (
        _send(client, "GET", f"/api/v1/channels/{foreign_id}/schedule", cookies=cookies).status_code
        == 404
    )
    assert (
        _send(
            client,
            "PUT",
            f"/api/v1/channels/{foreign_id}/schedule",
            cookies=cookies,
            headers=csrf_headers,
            json_body={"version": 1, "slots": []},
        ).status_code
        == 404
    )
    # Missing CSRF on PUT returns 403.
    assert (
        _send(
            client,
            "PUT",
            f"/api/v1/channels/{ch_a_id}/schedule",
            cookies=cookies,
            headers={"Origin": _TRUSTED_ORIGIN},
            json_body={"version": 1, "slots": []},
        ).status_code
        == 403
    )

    # Background poll GET /schedule on empty schedule returns [] and does not extend session.
    clock.advance(minutes=2)
    with factory() as check_db:
        last_act_before = check_db.get(AuthSession, session_id).last_activity_at  # type: ignore[union-attr]

    r_empty = _send(
        client,
        "GET",
        f"/api/v1/channels/{ch_a_id}/schedule",
        cookies=cookies,
        headers={"X-ViralFlow-Background-Poll": "1"},
    )
    assert r_empty.status_code == 200
    assert "no-store" in r_empty.headers.get("cache-control", "")
    assert r_empty.json()["slots"] == []
    assert r_empty.json()["next_scheduled_utc"] == []
    assert r_empty.json()["quota_timezone_boundary"] == "channel_local_day"
    with factory() as check_db:
        assert (
            check_db.get(AuthSession, session_id).last_activity_at  # type: ignore[union-attr]
            == last_act_before
        )

    # Validation rejections: duplicates, >10/day, malformed times, invalid weekday, analytics impersonation.
    r_dup = _send(
        client,
        "PUT",
        f"/api/v1/channels/{ch_a_id}/schedule",
        cookies=cookies,
        headers=csrf_headers,
        json_body={
            "version": 1,
            "slots": [
                {"day_of_week": 0, "slot_time_local": "12:00", "enabled": True},
                {"day_of_week": 0, "slot_time_local": "12:00", "enabled": False},
            ],
        },
    )
    assert r_dup.status_code == 422
    assert r_dup.json()["detail"]["code"] == "duplicate_schedule_slot"

    too_many_one_day = [
        {"day_of_week": 1, "slot_time_local": f"{h:02d}:00", "enabled": True}
        for h in range(11)
    ]
    assert (
        _send(
            client,
            "PUT",
            f"/api/v1/channels/{ch_a_id}/schedule",
            cookies=cookies,
            headers=csrf_headers,
            json_body={"version": 1, "slots": too_many_one_day},
        ).status_code
        == 422
    )

    for bad_slot in (
        {"day_of_week": 7, "slot_time_local": "12:00"},
        {"day_of_week": -1, "slot_time_local": "12:00"},
        {"day_of_week": True, "slot_time_local": "12:00"},
        {"day_of_week": 0, "slot_time_local": "9:00"},
        {"day_of_week": 0, "slot_time_local": "24:00"},
        {"day_of_week": 0, "slot_time_local": "12:30:00"},
        {"day_of_week": 0, "slot_time_local": "12:00", "enabled": "yes"},
        # Prevent clients from impersonating analytics_suggested recommendations!
        {"day_of_week": 0, "slot_time_local": "12:00", "source": "analytics_suggested"},
    ):
        assert (
            _send(
                client,
                "PUT",
                f"/api/v1/channels/{ch_a_id}/schedule",
                cookies=cookies,
                headers=csrf_headers,
                json_body={"version": 1, "slots": [bad_slot]},
            ).status_code
            == 422
        ), f"Expected 422 for slot {bad_slot!r}"

    # Create out-of-order weekly schedule with multiple slots/day and a disabled slot.
    clock.advance(minutes=2)
    r_put1 = _send(
        client,
        "PUT",
        f"/api/v1/channels/{ch_a_id}/schedule",
        cookies=cookies,
        headers=csrf_headers,
        json_body={
            "version": 1,
            "schedule_optimization_enabled": True,
            "slots": [
                {"day_of_week": 4, "slot_time_local": "18:30", "enabled": True},
                {"day_of_week": 0, "slot_time_local": "19:00", "enabled": False},
                {"day_of_week": 0, "slot_time_local": "09:15", "enabled": True},
                {"day_of_week": 0, "slot_time_local": "14:00", "enabled": True},
            ],
        },
    )
    assert r_put1.status_code == 200, r_put1.text
    sched1 = r_put1.json()
    assert sched1["version"] == 2
    assert sched1["schedule_optimization_enabled"] is True
    assert [(s["day_of_week"], s["slot_time_local"], s["enabled"], s["source"]) for s in sched1["slots"]] == [
        (0, "09:15", True, "manual"),
        (0, "14:00", True, "manual"),
        (0, "19:00", False, "manual"),
        (4, "18:30", True, "manual"),
    ]
    assert len(sched1["next_scheduled_utc"]) == 7
    # Disabled 19:00 slot must never appear in previews.
    assert all(p["slot_time_local"] != "19:00" for p in sched1["next_scheduled_previews"])
    # Successful PUT extended idle session activity.
    with factory() as check_db:
        assert (
            check_db.get(AuthSession, session_id).last_activity_at  # type: ignore[union-attr]
            > last_act_before
        )
        # Legacy time_windows untouched!
        cs_check = check_db.get(ChannelSettings, uuid.UUID(ch_a_id))
        assert cs_check is not None and cs_check.time_windows == legacy_sentinel

    # Shared version conflict: stale version=1 rejected on BOTH PATCH /settings and PUT /schedule.
    assert (
        _send(
            client,
            "PATCH",
            f"/api/v1/channels/{ch_a_id}/settings",
            cookies=cookies,
            headers=csrf_headers,
            json_body={"version": 1, "language": "en-GB"},
        ).json()["detail"]["code"]
        == "version_conflict"
    )
    assert (
        _send(
            client,
            "PUT",
            f"/api/v1/channels/{ch_a_id}/schedule",
            cookies=cookies,
            headers=csrf_headers,
            json_body={"version": 1, "slots": []},
        ).json()["detail"]["code"]
        == "version_conflict"
    )

    # Atomic replacement with all-disabled slots yields empty next_scheduled_utc; Channel B remains empty.
    r_put2 = _send(
        client,
        "PUT",
        f"/api/v1/channels/{ch_a_id}/schedule",
        cookies=cookies,
        headers=csrf_headers,
        json_body={
            "version": 2,
            "slots": [{"day_of_week": 2, "slot_time_local": "10:00", "enabled": False}],
        },
    )
    assert r_put2.status_code == 200
    assert r_put2.json()["version"] == 3
    assert len(r_put2.json()["slots"]) == 1
    assert r_put2.json()["next_scheduled_utc"] == []
    # schedule_optimization_enabled preserved when omitted.
    assert r_put2.json()["schedule_optimization_enabled"] is True

    # Empty schedule replacement succeeds safely.
    r_put3 = _send(
        client,
        "PUT",
        f"/api/v1/channels/{ch_a_id}/schedule",
        cookies=cookies,
        headers=csrf_headers,
        json_body={"version": 3, "slots": []},
    )
    assert r_put3.status_code == 200
    assert r_put3.json()["version"] == 4
    assert r_put3.json()["slots"] == []
    assert r_put3.json()["next_scheduled_utc"] == []

    # Channel B schedule remains independent.
    r_b = _send(client, "GET", f"/api/v1/channels/{ch_b_id}/schedule", cookies=cookies)
    assert r_b.status_code == 200
    assert r_b.json()["version"] == 1
    assert r_b.json()["slots"] == []

    # Future analytics_suggested rows stored server-side remain distinguishable from manual slots.
    with factory() as setup_db:
        setup_db.add(
            ChannelScheduleSlot(
                id=uuid.uuid4(),
                channel_id=uuid.UUID(ch_a_id),
                day_of_week=3,
                slot_time_local=time(16, 0),
                enabled=True,
                source=ScheduleSlotSource.ANALYTICS_SUGGESTED.value,
                created_at=_BASE_NOW,
                updated_at=_BASE_NOW,
            )
        )
        setup_db.commit()
    r_analytics = _send(
        client, "GET", f"/api/v1/channels/{ch_a_id}/schedule", cookies=cookies
    )
    assert r_analytics.status_code == 200
    assert r_analytics.json()["slots"][0]["source"] == "analytics_suggested"

    # Sanitized schedule audits persisted.
    with factory() as audit_db:
        sched_audits = list(
            audit_db.execute(
                select(AuditLog)
                .where(
                    AuditLog.channel_id == uuid.UUID(ch_a_id),
                    AuditLog.action == "channel.schedule_updated",
                )
                .order_by(AuditLog.created_at.asc())
            )
            .scalars()
            .all()
        )
        assert len(sched_audits) == 3
        assert sched_audits[0].details == {
            "slot_count": 4,
            "enabled_slot_count": 3,
            "schedule_optimization_enabled": True,
            "version": 2,
        }


def test_dst_boundaries_timezone_changes_archive_and_rollback_safety(
    env: tuple[sessionmaker[Session], Session, TestClient, _MutableClock, User],
) -> None:
    factory, _db, client, clock, _admin = env
    _sid, cookies, csrf_headers = _create_authenticated_session(factory, client, clock)

    # --- 1. Pure DST spring-forward gap & fall-back repeated hour tests (America/New_York) ---
    # 2026-03-08 (Sunday, weekday=6): 02:00 EST jumps to 03:00 EDT; 02:30 does not exist.
    spring_slot = ChannelScheduleSlot(
        id=uuid.uuid4(),
        channel_id=uuid.uuid4(),
        day_of_week=6,
        slot_time_local=time(2, 30),
        enabled=True,
        source=ScheduleSlotSource.MANUAL.value,
        created_at=_BASE_NOW,
        updated_at=_BASE_NOW,
    )
    spring_previews = project_upcoming_schedule_slots(
        slots=[spring_slot],
        timezone_name="America/New_York",
        now=datetime(2026, 3, 8, 5, 0, 0, tzinfo=UTC),  # 00:00 EST on spring-forward Sunday
        max_results=2,
    )
    assert len(spring_previews) == 2
    assert spring_previews[0].scheduled_utc == datetime(2026, 3, 8, 7, 30, 0, tzinfo=UTC)
    assert spring_previews[0].dst_adjustment == "spring_forward_shifted"
    assert spring_previews[0].local_resolved_iso == "2026-03-08T03:30:00-04:00"
    # Next Sunday (2026-03-15) is normal EDT (02:30 EDT = 06:30 UTC).
    assert spring_previews[1].scheduled_utc == datetime(2026, 3, 15, 6, 30, 0, tzinfo=UTC)
    assert spring_previews[1].dst_adjustment == "none"

    # 2026-11-01 (Sunday, weekday=6): 01:30 occurs twice (05:30Z EDT fold=0, 06:30Z EST fold=1).
    # Must resolve strictly ONCE at first occurrence (fold=0 = 05:30Z), never duplicating at 06:30Z!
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
    fall_previews = project_upcoming_schedule_slots(
        slots=[fall_slot],
        timezone_name="America/New_York",
        now=datetime(2026, 11, 1, 4, 0, 0, tzinfo=UTC),  # 00:00 EDT on fall-back Sunday
        max_results=2,
    )
    assert len(fall_previews) == 2
    assert fall_previews[0].scheduled_utc == datetime(2026, 11, 1, 5, 30, 0, tzinfo=UTC)
    assert fall_previews[0].dst_adjustment == "fall_back_first_occurrence"
    assert fall_previews[0].local_resolved_iso == "2026-11-01T01:30:00-04:00"
    # Second result must be the FOLLOWING Sunday (2026-11-08 01:30 EST = 06:30Z), NOT 2026-11-01 06:30Z!
    assert fall_previews[1].scheduled_utc == datetime(2026, 11, 8, 6, 30, 0, tzinfo=UTC)
    assert fall_previews[1].dst_adjustment == "none"

    # --- 2. Timezone change immediately updates UTC schedule previews without losing local slots ---
    ch = _create_draft_channel(
        client, cookies, csrf_headers, display_name="Timezone Brand", slug="timezone-brand"
    )
    ch_id = ch["id"]
    assert (
        _send(
            client,
            "PATCH",
            f"/api/v1/channels/{ch_id}/settings",
            cookies=cookies,
            headers=csrf_headers,
            json_body={"version": 1, "timezone": "America/New_York"},
        ).status_code
        == 200
    )
    r_put = _send(
        client,
        "PUT",
        f"/api/v1/channels/{ch_id}/schedule",
        cookies=cookies,
        headers=csrf_headers,
        json_body={
            "version": 2,
            "slots": [{"day_of_week": 0, "slot_time_local": "12:00", "enabled": True}],
        },
    )
    assert r_put.status_code == 200
    ny_first_utc = r_put.json()["next_scheduled_utc"][0]  # 12:00 EST -> 17:00Z
    assert ny_first_utc.endswith("T17:00:00Z")

    # Change timezone to Asia/Colombo (UTC+05:30): local 12:00 now projects to 06:30Z.
    assert (
        _send(
            client,
            "PATCH",
            f"/api/v1/channels/{ch_id}/settings",
            cookies=cookies,
            headers=csrf_headers,
            json_body={"version": 3, "timezone": "Asia/Colombo"},
        ).status_code
        == 200
    )
    r_colombo = _send(client, "GET", f"/api/v1/channels/{ch_id}/schedule", cookies=cookies)
    assert r_colombo.status_code == 200
    assert r_colombo.json()["timezone"] == "Asia/Colombo"
    assert r_colombo.json()["slots"][0]["slot_time_local"] == "12:00"
    assert r_colombo.json()["next_scheduled_utc"][0].endswith("T06:30:00Z")

    # --- 3. Commit failure on PUT /schedule rolls back slot deletion/insertion & audit completely ---
    with patch.object(
        Session,
        "commit",
        side_effect=OperationalError("COMMIT", {}, Exception("simulated schedule commit failure")),
    ):
        r_fail = _send(
            client,
            "PUT",
            f"/api/v1/channels/{ch_id}/schedule",
            cookies=cookies,
            headers=csrf_headers,
            json_body={"version": 4, "slots": []},
        )
    assert r_fail.status_code == 503
    r_after_fail = _send(client, "GET", f"/api/v1/channels/{ch_id}/schedule", cookies=cookies)
    assert r_after_fail.status_code == 200
    assert r_after_fail.json()["version"] == 4
    assert len(r_after_fail.json()["slots"]) == 1

    # --- 4. Archived channel blocks PUT /schedule and yields empty next_scheduled_utc ---
    assert (
        _send(
            client,
            "POST",
            f"/api/v1/channels/{ch_id}/archive",
            cookies=cookies,
            headers=csrf_headers,
            json_body={"version": 1},
        ).status_code
        == 200
    )
    r_arch_get = _send(client, "GET", f"/api/v1/channels/{ch_id}/schedule", cookies=cookies)
    assert r_arch_get.status_code == 200
    assert r_arch_get.json()["next_scheduled_utc"] == []
    assert "channel_archived" in r_arch_get.json()["execution_readiness"]["blocking_reasons"]

    r_arch_put = _send(
        client,
        "PUT",
        f"/api/v1/channels/{ch_id}/schedule",
        cookies=cookies,
        headers=csrf_headers,
        json_body={"version": 4, "slots": []},
    )
    assert r_arch_put.status_code == 409
    assert r_arch_put.json()["detail"]["code"] == "channel_archived"
