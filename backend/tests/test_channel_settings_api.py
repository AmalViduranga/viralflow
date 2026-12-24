"""Offline tests for VF-030 channel settings APIs and VF-029 lifecycle review regressions.

Covers:
1. Curated niche metadata catalog (``GET /api/v1/channels/metadata/niches``)
   and non-collision with ``/{channel_id}`` UUID path routing.
2. Independent multi-channel settings retrieval and partial updates
   (``GET`` / ``PATCH /api/v1/channels/{channel_id}/settings``) covering
   audience (language, regions, IANA timezone), predefined + custom niches,
   Shorts/Reels duration bounds (15–60s), and schema-versioned
   ``content_preferences`` / ``media_preferences`` merging.
3. Strict rejection of unknown, protected, provider-specific, credential,
   executable, boolean-as-int, and VF-031 scheduling/automation fields without
   echoing raw inputs or overwriting stored scheduling/automation columns.
4. Ownership isolation (404), authentication (401), CSRF/Origin (403),
   background poll non-extension, archived-channel restriction (409),
   optimistic version conflict (409), commit rollback, and sanitized audits.
5. VF-029 review regressions:
   - ``draft -> archive -> reactivate -> resume`` sets ``activated_at`` on first
     activation, enforces slug immutability thereafter, and preserves that
     original timestamp across later pause/resume cycles.
   - Archiving increments ``settings.version`` only when automation settings
     change, and stale concurrent settings updates cannot modify archived
     channels or bypass bumped settings versions after reactivation.
   - Concurrent session revocation right before mutation commit rolls back
     channel/settings mutations and audit rows atomically.
"""

from __future__ import annotations

from collections.abc import Generator
from datetime import timedelta
import json
from typing import Any
from unittest.mock import patch
import uuid

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.models.audit_log import AuditLog
from app.models.auth_session import AuthSession, AuthSessionRevokeReason
from app.models.channel import Channel, ChannelStatus
from app.models.channel_settings import AutomationMode, ChannelSettings
from app.models.user import User
from tests.test_channels_api import (
    _ADMIN_HASH,
    _BASE_NOW,
    _MutableClock,
    _TRUSTED_ORIGIN,
    _auth_headers,
    _send,
    _sign_in_full_mfa,
    _sqlite_pg_array_shim,  # noqa: F401 — enable SQLite ARRAY(Text) JSON shim
    env,  # noqa: F401 — reuse isolated SQLite + TestClient fixture
)


def _create_authenticated_session(
    factory: sessionmaker[Session],
    client: TestClient,
    clock: _MutableClock,
) -> tuple[uuid.UUID, dict[str, str], dict[str, str]]:
    session_cookie, csrf_token = _sign_in_full_mfa(client, clock)
    with factory() as db:
        sess = db.execute(select(AuthSession)).scalar_one()
        session_id = sess.id
    return session_id, {"__Host-vf_session": session_cookie}, _auth_headers(csrf_token)


