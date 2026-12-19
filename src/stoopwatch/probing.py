"""One disposable tool-calling admission check shared by CLI and settings UI."""
from __future__ import annotations

import asyncio
import math
import shutil
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from uuid import uuid4

from .capabilities.hunch.agent import AgentRequest, AgentRunner
from .config import ModelOptions
from .domain import StoopwatchError
from .providers import runtime_model

PROBE_TIMEOUT_SECONDS = 60
PROBE_MAX_ITERATIONS = 3


async def probe_model_profile(profile: ModelOptions, credentials: Mapping[str, str], facts: Mapping[str, Any],
                              work_root: Path, *, timeout_seconds: float = PROBE_TIMEOUT_SECONDS,
                              max_iterations: int = PROBE_MAX_ITERATIONS, runner: AgentRunner | None = None) -> dict:
    """Require a real source-read round trip; never include supplied secrets or replies in the result."""
    try:
        valid_timeout = type(timeout_seconds) in {int, float} and math.isfinite(timeout_seconds) and timeout_seconds > 0
    except OverflowError:
        valid_timeout = False
    if not valid_timeout or type(max_iterations) is not int or max_iterations <= 0:
        raise StoopwatchError("configuration", "Diagnostic timeout and request limit must be finite and positive")
    await asyncio.to_thread(work_root.mkdir, parents=True, exist_ok=True, mode=0o700)
    root = Path(tempfile.mkdtemp(prefix="model-probe-", dir=work_root))
    try:
        workspace = root / "workspace"
        workspace.mkdir(mode=0o700)
        nonce = uuid4().hex
        (workspace / "probe.txt").write_text(nonce)
        model = runtime_model(profile, credentials, facts)
        # These limits belong to this diagnostic, never to an investigation profile.
        model["timeout_seconds"] = timeout_seconds
        result = await (runner or AgentRunner()).run(AgentRequest(stage="probe",
            prompt="Call read_source to read probe.txt. Then return the exact text from that file as your final result.",
            workspace=workspace, state_dir=root / "state", model=model,
            max_iterations=max_iterations, timeout_seconds=timeout_seconds))
        if result.usage["tool_calls"] < 1 or nonce not in result.summary:
            raise StoopwatchError("model_admission", "The endpoint did not complete a verified tool-calling round trip")
        return {"status": "passed", "usage": result.usage}
    finally:
        await asyncio.to_thread(shutil.rmtree, root, True)
