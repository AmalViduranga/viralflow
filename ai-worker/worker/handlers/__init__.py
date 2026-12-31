"""Allowlisted built-in job handlers for the ViralFlow AI Worker (VF-045+)."""

from __future__ import annotations

from worker.handlers.mock import (
    MOCK_HANDLER_FACTORIES,
    MOCK_PIPELINE_SCENARIOS,
    MockNoopHandler,
    MockNoopOutput,
    MockPipelineSimulationHandler,
    MockPipelineSimulationOutput,
    register_mock_handlers,
)

__all__ = [
    "MOCK_HANDLER_FACTORIES",
    "MOCK_PIPELINE_SCENARIOS",
    "MockNoopHandler",
    "MockNoopOutput",
    "MockPipelineSimulationHandler",
    "MockPipelineSimulationOutput",
    "register_mock_handlers",
]
