"""Unit and isolated-subprocess tests for VF-045 controlled mock handlers."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import uuid

from pydantic import ValidationError
import pytest

from app.jobs.policies import MockNoopPayload, MockPipelineSimulationPayload
from worker.__main__ import build_default_registry
from worker.config import WorkerAppEnvironment, WorkerSettings
from worker.context import ExecutionContext
from worker.exceptions import (
    HandlerCancelledError,
    HandlerTimeoutError,
    MockHandlersDisabledError,
    PermanentHandlerError,
    RetryableHandlerError,
)
from worker.handlers import (
    MOCK_HANDLER_FACTORIES,
    MOCK_PIPELINE_SCENARIOS,
    MockNoopHandler,
    MockNoopOutput,
    MockPipelineSimulationHandler,
    MockPipelineSimulationOutput,
    register_mock_handlers,
)
from worker.registry import JobHandlerRegistry
from worker.subprocess_entry import (
    TRUSTED_HANDLER_FACTORIES,
    build_isolated_subprocess_env,
    resolve_trusted_handler_factory,
)
from worker.workspace import AttemptWorkspaceManager

WORKER_ROOT = Path(__file__).resolve().parents[1]


def _make_context(
    temp_dir: Path,
    *,
    job_type: str = "mock_pipeline_simulation",
    attempt_number: int = 1,
    deadline_seconds: float = 30.0,
    cancel_event: threading.Event | None = None,
    progress_sink: list[tuple[int, str | None]] | None = None,
) -> ExecutionContext:
    def _record(pct: int, msg: str | None) -> None:
        if progress_sink is not None:
            progress_sink.append((pct, msg))

    return ExecutionContext(
        job_id=uuid.uuid4(),
        channel_id=uuid.uuid4(),
        attempt_id=uuid.uuid4(),
        attempt_number=attempt_number,
        job_type=job_type,
        temp_dir=temp_dir,
        cancel_event=cancel_event or threading.Event(),
        execution_deadline_at=datetime.now(UTC) + timedelta(seconds=deadline_seconds),
        _progress_reporter=_record,
    )


def test_mock_noop_handler_succeeds_with_simulated_output_and_progress(
    tmp_path: Path,
) -> None:
    progress: list[tuple[int, str | None]] = []
    ctx = _make_context(tmp_path, job_type="mock_noop", progress_sink=progress)
    handler = MockNoopHandler()
    payload = MockNoopPayload(label="smoke-check")

    output = handler.execute(payload, ctx)
    assert isinstance(output, MockNoopOutput)
    assert output.model_dump()["simulated"] is True
    assert output.job_type == "mock_noop"
    assert output.status == "completed"
    assert output.attempt_number == 1
    assert output.label == "smoke-check"
    assert [p for p, _ in progress] == [0, 100]


def test_mock_pipeline_succeed_reports_ordered_progress_and_simulated_flag(
    tmp_path: Path,
) -> None:
    progress: list[tuple[int, str | None]] = []
    ctx = _make_context(tmp_path, progress_sink=progress)
    handler = MockPipelineSimulationHandler()
    payload = MockPipelineSimulationPayload(
        scenario="succeed",
        step_delay_ms=0,
        label="pipeline-ok",
    )

    output = handler.execute(payload, ctx)
    assert isinstance(output, MockPipelineSimulationOutput)
    assert output.model_dump()["simulated"] is True
    assert output.scenario == "succeed"
    assert output.label == "pipeline-ok"
    assert output.steps_completed == [
        "initialized",
        "script_stage",
        "voice_stage",
        "render_stage",
        "completed",
    ]
    assert [p for p, _ in progress] == [0, 25, 50, 75, 100]


def test_mock_pipeline_transient_fail_then_succeed_across_attempts(
    tmp_path: Path,
) -> None:
    handler = MockPipelineSimulationHandler()
    payload = MockPipelineSimulationPayload(
        scenario="transient_fail_then_succeed",
        step_delay_ms=0,
    )
    ws_mgr = AttemptWorkspaceManager(tmp_path, min_free_disk_mib=1)
    job_id = uuid.uuid4()

    # Attempt 1 fails retryably and workspace cleans up synthetic file.
    with ws_mgr.attempt_workspace(job_id, 1) as attempt1_dir:
        ctx1 = _make_context(attempt1_dir, attempt_number=1)
        with pytest.raises(RetryableHandlerError) as exc_info:
            handler.execute(payload, ctx1)
        assert exc_info.value.error_code == "mock_transient_failure"
        assert (attempt1_dir / "transient_attempt_1.txt").is_file()
    assert not (tmp_path / str(job_id)).exists()

    # Attempt 2 succeeds cleanly.
    progress2: list[tuple[int, str | None]] = []
    with ws_mgr.attempt_workspace(job_id, 2) as attempt2_dir:
        ctx2 = _make_context(attempt2_dir, attempt_number=2, progress_sink=progress2)
        output = handler.execute(payload, ctx2)
        assert output.model_dump()["simulated"] is True
        assert output.attempt_number == 2
        assert [p for p, _ in progress2] == [0, 25, 50, 75, 100]
    assert not (tmp_path / str(job_id)).exists()


def test_mock_pipeline_permanent_fail_raises_non_retryable_and_cleans_workspace(
    tmp_path: Path,
) -> None:
    handler = MockPipelineSimulationHandler()
    payload = MockPipelineSimulationPayload(scenario="permanent_fail", step_delay_ms=0)
    ws_mgr = AttemptWorkspaceManager(tmp_path, min_free_disk_mib=1)
    job_id = uuid.uuid4()

    with ws_mgr.attempt_workspace(job_id, 1) as attempt_dir:
        ctx = _make_context(attempt_dir)
        with pytest.raises(PermanentHandlerError) as exc_info:
            handler.execute(payload, ctx)
        assert exc_info.value.error_code == "mock_permanent_failure"
        assert exc_info.value.retryable is False
        assert (attempt_dir / "permanent_fail_marker.txt").is_file()

    assert not (tmp_path / str(job_id)).exists()


def test_mock_pipeline_timeout_in_process_raises_handler_timeout_and_cleans_workspace(
    tmp_path: Path,
) -> None:
    handler = MockPipelineSimulationHandler()
    payload = MockPipelineSimulationPayload(scenario="timeout", step_delay_ms=0)
    ws_mgr = AttemptWorkspaceManager(tmp_path, min_free_disk_mib=1)
    job_id = uuid.uuid4()

    with ws_mgr.attempt_workspace(job_id, 1) as attempt_dir:
        ctx = _make_context(attempt_dir, deadline_seconds=0.05)
        with pytest.raises(HandlerTimeoutError):
            handler.execute(payload, ctx)
        assert (attempt_dir / "timeout_marker.txt").is_file()

    assert not (tmp_path / str(job_id)).exists()


def test_mock_pipeline_slow_cancellable_stops_cooperatively_and_cleans_workspace(
    tmp_path: Path,
) -> None:
    handler = MockPipelineSimulationHandler()
    payload = MockPipelineSimulationPayload(scenario="slow_cancellable", step_delay_ms=20)
    ws_mgr = AttemptWorkspaceManager(tmp_path, min_free_disk_mib=1)
    job_id = uuid.uuid4()
    cancel_event = threading.Event()
    observed_progress: list[int] = []

    with ws_mgr.attempt_workspace(job_id, 1) as attempt_dir:
        def _cancel_after_stage_one(pct: int, _msg: str | None) -> None:
            observed_progress.append(pct)
            if pct >= 10:
                cancel_event.set()

        ctx = ExecutionContext(
            job_id=job_id,
            channel_id=uuid.uuid4(),
            attempt_id=uuid.uuid4(),
            attempt_number=1,
            job_type="mock_pipeline_simulation",
            temp_dir=attempt_dir,
            cancel_event=cancel_event,
            execution_deadline_at=datetime.now(UTC) + timedelta(seconds=30),
            _progress_reporter=_cancel_after_stage_one,
        )
        with pytest.raises(HandlerCancelledError):
            handler.execute(payload, ctx)
        assert (attempt_dir / "slow_cancellable_marker.txt").is_file()
        assert 0 in observed_progress and 10 in observed_progress

    assert not (tmp_path / str(job_id)).exists()


def test_mock_pipeline_temp_file_check_writes_under_4kib_and_cleans_up(
    tmp_path: Path,
) -> None:
    handler = MockPipelineSimulationHandler()
    payload = MockPipelineSimulationPayload(scenario="temp_file_check", step_delay_ms=0)
    ws_mgr = AttemptWorkspaceManager(tmp_path, min_free_disk_mib=1)
    job_id = uuid.uuid4()

    with ws_mgr.attempt_workspace(job_id, 1) as attempt_dir:
        ctx = _make_context(attempt_dir)
        output = handler.execute(payload, ctx)
        assert output.model_dump()["simulated"] is True
        assert output.temp_file_verified is True
        assert output.temp_file_bytes is not None
        assert 0 < output.temp_file_bytes < 4096
        assert (attempt_dir / "mock_temp_artifact.txt").is_file()

    assert not (tmp_path / str(job_id)).exists()


@pytest.mark.parametrize(
    "bad_payload",
    [
        {"scenario": "unknown_scenario"},
        {"scenario": "succeed", "step_delay_ms": -1},
        {"scenario": "succeed", "step_delay_ms": 2001},
        {"scenario": "succeed", "step_delay_ms": "200"},
        {"scenario": "succeed", "label": "   "},
        {"scenario": "succeed", "label": "x" * 81},
        {"scenario": "succeed", "label": "bad\x00label"},
        {"scenario": "succeed", "unexpected": True},
    ],
)
def test_mock_payload_schemas_reject_invalid_inputs(bad_payload: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        MockPipelineSimulationPayload.model_validate(bad_payload)


def test_mock_noop_payload_rejects_blank_and_extra_fields() -> None:
    with pytest.raises(ValidationError):
        MockNoopPayload.model_validate({"label": "   "})
    with pytest.raises(ValidationError):
        MockNoopPayload.model_validate({"extra": "forbidden"})


def test_default_registry_gates_mock_handlers_strictly_by_env_and_flag() -> None:
    dev_enabled = WorkerSettings(
        _env_file=None,
        app_env=WorkerAppEnvironment.DEVELOPMENT,
        enable_mock_handlers=True,
    )
    reg_enabled = build_default_registry(dev_enabled)
    assert reg_enabled.supported_job_types() == ("mock_noop", "mock_pipeline_simulation")

    dev_disabled = WorkerSettings(
        _env_file=None,
        app_env=WorkerAppEnvironment.DEVELOPMENT,
        enable_mock_handlers=False,
    )
    reg_disabled = build_default_registry(dev_disabled)
    assert reg_disabled.supported_job_types() == ()

    prod_settings = WorkerSettings(
        _env_file=None,
        app_env=WorkerAppEnvironment.PRODUCTION,
        enable_mock_handlers=False,
    )
    reg_prod = build_default_registry(prod_settings)
    assert reg_prod.supported_job_types() == ()
    with pytest.raises(MockHandlersDisabledError) as exc_info:
        register_mock_handlers(reg_prod)
    assert exc_info.value.error_code == "mock_disabled_in_production"

    with pytest.raises(ValidationError):
        WorkerSettings(
            _env_file=None,
            app_env=WorkerAppEnvironment.PRODUCTION,
            enable_mock_handlers=True,
        )


def test_trusted_factory_and_subprocess_entry_enforce_production_mock_lockout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert set(MOCK_HANDLER_FACTORIES.keys()) == {"mock_noop", "mock_pipeline_simulation"}
    assert "mock_noop" in TRUSTED_HANDLER_FACTORIES
    assert "mock_pipeline_simulation" in TRUSTED_HANDLER_FACTORIES
    assert len(MOCK_PIPELINE_SCENARIOS) == 6

    with pytest.raises(MockHandlersDisabledError) as exc_disabled:
        resolve_trusted_handler_factory("mock_noop", allow_mock_handlers=False)
    assert exc_disabled.value.error_code == "mock_disabled_in_production"

    monkeypatch.setenv("APP_ENV", "production")
    with pytest.raises(MockHandlersDisabledError) as exc_prod:
        resolve_trusted_handler_factory("mock_pipeline_simulation", allow_mock_handlers=True)
    assert exc_prod.value.error_code == "mock_disabled_in_production"
    monkeypatch.delenv("APP_ENV", raising=False)

    # Real child subprocess call without VIRALFLOW_ALLOW_MOCK_HANDLERS=1 fails closed.
    env_blocked = build_isolated_subprocess_env(
        attempt_dir=tmp_path,
        worker_root_dir=WORKER_ROOT,
        allow_mock_handlers=False,
    )
    init_envelope = {
        "handler_factory_id": "mock_noop",
        "validated_input_dict": {},
        "job_id": str(uuid.uuid4()),
        "channel_id": str(uuid.uuid4()),
        "attempt_id": str(uuid.uuid4()),
        "attempt_number": 1,
        "job_type": "mock_noop",
        "temp_dir_str": str(tmp_path),
        "execution_deadline_at": (datetime.now(UTC) + timedelta(seconds=30)).isoformat(),
    }
    proc_blocked = subprocess.run(
        [sys.executable, "-m", "worker.subprocess_entry"],
        input=(json.dumps(init_envelope) + "\n").encode("utf-8"),
        capture_output=True,
        env=env_blocked,
        cwd=str(tmp_path),
        timeout=15,
        check=False,
    )
    lines_blocked = [
        json.loads(line)
        for line in proc_blocked.stdout.decode("utf-8").splitlines()
        if line.strip()
    ]
    assert lines_blocked[-1]["type"] == "result"
    assert lines_blocked[-1]["kind"] == "error"
    assert lines_blocked[-1]["error_code"] == "mock_disabled_in_production"

    # Real child subprocess call WITH allow_mock_handlers=True succeeds & inherits zero secrets.
    env_allowed = build_isolated_subprocess_env(
        attempt_dir=tmp_path,
        worker_root_dir=WORKER_ROOT,
        parent_env={**os.environ, "DATABASE_URL": "postgresql://secret:pw@host/db"},
        allow_mock_handlers=True,
    )
    assert "DATABASE_URL" not in env_allowed
    # Keep stdin open until child completes (stdin EOF signals cooperative cancellation).
    frames: list[dict[str, object]] = []
    with subprocess.Popen(
        [sys.executable, "-m", "worker.subprocess_entry"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env_allowed,
        cwd=str(tmp_path),
    ) as proc_ok:
        assert proc_ok.stdin is not None and proc_ok.stdout is not None
        proc_ok.stdin.write((json.dumps(init_envelope) + "\n").encode("utf-8"))
        proc_ok.stdin.flush()
        for raw_line in proc_ok.stdout:
            decoded = raw_line.decode("utf-8").strip()
            if not decoded:
                continue
            frame = json.loads(decoded)
            frames.append(frame)
            if frame.get("type") == "result":
                break
        proc_ok.stdin.close()
        proc_ok.wait(timeout=15)
        assert proc_ok.returncode == 0
    assert frames[-1]["type"] == "result"
    assert frames[-1]["kind"] == "ok"
    out_obj = frames[-1]["output"]
    assert isinstance(out_obj, dict)
    assert out_obj["simulated"] is True


def test_registry_direct_resolve_blocks_mock_when_disabled() -> None:
    registry = JobHandlerRegistry(
        app_env=WorkerAppEnvironment.DEVELOPMENT,
        enable_mock_handlers=False,
    )
    with pytest.raises(MockHandlersDisabledError) as exc_info:
        registry.resolve("mock_pipeline_simulation")
    assert exc_info.value.error_code == "mock_disabled_in_production"
