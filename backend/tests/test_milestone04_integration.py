"""VF-036 Milestone 04 end-to-end backend channel workflow & regression tests.

Runs offline against an isolated in-memory SQLite database through the full
FastAPI application (real MFA session cookies, Origin + session-bound CSRF
protection, no-store headers, and SQLAlchemy persistence; never touches Neon
or real .env secrets). Complements the real PostgreSQL 17 migration and
16-scenario concurrency suites in CI.
"""

from __future__ import annotations

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.models.user import User
from tests.test_channel_settings_api import _create_authenticated_session
from tests.test_channels_api import (
    _MutableClock,
    _send,
    _sqlite_pg_array_shim,  # noqa: F401
    env,  # noqa: F401
)


def test_vf036_full_8_stage_wizard_lifecycle_shared_version_conflict_and_reactivation_safety(
    env: tuple[sessionmaker[Session], Session, TestClient, _MutableClock, User],
) -> None:
    """Exercise all 8 wizard stages, full lifecycle chain, shared version conflict, and safe reactivation."""
    factory, _db, client, clock, _admin = env
    _session_id, cookies, csrf_headers = _create_authenticated_session(
        factory, client, clock
    )

    # Stage 1: Create draft channel with safe defaults.
    created_resp = _send(
        client,
        "POST",
        "/api/v1/channels",
        cookies=cookies,
        headers=csrf_headers,
        json_body={
            "display_name": "TwistLoop Studio",
            "slug": "twistloop-studio",
            "description": "Original fast-paced comedy shorts.",
            "branding_config": {"tagline": "Quick twists.", "accent_color": "#7443EE"},
        },
    )
    assert created_resp.status_code == 201, created_resp.text
    assert "no-store" in created_resp.headers.get("cache-control", "")
    ch = created_resp.json()
    ch_id = ch["id"]
    assert ch["status"] == "draft"
    assert ch["settings"]["automation_mode"] == "manual"
    assert ch["settings"]["auto_generate"] is False
    assert ch["settings"]["auto_publish"] is False
    assert ch["settings"]["require_manual_review"] is True

    # Stages 2-5: Audience, Content, Video Style, Automation updates advance shared settings version.
    clock.advance(minutes=1)
    s2 = _send(
        client,
        "PATCH",
        f"/api/v1/channels/{ch_id}/settings",
        cookies=cookies,
        headers=csrf_headers,
        json_body={
            "version": 1,
            "language": "en",
            "target_regions": ["US", "GB"],
            "timezone": "America/New_York",
            "categories": ["comedy_memes", "smart_skits"],
            "custom_niches": [{"slug": "smart_skits", "label": "Smart Skits"}],
            "min_duration_seconds": 20,
            "target_duration_seconds": 35,
            "max_duration_seconds": 55,
            "automation_mode": "semi_auto",
            "auto_generate": True,
            "auto_publish": False,
            "require_manual_review": True,
            "daily_target": 2,
            "daily_generation_limit": 4,
            "schedule_optimization_enabled": True,
        },
    )
    assert s2.status_code == 200, s2.text
    assert s2.json()["version"] == 2

    # Stale settings version rejected on PUT /schedule (shared optimistic version).
    stale_sched = _send(
        client,
        "PUT",
        f"/api/v1/channels/{ch_id}/schedule",
        cookies=cookies,
        headers=csrf_headers,
        json_body={
            "version": 1,
            "slots": [{"day_of_week": 0, "slot_time_local": "12:00", "enabled": True}],
        },
    )
    assert stale_sched.status_code == 409
    assert stale_sched.json()["detail"]["code"] == "version_conflict"

    # Stage 6: Valid PUT /schedule advances shared version to 3.
    clock.advance(minutes=1)
    sched_resp = _send(
        client,
        "PUT",
        f"/api/v1/channels/{ch_id}/schedule",
        cookies=cookies,
        headers=csrf_headers,
        json_body={
            "version": 2,
            "slots": [
                {"day_of_week": 0, "slot_time_local": "12:00", "enabled": True},
                {"day_of_week": 2, "slot_time_local": "18:30", "enabled": True},
            ],
        },
    )
    assert sched_resp.status_code == 200, sched_resp.text
    sched_data = sched_resp.json()
    assert sched_data["version"] == 3
    assert len(sched_data["next_scheduled_previews"]) >= 2

    # Stage 7: Independent YouTube Shorts & Facebook Reels destinations (strictly pending).
    clock.advance(minutes=1)
    yt_resp = _send(
        client,
        "POST",
        f"/api/v1/channels/{ch_id}/destinations",
        cookies=cookies,
        headers=csrf_headers,
        json_body={
            "platform": "youtube",
            "display_name": "TwistLoop YouTube",
            "external_handle": "@twistloop",
            "daily_publish_limit": 2,
            "platform_config": {
                "schema_version": 1,
                "default_privacy": "private",
                "made_for_kids": False,
                "notify_subscribers": True,
                "allow_comments": True,
                "default_category_id": "23",
            },
        },
    )
    assert yt_resp.status_code == 201, yt_resp.text
    assert yt_resp.json()["status"] == "pending"
    assert yt_resp.json()["oauth_connected"] is False
    assert "credential_ref" not in yt_resp.json()

    fb_resp = _send(
        client,
        "POST",
        f"/api/v1/channels/{ch_id}/destinations",
        cookies=cookies,
        headers=csrf_headers,
        json_body={
            "platform": "facebook",
            "display_name": "TwistLoop Facebook",
            "daily_publish_limit": 2,
            "platform_config": {
                "schema_version": 1,
                "default_privacy": "private",
                "allow_comments": True,
                "allow_remix": True,
                "crosspost_to_feed": False,
            },
        },
    )
    assert fb_resp.status_code == 201, fb_resp.text
    assert fb_resp.json()["status"] == "pending"

    # Stage 8: Full lifecycle chain: draft -> activate -> pause -> resume -> archive -> reactivate.
    clock.advance(minutes=1)
    act = _send(
        client,
        "POST",
        f"/api/v1/channels/{ch_id}/activate",
        cookies=cookies,
        headers=csrf_headers,
        json_body={"version": 1},
    )
    assert act.status_code == 200, act.text
    assert act.json()["status"] == "active"
    assert act.json()["activated_at"] is not None

    # Slug is permanently immutable after first activation.
    slug_attempt = _send(
        client,
        "PATCH",
        f"/api/v1/channels/{ch_id}",
        cookies=cookies,
        headers=csrf_headers,
        json_body={"version": 2, "slug": "renamed-after-activation"},
    )
    assert slug_attempt.status_code == 409
    assert slug_attempt.json()["detail"]["code"] == "slug_immutable_after_activation"

    paused = _send(
        client,
        "POST",
        f"/api/v1/channels/{ch_id}/pause",
        cookies=cookies,
        headers=csrf_headers,
        json_body={"version": 2},
    )
    assert paused.status_code == 200, paused.text
    assert paused.json()["status"] == "paused"

    resumed = _send(
        client,
        "POST",
        f"/api/v1/channels/{ch_id}/resume",
        cookies=cookies,
        headers=csrf_headers,
        json_body={"version": 3},
    )
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["status"] == "active"

    archived = _send(
        client,
        "POST",
        f"/api/v1/channels/{ch_id}/archive",
        cookies=cookies,
        headers=csrf_headers,
        json_body={"version": 4},
    )
    assert archived.status_code == 200, archived.text
    assert archived.json()["status"] == "archived"
    # Archiving atomically disables automation and increments settings version.
    assert archived.json()["settings"]["automation_mode"] == "manual"
    assert archived.json()["settings"]["auto_generate"] is False
    assert archived.json()["settings"]["auto_publish"] is False
    assert archived.json()["settings"]["require_manual_review"] is True
    assert archived.json()["settings"]["version"] == 4

    # Reactivating always returns to paused with automation still disabled.
    reactivated = _send(
        client,
        "POST",
        f"/api/v1/channels/{ch_id}/reactivate",
        cookies=cookies,
        headers=csrf_headers,
        json_body={"version": 5},
    )
    assert reactivated.status_code == 200, reactivated.text
    assert reactivated.json()["status"] == "paused"
    assert reactivated.json()["settings"]["automation_mode"] == "manual"
    assert reactivated.json()["settings"]["auto_publish"] is False


