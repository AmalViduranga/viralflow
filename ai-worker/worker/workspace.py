"""Sandboxed per-attempt temporary workspace manager for AI Worker (VF-041).

Security & Reliability Guarantees:
- Creates isolated per-attempt directories strictly under
  ``WORKER_TEMP_DIR/<job_id>/<attempt_number>``.
- Validates UUID ``job_id`` and positive integer ``attempt_number`` strictly.
- Rejects path traversal, absolute-path injection, symlinks, and Windows NTFS
  directory junctions using ``Path.resolve()`` + ``is_relative_to()`` + link checks.
- Checks free disk space (default >= 512 MiB) before creating a workspace.
- Tracks active workspaces in memory to prevent collisions and protect live
  attempts during orphan cleanup.
- Guarantees deterministic ``try/finally`` cleanup and only removes confirmed
  worker-owned inactive marker directories during startup orphan sweeps.
"""

from __future__ import annotations

from collections.abc import Callable, Generator
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import threading
import uuid

from worker.exceptions import (
    InsufficientDiskSpaceError,
    WorkerWorkspaceError,
    WorkspacePathViolationError,
)

WORKSPACE_MARKER_FILENAME = ".viralflow-attempt-workspace"
_BYTES_PER_MIB = 1024 * 1024

DiskUsageFn = Callable[[Path], shutil._ntuple_diskusage]


def _is_link_or_junction(path: Path) -> bool:
    """Return True if ``path`` is a POSIX/Windows symlink or NTFS directory junction."""
    try:
        return path.is_symlink() or path.is_junction()
    except OSError:
        return True


def _validate_job_id(job_id: uuid.UUID | str) -> str:
    """Validate and normalize a strict canonical UUID string with zero path separators."""
    if isinstance(job_id, uuid.UUID):
        return str(job_id)
    if not isinstance(job_id, str):
        raise WorkspacePathViolationError("job_id must be a valid UUID.")
    if any(sep in job_id for sep in ("/", "\\", "..", "\x00")):
        raise WorkspacePathViolationError("job_id contains forbidden path characters.")
    try:
        parsed = uuid.UUID(job_id)
    except ValueError:
        raise WorkspacePathViolationError("job_id must be a valid UUID.") from None
    if str(parsed) != job_id.lower():
        raise WorkspacePathViolationError("job_id must be a canonical UUID string.")
    return str(parsed)


def _validate_attempt_number(attempt_number: int) -> str:
    """Validate a bounded positive integer attempt number (1..10)."""
    if isinstance(attempt_number, bool) or not isinstance(attempt_number, int):
        raise WorkspacePathViolationError("attempt_number must be an integer.")
    if not (1 <= attempt_number <= 10):
        raise WorkspacePathViolationError("attempt_number must be between 1 and 10.")
    return str(attempt_number)