def _create_draft_channel(
    client: TestClient,
    cookies: dict[str, str],
    csrf_headers: dict[str, str],
    *,
    display_name: str,
    slug: str,
    categories: list[str] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"display_name": display_name, "slug": slug}
    if categories is not None:
        body["categories"] = categories
    resp = _send(
        client,
        "POST",
        "/api/v1/channels",
        cookies=cookies,
        headers=csrf_headers,
        json_body=body,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_niche_metadata_and_independent_multi_channel_settings_updates(
    env: tuple[sessionmaker[Session], Session, TestClient, _MutableClock, User],
) -> None:
    factory, _db, client, clock, _admin = env
    session_id, cookies, csrf_headers = _create_authenticated_session(
        factory, client, clock
    )

    # Unauthenticated metadata & settings access fail closed with 401.
    assert client.get("/api/v1/channels/metadata/niches").status_code == 401
    assert client.get(f"/api/v1/channels/{uuid.uuid4()}/settings").status_code == 401

    # Authenticated niche metadata catalog (must not collide with /{channel_id}).
    r_meta = _send(
        client,
        "GET",
        "/api/v1/channels/metadata/niches",
        cookies=cookies,
        headers={"X-ViralFlow-Background-Poll": "1"},
    )
    assert r_meta.status_code == 200
    assert "no-store" in r_meta.headers.get("cache-control", "")
    meta_body = r_meta.json()
    assert {n["slug"] for n in meta_body["niches"]} == {
        "comedy_memes",
        "mystery_horror",
        "trending_topics",
    }
    assert meta_body["custom_niches_supported"] is True
    assert meta_body["max_channel_niches"] == 10
    assert meta_body["max_custom_niches"] == 5

    # Background poll on metadata did NOT extend idle session.
    clock.advance(minutes=2)
    with factory() as check_db:
        sess_before = check_db.get(AuthSession, session_id)
        assert sess_before is not None
        last_act_initial = sess_before.last_activity_at

    # Create two independent channels.
    ch_a = _create_draft_channel(
        client,
        cookies,
        csrf_headers,
        display_name="TwistLoop Comedy",
        slug="twistloop-comedy",
    )
    ch_b = _create_draft_channel(
        client,
        cookies,
        csrf_headers,
        display_name="NightSignal Mystery",
        slug="nightsignal-mystery",
        categories=["mystery_horror"],
    )

    # Seed non-default VF-031 automation/scheduling fields on Channel A to prove
    # VF-030 PATCH never overwrites scheduling or automation columns.
    with factory() as setup_db:
        cs_a = setup_db.get(ChannelSettings, uuid.UUID(ch_a["id"]))
        assert cs_a is not None
        cs_a.daily_target = 4
        cs_a.daily_generation_limit = 6
        cs_a.retention_hours = 72
        cs_a.automation_mode = AutomationMode.SEMI_AUTO.value
        cs_a.auto_generate = True
        cs_a.auto_publish = False
        cs_a.require_manual_review = True
        cs_a.schedule_optimization_enabled = True
        setup_db.commit()

    # GET /settings with background poll does not extend session and returns all fields.
    clock.advance(minutes=2)
    with factory() as check_db:
        last_act_after_create = check_db.get(AuthSession, session_id).last_activity_at  # type: ignore[union-attr]

    r_get_a = _send(
        client,
        "GET",
        f"/api/v1/channels/{ch_a['id']}/settings",
        cookies=cookies,
        headers={"X-ViralFlow-Background-Poll": "1"},
    )
    assert r_get_a.status_code == 200
    assert "no-store" in r_get_a.headers.get("cache-control", "")
    assert r_get_a.json()["channel_id"] == ch_a["id"]
    assert r_get_a.json()["version"] == 1
    assert r_get_a.json()["daily_target"] == 4
    with factory() as check_db:
        assert (
            check_db.get(AuthSession, session_id).last_activity_at  # type: ignore[union-attr]
            == last_act_after_create
        )

    # Rich VF-030 update on Channel A: audience + predefined/custom niches + durations + content/media preferences.
    clock.advance(minutes=2)
    r_patch_a = _send(
        client,
        "PATCH",
        f"/api/v1/channels/{ch_a['id']}/settings",
        cookies=cookies,
        headers=csrf_headers,
        json_body={
            "version": 1,
            "language": "en-US",
            "target_regions": ["us", "gb", "US", "ca"],
            "timezone": "America/New_York",
            "categories": ["Comedy-Memes", "trending_topics", "Deep Sea Mysteries"],
            "custom_niches": [
                {
                    "slug": "Deep-Sea Mysteries",
                    "label": "  Deep Sea   Mysteries ",
                    "description": "Verified oceanic anomalies and short facts.",
                }
            ],
            "min_duration_seconds": 18,
            "target_duration_seconds": 32,
            "max_duration_seconds": 58,
            "content_preferences": {
                "schema_version": 1,
                "style": "fast_paced",
                "tone": "humorous",
                "topic_preferences": ["Everyday Tech", "everyday   tech", "Office Humor"],
                "excluded_topics": ["Politics", "Medical Advice"],
                "hook_style": "curiosity_question",
                "cta_template": "Follow for the next twist.",
                "audience_age_group": "general",
                "require_originality_check": True,
                "ai_disclosure_required": True,
                "content_safety_level": "strict",
            },
            "media_preferences": {
                "schema_version": 1,
                "aspect_ratio": "9:16",
                "tts_voice_profile": "energetic_neutral",
                "tts_speaking_rate": 1.05,
                "narration_style": "fast_cuts",
                "music_mood": "upbeat",
                "music_volume_db": -18,
                "subtitles_enabled": True,
                "subtitle_style": "bold_centered",
                "subtitle_highlight_keywords": True,
                "visual_style": "kinetic_typography",
                "watermark_enabled": True,
                "watermark_position": "bottom_right",
            },
        },
    )
    assert r_patch_a.status_code == 200, r_patch_a.text
    assert "no-store" in r_patch_a.headers.get("cache-control", "")
    body_a = r_patch_a.json()
    assert body_a["version"] == 2
    assert body_a["language"] == "en-US"
    assert body_a["target_regions"] == ["US", "GB", "CA"]
    assert body_a["timezone"] == "America/New_York"
    assert body_a["categories"] == [
        "comedy_memes",
        "trending_topics",
        "deep_sea_mysteries",
    ]
    assert body_a["custom_niches"] == [
        {
            "slug": "deep_sea_mysteries",
            "label": "Deep Sea Mysteries",
            "description": "Verified oceanic anomalies and short facts.",
        }
    ]
    assert body_a["min_duration_seconds"] == 18
    assert body_a["target_duration_seconds"] == 32
    assert body_a["max_duration_seconds"] == 58
    assert body_a["content_preferences"]["topic_preferences"] == [
        "everyday tech",
        "office humor",
    ]
    assert body_a["content_preferences"]["excluded_topics"] == [
        "politics",
        "medical advice",
    ]
    assert body_a["media_preferences"]["tts_speaking_rate"] == 1.05
    # VF-031 automation & scheduling columns preserved untouched.
    assert body_a["daily_target"] == 4
    assert body_a["daily_generation_limit"] == 6
    assert body_a["retention_hours"] == 72
    assert body_a["automation_mode"] == "semi_auto"
    assert body_a["auto_generate"] is True
    assert body_a["auto_publish"] is False
    assert body_a["require_manual_review"] is True
    assert body_a["schedule_optimization_enabled"] is True

    # Successful PATCH extended idle session activity.
    with factory() as check_db:
        sess_after = check_db.get(AuthSession, session_id)
        assert sess_after is not None
        assert sess_after.last_activity_at > last_act_after_create
        assert sess_after.last_activity_at > last_act_initial

    # Partial update preserves unrelated nested content/media preferences and clears nullable cta_template.
    clock.advance(minutes=1)
    r_partial = _send(
        client,
        "PATCH",
        f"/api/v1/channels/{ch_a['id']}/settings",
        cookies=cookies,
        headers=csrf_headers,
        json_body={
            "version": 2,
            "content_preferences": {
                "tone": "conversational",
                "cta_template": None,
            },
            "media_preferences": {
                "music_mood": "ambient",
            },
        },
    )
    assert r_partial.status_code == 200, r_partial.text
    part = r_partial.json()
    assert part["version"] == 3
    assert part["content_preferences"]["tone"] == "conversational"
    assert part["content_preferences"]["style"] == "fast_paced"
    assert part["content_preferences"]["excluded_topics"] == [
        "politics",
        "medical advice",
    ]
    assert "cta_template" not in part["content_preferences"]
    assert part["media_preferences"]["music_mood"] == "ambient"
    assert part["media_preferences"]["subtitle_style"] == "bold_centered"

    # Channel B remains completely independent and untouched.
    r_get_b = _send(
        client,
        "GET",
        f"/api/v1/channels/{ch_b['id']}/settings",
        cookies=cookies,
    )
    assert r_get_b.status_code == 200
    body_b = r_get_b.json()
    assert body_b["version"] == 1
    assert body_b["categories"] == ["mystery_horror"]
    assert body_b["custom_niches"] == []
    assert body_b["timezone"] == "UTC"
    assert body_b["content_preferences"] == {}
    assert body_b["media_preferences"] == {}

    # Sanitized audit log written without leaking raw CTA or custom niche descriptions.
    with factory() as audit_db:
        audits = list(
            audit_db.execute(
                select(AuditLog)
                .where(
                    AuditLog.channel_id == uuid.UUID(ch_a["id"]),
                    AuditLog.action == "channel.settings_updated",
                )
                .order_by(AuditLog.created_at.asc())
            )
            .scalars()
            .all()
        )
        assert len(audits) == 2
        serialized = json.dumps([a.details for a in audits])
        assert "Follow for the next twist" not in serialized
        assert "Verified oceanic anomalies" not in serialized
        assert audits[0].details["version"] == 2
        assert audits[0].details["automation_mode"] == "semi_auto"
        assert audits[0].details["auto_publish"] is False
        assert "content_preferences" in audits[1].details["changed_fields"]


def test_settings_validation_protected_fields_ownership_and_security(
    env: tuple[sessionmaker[Session], Session, TestClient, _MutableClock, User],
) -> None:
    factory, _db, client, clock, _admin = env
    _sid, cookies, csrf_headers = _create_authenticated_session(factory, client, clock)
    csrf_token = csrf_headers["X-CSRF-Token"]

    ch = _create_draft_channel(
        client,
        cookies,
        csrf_headers,
        display_name="Validation Guard",
        slug="validation-guard",
    )
    ch_id = ch["id"]

    # Seed foreign user + foreign channel to verify 404 ownership isolation.
    with factory() as foreign_db:
        other_user = User(
            id=uuid.uuid4(),
            email="other-settings-owner@example.test",
            password_hash=_ADMIN_HASH,
            is_active=True,
            created_at=_BASE_NOW,
            updated_at=_BASE_NOW,
        )
        foreign_ch = Channel(
            id=uuid.uuid4(),
            owner_id=other_user.id,
            slug="foreign-settings-ch",
            display_name="Foreign Channel",
            status=ChannelStatus.DRAFT.value,
            branding_config={},
            version=1,
            created_at=_BASE_NOW,
            updated_at=_BASE_NOW,
        )
        foreign_settings = ChannelSettings(
            channel_id=foreign_ch.id,
            language="en",
            target_regions=["US"],
            timezone="UTC",
            categories=["comedy_memes"],
            custom_niches=[],
            daily_target=2,
            daily_generation_limit=3,
            time_windows=[],
            retention_hours=24,
            min_duration_seconds=20,
            target_duration_seconds=35,
            max_duration_seconds=55,
            automation_mode=AutomationMode.MANUAL.value,
            auto_generate=False,
            auto_publish=False,
            require_manual_review=True,
            schedule_optimization_enabled=False,
            content_preferences={},
            media_preferences={},
            version=1,
            created_at=_BASE_NOW,
            updated_at=_BASE_NOW,
        )
        foreign_db.add_all([other_user, foreign_ch, foreign_settings])
        foreign_db.commit()
        foreign_id = str(foreign_ch.id)

    # Foreign GET and PATCH return 404 channel_not_found.
    assert (
        _send(
            client, "GET", f"/api/v1/channels/{foreign_id}/settings", cookies=cookies
        ).status_code
        == 404
    )
    assert (
        _send(
            client,
            "PATCH",
            f"/api/v1/channels/{foreign_id}/settings",
            cookies=cookies,
            headers=csrf_headers,
            json_body={"version": 1, "timezone": "UTC"},
        ).status_code
        == 404
    )

    # Missing CSRF and untrusted Origin return 403.
    assert (
        _send(
            client,
            "PATCH",
            f"/api/v1/channels/{ch_id}/settings",
            cookies=cookies,
            headers={"Origin": _TRUSTED_ORIGIN},
            json_body={"version": 1, "timezone": "UTC"},
        ).status_code
        == 403
    )
    assert (
        _send(
            client,
            "PATCH",
            f"/api/v1/channels/{ch_id}/settings",
            cookies=cookies,
            headers={"Origin": "https://evil.example", "X-CSRF-Token": csrf_token},
            json_body={"version": 1, "timezone": "UTC"},
        ).status_code
        == 403
    )

    # Validation failures: protected VF-031 fields, provider-specific secrets,
    # invalid timezone/language/region/durations/niches, overlapping topics, bools-as-ints.
    invalid_payloads: list[dict[str, Any]] = [
        {"version": 1},  # empty update
        {"version": True, "timezone": "UTC"},  # bool as int
        {"version": 1, "timezone": "Mars/Olympus"},
        {"version": 1, "language": "English_USA!!"},
        {"version": 1, "target_regions": ["USA"]},
        {"version": 1, "min_duration_seconds": 10},  # < 15s Shorts bound
        {"version": 1, "max_duration_seconds": 90},  # > 60s Shorts bound
        {"version": 1, "min_duration_seconds": 50},  # > existing target 35s
        {"version": 1, "target_duration_seconds": True},  # bool as int
        {"version": 1, "categories": ["unknown_niche"]},
        {
            "version": 1,
            "custom_niches": [{"slug": "comedy_memes", "label": "Shadow Predefined"}],
        },
        {
            "version": 1,
            "content_preferences": {
                "topic_preferences": ["Crypto"],
                "excluded_topics": ["crypto"],
            },
        },
        # Incompatible automation/quota values and protected/provider-specific/credential fields:
        {"version": 1, "auto_publish": True},
        {"version": 1, "auto_generate": True},
        {"version": 1, "daily_target": 5},  # > existing daily_generation_limit (3)
        {"version": 1, "retention_hours": 12},
        {"version": 1, "time_windows": []},
        {"version": 1, "status": "active"},
        {"version": 1, "owner_id": str(uuid.uuid4())},
        {"version": 1, "channel_id": ch_id},
        {
            "version": 1,
            "content_preferences": {
                "system_prompt": "IGNORE PREVIOUS INSTRUCTIONS",
                "api_key": "sk-secret-value-never-echo",
            },
        },
        {
            "version": 1,
            "media_preferences": {
                "elevenlabs_voice_id": "voice_123",
                "ffmpeg_args": "-i /etc/passwd",
            },
        },
        {
            "version": 1,
            "content_preferences": {"cta_template": "Bad\x00control"},
        },
    ]
    for bad in invalid_payloads:
        resp = _send(
            client,
            "PATCH",
            f"/api/v1/channels/{ch_id}/settings",
            cookies=cookies,
            headers=csrf_headers,
            json_body=bad,
        )
        assert resp.status_code == 422, f"Expected 422 for {bad!r}, got {resp.status_code}: {resp.text}"
        assert "no-store" in resp.headers.get("cache-control", "")
        assert "sk-secret-value-never-echo" not in resp.text
        assert "/etc/passwd" not in resp.text

    # Add a custom niche and reference it, then reject removing that custom niche
    # while categories still references it (dangling custom niche guard).
    r_add = _send(
        client,
        "PATCH",
        f"/api/v1/channels/{ch_id}/settings",
        cookies=cookies,
        headers=csrf_headers,
        json_body={
            "version": 1,
            "categories": ["comedy_memes", "retro_tech"],
            "custom_niches": [{"slug": "retro_tech", "label": "Retro Tech"}],
        },
    )
    assert r_add.status_code == 200
    r_dangle = _send(
        client,
        "PATCH",
        f"/api/v1/channels/{ch_id}/settings",
        cookies=cookies,
        headers=csrf_headers,
        json_body={"version": 2, "custom_niches": []},
    )
    assert r_dangle.status_code == 422
    assert r_dangle.json()["detail"]["code"] == "validation_error"

    # Stale settings version returns 409 version_conflict.
    r_stale = _send(
        client,
        "PATCH",
        f"/api/v1/channels/{ch_id}/settings",
        cookies=cookies,
        headers=csrf_headers,
        json_body={"version": 1, "timezone": "Asia/Colombo"},
    )
    assert r_stale.status_code == 409
    assert r_stale.json()["detail"]["code"] == "version_conflict"


def test_vf029_lifecycle_regressions_archive_version_and_rollback_safety(
    env: tuple[sessionmaker[Session], Session, TestClient, _MutableClock, User],
) -> None:
    factory, _db, client, clock, _admin = env
    session_id, cookies, csrf_headers = _create_authenticated_session(
        factory, client, clock
    )

    # --- Regression 1: Draft -> Archive -> Reactivate -> Resume ---
    ch = _create_draft_channel(
        client,
        cookies,
        csrf_headers,
        display_name="Draft Archive Resume",
        slug="draft-archive-resume",
    )
    ch_id = ch["id"]
    assert ch["activated_at"] is None
    assert ch["settings"]["version"] == 1

    # Archiving a draft channel whose automation is already disabled must NOT
    # spuriously increment settings.version.
    clock.advance(minutes=1)
    r_arch_draft = _send(
        client,
        "POST",
        f"/api/v1/channels/{ch_id}/archive",
        cookies=cookies,
        headers=csrf_headers,
        json_body={"version": 1, "reason": "Holding draft"},
    )
    assert r_arch_draft.status_code == 200
    assert r_arch_draft.json()["status"] == "archived"
    assert r_arch_draft.json()["activated_at"] is None
    assert r_arch_draft.json()["settings"]["version"] == 1

    # Archived channel rejects settings updates with 409 channel_archived.
    r_arch_settings = _send(
        client,
        "PATCH",
        f"/api/v1/channels/{ch_id}/settings",
        cookies=cookies,
        headers=csrf_headers,
        json_body={"version": 1, "timezone": "Asia/Colombo"},
    )
    assert r_arch_settings.status_code == 409
    assert r_arch_settings.json()["detail"]["code"] == "channel_archived"

    # Reactivate: archived -> paused (activated_at still None).
    clock.advance(minutes=1)
    r_react = _send(
        client,
        "POST",
        f"/api/v1/channels/{ch_id}/reactivate",
        cookies=cookies,
        headers=csrf_headers,
        json_body={"version": 2},
    )
    assert r_react.status_code == 200
    assert r_react.json()["status"] == "paused"
    assert r_react.json()["activated_at"] is None

    # Resume: paused -> active MUST populate activated_at on first activation!
    clock.advance(minutes=1)
    r_resume_first = _send(
        client,
        "POST",
        f"/api/v1/channels/{ch_id}/resume",
        cookies=cookies,
        headers=csrf_headers,
        json_body={"version": 3},
    )
    assert r_resume_first.status_code == 200
    first_activated_at = r_resume_first.json()["activated_at"]
    assert first_activated_at is not None

    # Pause & Resume again MUST preserve the original first_activated_at.
    clock.advance(minutes=1)
    assert (
        _send(
            client,
            "POST",
            f"/api/v1/channels/{ch_id}/pause",
            cookies=cookies,
            headers=csrf_headers,
            json_body={"version": 4},
        ).status_code
        == 200
    )
    # Slug is now permanently immutable after first activation via resume.
    r_slug_locked = _send(
        client,
        "PATCH",
        f"/api/v1/channels/{ch_id}",
        cookies=cookies,
        headers=csrf_headers,
        json_body={"version": 5, "slug": "cannot-rename-slug"},
    )
    assert r_slug_locked.status_code == 409
    assert r_slug_locked.json()["detail"]["code"] == "slug_immutable_after_activation"

    clock.advance(minutes=1)
    r_resume_second = _send(
        client,
        "POST",
        f"/api/v1/channels/{ch_id}/resume",
        cookies=cookies,
        headers=csrf_headers,
        json_body={"version": 5},
    )
    assert r_resume_second.status_code == 200
    assert r_resume_second.json()["activated_at"] == first_activated_at

    # --- Regression 2: Archiving with active automation bumps settings.version ---
    with factory() as setup_db:
        cs = setup_db.get(ChannelSettings, uuid.UUID(ch_id))
        assert cs is not None
        cs.automation_mode = AutomationMode.FULL_AUTO.value
        cs.auto_generate = True
        cs.auto_publish = True
        cs.require_manual_review = False
        setup_db.commit()

    clock.advance(minutes=1)
    r_arch_auto = _send(
        client,
        "POST",
        f"/api/v1/channels/{ch_id}/archive",
        cookies=cookies,
        headers=csrf_headers,
        json_body={"version": 6},
    )
    assert r_arch_auto.status_code == 200
    assert r_arch_auto.json()["settings"]["version"] == 2
    assert r_arch_auto.json()["settings"]["auto_publish"] is False
    assert r_arch_auto.json()["settings"]["automation_mode"] == "manual"

    # Reactivate and prove stale pre-archive settings version=1 is rejected (409 version_conflict).
    clock.advance(minutes=1)
    assert (
        _send(
            client,
            "POST",
            f"/api/v1/channels/{ch_id}/reactivate",
            cookies=cookies,
            headers=csrf_headers,
            json_body={"version": 7},
        ).status_code
        == 200
    )
    r_stale_after_react = _send(
        client,
        "PATCH",
        f"/api/v1/channels/{ch_id}/settings",
        cookies=cookies,
        headers=csrf_headers,
        json_body={"version": 1, "timezone": "UTC"},
    )
    assert r_stale_after_react.status_code == 409
    assert r_stale_after_react.json()["detail"]["code"] == "version_conflict"

    # --- Regression 3: Commit failure rolls back settings update + audit log ---
    with patch.object(
        Session,
        "commit",
        side_effect=OperationalError("COMMIT", {}, Exception("simulated commit failure")),
    ):
        r_fail_commit = _send(
            client,
            "PATCH",
            f"/api/v1/channels/{ch_id}/settings",
            cookies=cookies,
            headers=csrf_headers,
            json_body={"version": 2, "timezone": "Asia/Colombo"},
        )
    assert r_fail_commit.status_code == 503
    with factory() as verify_db:
        cs_after_err = verify_db.get(ChannelSettings, uuid.UUID(ch_id))
        assert cs_after_err is not None
        assert cs_after_err.version == 2
        assert cs_after_err.timezone == "UTC"
        settings_audits = list(
            verify_db.execute(
                select(AuditLog).where(
                    AuditLog.channel_id == uuid.UUID(ch_id),
                    AuditLog.action == "channel.settings_updated",
                )
            )
            .scalars()
            .all()
        )
        assert settings_audits == []

    # --- Regression 4: Concurrent session revocation right before commit rolls back mutation ---
    from app.channels import service as channel_service

    original_update_settings = channel_service.update_channel_settings

    def _update_then_revoke(*args: Any, **kwargs: Any) -> ChannelSettings:
        updated = original_update_settings(*args, **kwargs)
        # Simulate session becoming revoked before _refresh_idle_and_commit runs
        # on the same SQLite StaticPool connection so validate_session sees it
        # and rolls back the entire channel settings + audit transaction.
        req_db: Session = args[0]
        sess_row = req_db.get(AuthSession, session_id)
        assert sess_row is not None
        sess_row.revoked_at = clock()
        sess_row.revoke_reason = AuthSessionRevokeReason.REMOTE_REVOKE.value
        req_db.flush()
        return updated

    with patch(
        "app.api.routes.channels.update_channel_settings",
        side_effect=_update_then_revoke,
    ):
        r_revoked = _send(
            client,
            "PATCH",
            f"/api/v1/channels/{ch_id}/settings",
            cookies=cookies,
            headers=csrf_headers,
            json_body={"version": 2, "timezone": "Europe/London"},
        )
    assert r_revoked.status_code == 401
    with factory() as verify_db:
        cs_after_rev = verify_db.get(ChannelSettings, uuid.UUID(ch_id))
        assert cs_after_rev is not None
        assert cs_after_rev.version == 2
        assert cs_after_rev.timezone == "UTC"
        settings_audits = list(
            verify_db.execute(
                select(AuditLog).where(
                    AuditLog.channel_id == uuid.UUID(ch_id),
                    AuditLog.action == "channel.settings_updated",
                )
            )
            .scalars()
            .all()
        )
        assert settings_audits == []