def test_vf036_multi_page_channel_pagination_beyond_50_and_server_search(
    env: tuple[sessionmaker[Session], Session, TestClient, _MutableClock, User],
) -> None:
    """Verify bounded 50-item pagination, exact full-workspace status counts, and search past page 1."""
    factory, _db, client, clock, _admin = env
    _session_id, cookies, csrf_headers = _create_authenticated_session(
        factory, client, clock
    )

    for idx in range(1, 56):
        resp = _send(
            client,
            "POST",
            "/api/v1/channels",
            cookies=cookies,
            headers=csrf_headers,
            json_body={
                "display_name": f"Channel Brand {idx:02d}",
                "slug": f"channel-brand-{idx:02d}",
            },
        )
        assert resp.status_code == 201, resp.text

    page1 = _send(
        client,
        "GET",
        "/api/v1/channels?include_archived=true&limit=50&offset=0",
        cookies=cookies,
    )
    assert page1.status_code == 200, page1.text
    p1 = page1.json()
    assert len(p1["items"]) == 50
    assert p1["pagination"]["total"] == 55
    assert p1["counts_by_status"]["draft"] == 55

    page2 = _send(
        client,
        "GET",
        "/api/v1/channels?include_archived=true&limit=50&offset=50",
        cookies=cookies,
    )
    assert page2.status_code == 200, page2.text
    p2 = page2.json()
    assert len(p2["items"]) == 5
    assert p2["pagination"]["total"] == 55
    assert p2["counts_by_status"]["draft"] == 55

    # Server search finds channels regardless of pagination offset.
    search_resp = _send(
        client,
        "GET",
        "/api/v1/channels?include_archived=true&search=brand-01",
        cookies=cookies,
    )
    assert search_resp.status_code == 200, search_resp.text
    assert search_resp.json()["pagination"]["total"] == 1
    assert search_resp.json()["items"][0]["slug"] == "channel-brand-01"