class AttemptWorkspaceManager:
    """Manages isolated per-attempt temporary directories under ``WORKER_TEMP_DIR``."""

    def __init__(
        self,
        base_dir: Path | str,
        *,
        min_free_disk_mib: int = 512,
        disk_usage_fn: DiskUsageFn | None = None,
    ) -> None:
        if min_free_disk_mib < 1:
            raise ValueError("min_free_disk_mib must be >= 1.")
        raw_base = Path(base_dir)
        if not str(raw_base).strip():
            raise ValueError("base_dir must not be empty.")
        self._raw_base_dir = raw_base
        self._base_dir = raw_base.resolve()
        self._min_free_disk_mib = min_free_disk_mib
        self._disk_usage_fn = disk_usage_fn or shutil.disk_usage
        self._lock = threading.Lock()
        self._active_workspaces: set[Path] = set()

    @property
    def base_dir(self) -> Path:
        return self._base_dir

    @property
    def min_free_disk_mib(self) -> int:
        return self._min_free_disk_mib

    def _ensure_safe_base_dir(self) -> Path:
        """Ensure the configured base directory exists and is not a symlink or junction."""
        if _is_link_or_junction(self._raw_base_dir):
            raise WorkspacePathViolationError(
                "Configured WORKER_TEMP_DIR must not be a symlink or junction."
            )
        self._raw_base_dir.mkdir(parents=True, exist_ok=True)
        resolved = self._raw_base_dir.resolve()
        if resolved != self._base_dir:
            raise WorkspacePathViolationError(
                "Configured WORKER_TEMP_DIR resolved unexpectedly outside its root."
            )
        return resolved

    def _resolve_attempt_path(
        self,
        *,
        job_id: uuid.UUID | str,
        attempt_number: int,
    ) -> tuple[Path, Path]:
        """Validate and resolve ``(job_dir, attempt_dir)`` strictly inside ``base_dir``."""
        root = self._ensure_safe_base_dir()
        safe_job_id = _validate_job_id(job_id)
        safe_attempt = _validate_attempt_number(attempt_number)

        job_dir = root / safe_job_id
        attempt_dir = job_dir / safe_attempt

        for candidate in (job_dir, attempt_dir):
            if candidate.exists() or _is_link_or_junction(candidate):
                if _is_link_or_junction(candidate):
                    raise WorkspacePathViolationError(
                        "Workspace path cannot traverse a symlink or junction."
                    )

        resolved_job = job_dir.resolve()
        resolved_attempt = attempt_dir.resolve()
        if not resolved_job.is_relative_to(root) or resolved_job == root:
            raise WorkspacePathViolationError(
                "Job workspace directory escapes configured WORKER_TEMP_DIR."
            )
        if (
            not resolved_attempt.is_relative_to(resolved_job)
            or resolved_attempt == resolved_job
            or not resolved_attempt.is_relative_to(root)
        ):
            raise WorkspacePathViolationError(
                "Attempt workspace directory escapes configured WORKER_TEMP_DIR."
            )

        return resolved_job, resolved_attempt

    def resolve_safe_child_path(self, workspace_dir: Path, relative_path: str | Path) -> Path:
        """Resolve a child file path strictly inside an active ``workspace_dir``."""
        rel = Path(relative_path)
        if rel.is_absolute() or "\x00" in str(relative_path):
            raise WorkspacePathViolationError(
                "Workspace child path must be a relative path without NUL bytes."
            )
        resolved_ws = workspace_dir.resolve()
        if not resolved_ws.is_relative_to(self._base_dir) or resolved_ws == self._base_dir:
            raise WorkspacePathViolationError("Target workspace is outside WORKER_TEMP_DIR.")

        # Inspect every existing intermediate component for symlinks/junctions.
        cursor = resolved_ws
        for part in rel.parts:
            if part == "..":
                raise WorkspacePathViolationError("Parent traversal '..' is forbidden.")
            cursor = cursor / part
            if _is_link_or_junction(cursor):
                raise WorkspacePathViolationError(
                    "Workspace child path must not traverse a symlink or junction."
                )

        resolved_target = (resolved_ws / rel).resolve()
        if not resolved_target.is_relative_to(resolved_ws):
            raise WorkspacePathViolationError(
                "Resolved child path escapes its attempt workspace."
            )
        return resolved_target

    def ensure_free_disk_space(self) -> int:
        """Check available free disk space under ``base_dir`` and return free MiB."""
        root = self._ensure_safe_base_dir()
        usage = self._disk_usage_fn(root)
        free_mib = usage.free // _BYTES_PER_MIB
        if free_mib < self._min_free_disk_mib:
            raise InsufficientDiskSpaceError(
                f"Available free disk space ({free_mib} MiB) is below required "
                f"minimum ({self._min_free_disk_mib} MiB)."
            )
        return free_mib

    def _safe_remove_dir(self, target: Path, *, expected_root: Path) -> bool:
        """Safely remove a directory strictly inside ``expected_root`` without following links."""
        if _is_link_or_junction(target):
            return False
        resolved = target.resolve()
        if resolved == expected_root or not resolved.is_relative_to(expected_root):
            return False
        if not resolved.exists():
            return False

        # Refuse to recurse into any symlink/junction placed inside the directory.
        for dirpath, dirnames, filenames in os.walk(resolved, topdown=False, followlinks=False):
            current = Path(dirpath)
            for fname in filenames:
                fpath = current / fname
                try:
                    fpath.unlink(missing_ok=True)
                except OSError:
                    return False
            for dname in dirnames:
                dpath = current / dname
                try:
                    if _is_link_or_junction(dpath):
                        dpath.unlink(missing_ok=True)
                    else:
                        dpath.rmdir()
                except OSError:
                    return False
        try:
            resolved.rmdir()
        except OSError:
            return False
        return True

    def acquire_attempt_workspace(
        self,
        job_id: uuid.UUID | str,
        attempt_number: int,
    ) -> tuple[Path, Path]:
        """Acquire and create an isolated attempt workspace, returning ``(job_dir, attempt_dir)``."""
        self.ensure_free_disk_space()
        job_dir, attempt_dir = self._resolve_attempt_path(
            job_id=job_id,
            attempt_number=attempt_number,
        )

        with self._lock:
            if attempt_dir in self._active_workspaces:
                raise WorkerWorkspaceError(
                    "Attempt workspace is already active for this job attempt."
                )
            self._active_workspaces.add(attempt_dir)

        try:
            if _is_link_or_junction(job_dir) or _is_link_or_junction(attempt_dir):
                raise WorkspacePathViolationError(
                    "Workspace path cannot traverse a symlink or junction."
                )
            job_dir.mkdir(parents=True, exist_ok=True)
            attempt_dir.mkdir(parents=False, exist_ok=False)
            marker = attempt_dir / WORKSPACE_MARKER_FILENAME
            marker.write_text("viralflow-worker-attempt\n", encoding="utf-8")
            return job_dir, attempt_dir
        except FileExistsError:
            with self._lock:
                self._active_workspaces.discard(attempt_dir)
            raise WorkerWorkspaceError(
                "Attempt workspace directory already exists on disk."
            ) from None
        except Exception:
            with self._lock:
                self._active_workspaces.discard(attempt_dir)
            raise

    def release_attempt_workspace(
        self,
        job_dir: Path,
        attempt_dir: Path,
        *,
        cleanup: bool = True,
    ) -> None:
        """Release active workspace tracking and optionally delete the attempt directory."""
        try:
            if cleanup:
                if attempt_dir.exists():
                    self._safe_remove_dir(attempt_dir, expected_root=self._base_dir)
                # Remove parent <job_id> dir only if now completely empty.
                if (
                    job_dir.exists()
                    and not _is_link_or_junction(job_dir)
                    and job_dir.resolve().is_relative_to(self._base_dir)
                    and job_dir.resolve() != self._base_dir
                ):
                    try:
                        next(job_dir.iterdir())
                    except StopIteration:
                        try:
                            job_dir.rmdir()
                        except OSError:
                            pass
        finally:
            with self._lock:
                self._active_workspaces.discard(attempt_dir)

    @contextmanager
    def attempt_workspace(
        self,
        job_id: uuid.UUID | str,
        attempt_number: int,
    ) -> Generator[Path]:
        """Allocate an isolated per-attempt directory and deterministically clean it up."""
        job_dir, attempt_dir = self.acquire_attempt_workspace(job_id, attempt_number)
        try:
            yield attempt_dir
        finally:
            self.release_attempt_workspace(job_dir, attempt_dir, cleanup=True)

    def cleanup_orphaned_workspaces(self) -> int:
        """Safely remove confirmed inactive worker-owned attempt directories on startup.

        Strict safety boundaries:
        - NEVER removes ``base_dir`` itself.
        - NEVER removes active workspaces tracked in ``_active_workspaces``.
        - NEVER follows symlinks or NTFS junctions.
        - NEVER touches unrelated directories or arbitrary user files lacking
          strict UUID/<attempt_int>/<WORKSPACE_MARKER_FILENAME> ownership.
        """
        if not self._raw_base_dir.exists():
            return 0
        root = self._ensure_safe_base_dir()
        removed_count = 0

        with self._lock:
            active_snapshot = set(self._active_workspaces)

        for job_entry in root.iterdir():
            if _is_link_or_junction(job_entry) or not job_entry.is_dir():
                continue
            # Only consider canonical UUID directories owned by ViralFlow worker.
            try:
                _validate_job_id(job_entry.name)
            except WorkspacePathViolationError:
                continue

            resolved_job = job_entry.resolve()
            if not resolved_job.is_relative_to(root) or resolved_job == root:
                continue

            for attempt_entry in resolved_job.iterdir():
                if _is_link_or_junction(attempt_entry) or not attempt_entry.is_dir():
                    continue
                if not attempt_entry.name.isdigit():
                    continue
                try:
                    _validate_attempt_number(int(attempt_entry.name))
                except WorkspacePathViolationError:
                    continue

                resolved_attempt = attempt_entry.resolve()
                if (
                    not resolved_attempt.is_relative_to(resolved_job)
                    or resolved_attempt in active_snapshot
                ):
                    continue

                marker = resolved_attempt / WORKSPACE_MARKER_FILENAME
                if not marker.is_file() or _is_link_or_junction(marker):
                    continue

                if self._safe_remove_dir(resolved_attempt, expected_root=root):
                    removed_count += 1

            # Remove empty UUID parent directory if nothing remains inside.
            try:
                next(resolved_job.iterdir())
            except StopIteration:
                try:
                    resolved_job.rmdir()
                except OSError:
                    pass

        return removed_count
