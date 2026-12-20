"""Runs a set of cases in one evaluation environment, with a local OPA when none is given."""

from __future__ import annotations

import contextlib
import shutil
import socket
import subprocess
import time
from collections.abc import Callable, Iterator
from typing import Any

import httpx

from copilot.config import PROJECT_ROOT, Settings
from copilot.evaluation.dataset import Case
from copilot.evaluation.harness import Evaluation, Mode
from copilot.llm.config import RoutingConfig


@contextlib.contextmanager
def local_opa(policy_dir: str | None = None) -> Iterator[str]:
    """Start `opa run --server` on a free port with the repository's policies."""
    binary = shutil.which("opa")
    if not binary:
        raise RuntimeError("the opa binary is not on PATH; install it or pass --opa-url")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    proc = subprocess.Popen([binary, "run", "--server", "--addr", f"127.0.0.1:{port}",
                             "--log-level", "error", str(policy_dir or PROJECT_ROOT / "policies")],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    url = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            try:
                if httpx.get(f"{url}/health", timeout=0.5).status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.1)
        else:
            raise RuntimeError("OPA did not start")
        yield url
    finally:
        proc.terminate()
        proc.wait(timeout=10)


async def run_cases(settings: Settings, cases: list[Case], *, mode: Mode, opa_url: str,
                    routing: RoutingConfig | None = None, keep_database: bool = False,
                    langfuse: Any = None,
                    progress: Callable[[dict[str, Any]], None] | None = None) -> list[dict[str, Any]]:
    """Run every case and return one result per case, in order.

    `langfuse` is a copilot.evaluation.langfuse_dataset.ExperimentRecorder: when given, each
    run is filed as an item of the dataset experiment and scored there.
    """
    results = []
    async with Evaluation(settings, mode=mode, opa_url=opa_url, routing=routing,
                          keep_database=keep_database) as ev:
        if langfuse is not None:
            ev.experiment = await langfuse.start(cases, mode=mode)
        for case in cases:
            result = await ev.run(case)
            results.append(result)
            if langfuse is not None:
                await langfuse.score(result)
            if progress:
                progress(result)
        if langfuse is not None:
            await langfuse.finish()
    return results
