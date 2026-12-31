"""Unit tests for AttemptWorkspaceManager isolation, security, and cleanup (VF-041)."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import uuid

import pytest

from worker.exceptions import (
    InsufficientDiskSpaceError,
    WorkerWorkspaceError,
    WorkspacePathViolationError,
)
from worker.workspace import (
    WORKSPACE_MARKER_FILENAME,
    AttemptWorkspaceManager,
    _is_link_or_junction,
)


def _ample_disk(_path: Path) -> shutil._ntuple_diskusage:
    return shutil._ntuple_diskusage(
        total=10 * 1024**3,
        used=2 * 1024**3,
        free=8 * 1024**3,
    )


def _low_disk(_path: Path) -> shutil._ntuple_diskusage:
    return shutil._ntuple_diskusage(
        total=10 * 1024**3,
        used=9 * 1024**3 + 700 * 1024**2,
        free=128 * 1024**2,  # 128 MiB < 512 MiB default
    )


def test_workspace_isolation_cleanup_on_success_and_failure_and_collision_guard(
    tmp_path: Path,
) -> None:
    """Allocates <root>/<job_id>/<attempt>, blocks collisions, and always cleans up."""
    root = tmp_path / "worker-tmp"
    mgr = AttemptWorkspaceManager(root, min_free_disk_mib=512, disk_usage_fn=_ample_disk)
    job_id = uuid.uuid4()

    # 1. Success path creates marker, writes work file, and cleans up completely on exit.
    with mgr.attempt_workspace(job_id, 1) as ws:
        assert ws == root.resolve() / str(job_id) / "1"
        assert (ws / WORKSPACE_MARKER_FILENAME).is_file()
        child = mgr.resolve_safe_child_path(ws, "frames/frame1.txt")
        child.parent.mkdir(parents=True, exist_ok=True)
        child.write_text("ok", encoding="utf-8")

        # Re-entering same active (job_id, attempt_number) is blocked.
        with pytest.raises(WorkerWorkspaceError, match="already active"):
            with mgr.attempt_workspace(job_id, 1):
                pass

    assert not (root / str(job_id)).exists()

    # 2. Exception inside handler STILL cleans up attempt workspace deterministically.
    with pytest.raises(RuntimeError, match="handler crashed"):
        with mgr.attempt_workspace(job_id, 2) as ws_fail:
            (ws_fail / "partial.bin").write_bytes(b"1234")
            raise RuntimeError("handler crashed")

    assert not (root / str(job_id)).exists()
    assert root.exists()  # Root directory itself is never deleted.


def test_workspace_rejects_traversal_absolute_injection_and_invalid_ids(
    tmp_path: Path,
) -> None:
    """Blocks directory traversal, absolute paths, non-UUID job IDs, and invalid attempts."""
    root = tmp_path / "worker-tmp"
    mgr = AttemptWorkspaceManager(root, disk_usage_fn=_ample_disk)

    for bad_job_id in (
        "../escape",
        "..\\escape",
        "/etc/passwd",
        "not-a-uuid",
        "11111111-1111-4111-8111-111111111111/../../x",
        "11111111-1111-4111-8111-111111111111\x00",
    ):
        with pytest.raises(WorkspacePathViolationError):
            with mgr.attempt_workspace(bad_job_id, 1):
                pass

    valid_job = uuid.uuid4()
    for bad_attempt in (0, -1, 11, True):  # type: ignore[arg-type]
        with pytest.raises(WorkspacePathViolationError):
            with mgr.attempt_workspace(valid_job, bad_attempt):
                pass

    with mgr.attempt_workspace(valid_job, 1) as ws:
        for bad_rel in ("../outside.txt", "/abs/path.txt", "a/../../b.txt", "bad\x00.txt"):
            with pytest.raises(WorkspacePathViolationError):
                mgr.resolve_safe_child_path(ws, bad_rel)


def test_workspace_blocks_symlink_and_windows_junction_escape(tmp_path: Path) -> None:
    """Prevents escaping WORKER_TEMP_DIR via symlinks or Windows NTFS junctions."""
    root = tmp_path / "worker-tmp"
    outside = tmp_path / "outside-secret"
    root.mkdir()
    outside.mkdir()
    (outside / "secret.txt").write_text("do-not-touch", encoding="utf-8")

    mgr = AttemptWorkspaceManager(root, disk_usage_fn=_ample_disk)
    job_id = uuid.uuid4()
    link_path = root / str(job_id)

    link_created = False
    if sys.platform == "win32":
        # Create an NTFS directory junction (requires no elevated privileges on Windows).
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_path), str(outside)],
            capture_output=True,
            text=True,
            check=False,
        )
        link_created = proc.returncode == 0
    else:
        os.symlink(outside, link_path, target_is_directory=True)
        link_created = True

    assert link_created, "Expected test link/junction creation inside tmp_path to succeed."

    with pytest.raises(WorkspacePathViolationError, match="symlink or junction"):
        with mgr.attempt_workspace(job_id, 1):
            pass

    # Orphan cleanup must NEVER follow or delete outside target contents.
    assert mgr.cleanup_orphaned_workspaces() == 0
    assert (outside / "secret.txt").read_text(encoding="utf-8") == "do-not-touch"

    # Clean up test junction/symlink safely before tmp_path teardown.
    if sys.platform == "win32":
        subprocess.run(["cmd", "/c", "rmdir", str(link_path)], check=False)
    else:
        link_path.unlink()


def test_is_link_or_junction_handles_normal_paths_and_oserror_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Normal directories return False; OSError on symlink/junction probes fails closed (True)."""
    normal_dir = tmp_path / "normal-dir"
    normal_dir.mkdir()
    assert _is_link_or_junction(normal_dir) is False

    def _raise_oserror(_self: Path) -> bool:
        raise OSError("simulated permission error")

    monkeypatch.setattr(Path, "is_junction", _raise_oserror)
    assert _is_link_or_junction(normal_dir) is True

    monkeypatch.setattr(Path, "is_symlink", _raise_oserror)
    assert _is_link_or_junction(normal_dir) is True


def test_workspace_insufficient_disk_space_and_safe_orphan_cleanup(
    tmp_path: Path,
) -> None:
    """Enforces 512 MiB disk guard and removes ONLY inactive marked worker orphans."""
    root = tmp_path / "worker-tmp"
    low_mgr = AttemptWorkspaceManager(root, min_free_disk_mib=512, disk_usage_fn=_low_disk)
    with pytest.raises(InsufficientDiskSpaceError) as exc_disk:
        with low_mgr.attempt_workspace(uuid.uuid4(), 1):
            pass
    assert exc_disk.value.retryable is True
    assert exc_disk.value.error_code == "insufficient_disk_space"

    mgr = AttemptWorkspaceManager(root, min_free_disk_mib=512, disk_usage_fn=_ample_disk)
    root.mkdir(parents=True, exist_ok=True)

    # 1. Seed a genuine crashed worker orphan (UUID/<attempt> WITH marker file).
    orphan_job = uuid.uuid4()
    orphan_dir = root / str(orphan_job) / "1"
    orphan_dir.mkdir(parents=True)
    (orphan_dir / WORKSPACE_MARKER_FILENAME).write_text("viralflow-worker-attempt\n", encoding="utf-8")
    (orphan_dir / "leftover.tmp").write_text("stale", encoding="utf-8")

    # 2. Seed an unrelated user directory and unmarked UUID directory -> MUST NOT BE TOUCHED!
    unrelated_dir = root / "user-notes"
    unrelated_dir.mkdir()
    (unrelated_dir / "keep.txt").write_text("important", encoding="utf-8")

    unmarked_uuid = uuid.uuid4()
    unmarked_dir = root / str(unmarked_uuid) / "1"
    unmarked_dir.mkdir(parents=True)
    (unmarked_dir / "foreign.txt").write_text("do-not-delete", encoding="utf-8")

    # 3. Hold an active workspace open while running orphan cleanup -> MUST NOT TOUCH ACTIVE!
    active_job = uuid.uuid4()
    with mgr.attempt_workspace(active_job, 1) as active_ws:
        removed = mgr.cleanup_orphaned_workspaces()
        assert removed == 1
        assert active_ws.exists()
        assert not (root / str(orphan_job)).exists()
        assert (unrelated_dir / "keep.txt").read_text(encoding="utf-8") == "important"
        assert (unmarked_dir / "foreign.txt").read_text(encoding="utf-8") == "do-not-delete"
        assert root.exists()
