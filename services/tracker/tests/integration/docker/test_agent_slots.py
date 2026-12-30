import io
import os
import shlex
import zipfile
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4
from typing import Any

import pytest
from benchmark_service import ComposeSource, ImageSource, Resources
from benchmark_service.client import BenchmarkServiceClient
from benchmark_service.sandbox import SandboxCommandError
from benchmark_service.schemas import FinalScoreResponse, RetrieveTaskResponse, SetupTaskResponse
from sqlmodel import Session, select

from tests.unit.datasets.support import ShellSandbox
from tests.unit.services.task_execution_support import TEST_ORG
from tracker.auth.identity import RequestIdentity
from tracker.agent.assignments import SlottedRunRequest
from tracker.database.models import ErrorResult, EvaluationResult, Task, TaskBreakdown
from tracker.services.runs.start import process_benchmark
from tracker.services.benchmarks import start_benchmark_request_to_benchmark
from tracker.domain import BenchmarkStatus, TaskStatus
from tracker.local.resources import LocalResources
from tracker.local.runtime import LocalRuntimeFactory
from tracker.runtime.artifacts import agent_bundle_key, task_artifact_key
from tracker.runtime.logs import TaskLogReference
from tracker.types import AgentContractRequest, ManagedExecutionContext


PLAY = """
set -euC
test "$ROLE" = "$(cat "$1")"
test "$VALKYRIE_AGENT_MODEL" = "model-$ROLE"
if test "$ROLE" = proposer; then test ! -e /bundle/beta; fi
if test "$(cat /tmp/installed)" = beta; then test ! -e /bundle/alpha; fi
echo $$ > "/world/$ROLE.pid"
wait_for() { while ! test -e "/world/$1"; do sleep 0.05; done; }
if test "$ROLE" = proposer; then
    wait_for responder.pid
    if test "$MODE" = error; then exit 7; fi
    if test "$MODE" = timeout; then wait_for never; fi
    touch /world/offer
    wait_for accepted
    touch /world/settled
else
    wait_for offer
    touch /world/accepted
    wait_for settled
fi
echo "$ROLE:$(cat /tmp/installed)" | tee result.txt
"""


class ComposeHost(ShellSandbox):
    labels = None
    created_at = None
    state = "running"

    async def command(
        self, command: str, *, timeout: float | None = None, env_vars: Mapping[str, str] | None = None
    ) -> AsyncIterator[str]:
        exports = " ".join(shlex.quote(f"{key}={value}") for key, value in (env_vars or {}).items())
        result = await self.exec(f"export {exports}; {command}" if exports else command, timeout=timeout)
        yield result.output
        if result.exit_code:
            raise SandboxCommandError(result.exit_code)


@pytest.mark.description(
    "Tracker sets up the world once and grades it once only after every participant finishes successfully."
)
@pytest.mark.parametrize(
    ("responder", "mode"),
    [("beta", "success"), ("alpha", "success"), ("beta", "error"), ("beta", "timeout"), ("beta", "missing")],
)
async def test_slot_packages(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    responder: str,
    mode: str,
    control_postgres_session: Session,
    bound_controls: Callable[..., dict[str, Any]],
) -> None:
    run_id = uuid4()
    resources = LocalResources(data_root=tmp_path)
    runtime = LocalRuntimeFactory.create_runtime(resources, TEST_ORG.id)
    benchmark_id = str(run_id)
    await runtime.logs.create_benchmark(benchmark_id, retention_days=0)
    monkeypatch.setattr(
        os, "environ", {k: v for k, v in os.environ.items() if k in {"HOME", "PATH"} or k.startswith("DOCKER_")}
    )
    host = ComposeHost()
    compose = tmp_path / "compose.yaml"
    compose.write_text(
        "x-base: &base\n  image: python:3.12-slim-bookworm\n  network_mode: none\n  command: [sleep, '180']\n"
        "  init: true\n  volumes: [world:/world]\nvolumes:\n  world: {}\n"
        f"services:\n  proposer: {{<<: *base, environment: {{ROLE: proposer, MODE: {mode}}}}}\n"
        "  responder: {<<: *base, environment: {ROLE: responder}}\n"
    )
    command = shlex.join(["docker", "compose", "-p", f"slots-{run_id.hex}", "-f", str(compose)])
    source = ComposeSource(outer=ImageSource(image="docker:dind"), compose_command=command)
    task = RetrieveTaskResponse(
        source=source,
        problem_path="/task/problem.txt",
        cwd="/task",
        resources=Resources(vcpu=1, memory=1, disk=1),
        agent_slots=["proposer", "responder"],
        agent_timeout=2 if mode == "timeout" else 15,
    )
    store = runtime.objects
    request = SlottedRunRequest(
        benchmark_name="swebench",
        environment="local",
        properties=resources,
        sandbox_provider="docker",
        contract={
            "responder": AgentContractRequest(name=responder, model="model-responder"),
            "proposer": AgentContractRequest(name="alpha", model="model-proposer"),
        },
    )
    for name in {"alpha", responder}:
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as bundle:
            bundle.writestr(f"{name}/marker", name)
            bundle.writestr(f"{name}/play.sh", PLAY)
            bundle.writestr(
                f"{name}/contract.yaml",
                f"name: {name}\ninstall_cmd: cat marker > /tmp/installed\n"
                f"run_cmd: sh /bundle/{name}/play.sh {{problem_statement_path}}\n"
                "kwargs:\n  model: {type: str, required: true}\n"
                "output_artifacts:\n  - {path: result.txt, source: /task/result.txt}\n",
            )
        await store.put_bytes(agent_bundle_key(name), data.getvalue())

    execution = await request.prepare_execution(store, run_id)
    run = start_benchmark_request_to_benchmark(execution, RequestIdentity(org=TEST_ORG))
    run.id = run_id
    row = Task(org_id=run.org_id, benchmark=run_id, task_id="task_0")
    control_postgres_session.add_all([run, row])
    control_postgres_session.commit()
    control_postgres_session.refresh(run)
    controls = bound_controls(run, session=control_postgres_session)

    for name in {"alpha", responder}:
        await store.put_bytes(agent_bundle_key(name), b"replacement upload")
    payload = ManagedExecutionContext(
        version=3,
        benchmark_id=run.id,
        verified_task_ids=[row.task_id],
        start_benchmark_request=run.local_start_benchmark_request({}),
    ).model_dump(mode="json")

    setups: list[str] = []
    grades: list[str] = []
    stopped_agents: set[str] = set()
    first_started = False

    @asynccontextmanager
    async def sandbox(**kwargs: object) -> AsyncGenerator[ComposeHost, None]:
        nonlocal first_started
        try:
            yield host
        finally:
            if mode in {"error", "timeout"}:
                for slot in request.contract:
                    check = await host.exec(
                        f"{command} exec -T {slot} sh -c 'pid=$(cat /world/{slot}.pid) && ! kill -0 \"$pid\" 2>/dev/null'"
                    )
                    if check.exit_code == 0:
                        stopped_agents.add(slot)
            if mode == "missing":
                first_started = (
                    await host.exec(f"{command} exec -T proposer test -e /world/proposer.pid")
                ).exit_code == 0
            stopped = await host.exec(f"{command} down --timeout 1 --volumes", timeout=30)
            assert stopped.exit_code == 0, stopped.output

    async def setup(
        self: BenchmarkServiceClient, task_id: str, instance_id: str, **kwargs: object
    ) -> SetupTaskResponse:
        setups.append(instance_id)
        services = "proposer" if mode == "missing" else "proposer responder"
        started = await host.exec(f"{command} up -d --wait {services}", timeout=90)
        assert started.exit_code == 0, started.output
        for slot in services.split():
            result = await host.exec(
                f"{command} exec -T {slot} sh -c 'mkdir -p /task && echo {slot} > {task.problem_path}'"
            )
            assert result.exit_code == 0, result.output

        return SetupTaskResponse(status="ok")

    async def grade(self: BenchmarkServiceClient, task_id: str, instance_id: str, **kwargs: object) -> dict[str, str]:
        grades.append(instance_id)
        scores: dict[str, str] = {}
        for slot in request.contract:
            result = await host.exec(f"{command} exec -T {slot} cat /task/result.txt")
            assert result.exit_code == 0, result.output
            scores[slot] = result.output.strip()

        return scores

    monkeypatch.setattr("tracker.services.tasks.execute.create_sandbox", sandbox)
    monkeypatch.setattr(BenchmarkServiceClient, "retrieve_task", AsyncMock(return_value=task))
    monkeypatch.setattr(BenchmarkServiceClient, "setup_task", setup)
    monkeypatch.setattr(BenchmarkServiceClient, "evaluate_instance", grade)

    score = FinalScoreResponse(tasks_evaluated=[row.task_id], final_score=1.0, metadata={})
    monkeypatch.setattr(BenchmarkServiceClient, "final_score", AsyncMock(return_value=score))
    await process_benchmark(execution_context_json=payload, **controls)

    control_postgres_session.refresh(run)
    control_postgres_session.refresh(row)
    persisted = control_postgres_session.exec(select(EvaluationResult).where(EvaluationResult.task == row.id)).all()
    assert setups == [host.id]
    if mode == "success":
        expected = {"proposer": "proposer:alpha", "responder": f"responder:{responder}"}
        assert run.status == BenchmarkStatus.FINISHED
        assert grades == [host.id]
        assert row.status == TaskStatus.FINISHED
        assert [entry.result for entry in persisted] == [expected]

        assert row.task_breakdown is not None
        timing = control_postgres_session.get(TaskBreakdown, row.task_breakdown)
        assert timing is not None and timing.agent_run_duration is not None
        assert timing.generation_elapsed_seconds == timing.agent_run_duration

        logs = await runtime.log_reader.fetch(TaskLogReference(run_id, row.task_id, row.started_at))
        for slot, value in expected.items():
            assert any(f"[{slot}] {value}" in event.message for event in logs.events)
            key = task_artifact_key(benchmark_id, row.task_id, f"slots/{slot}/result.txt")
            assert await store.get_bytes(key) == f"{value}\n".encode()
    else:
        assert run.status == BenchmarkStatus.ERROR
        assert grades == []
        assert row.status == TaskStatus.ERROR
        assert not persisted

        failure = control_postgres_session.exec(select(ErrorResult).where(ErrorResult.task == row.id)).one()
        assert {"missing": "responder", "error": "exit code 7", "timeout": "TIMEOUT"}[mode] in failure.error_message
        if mode in {"error", "timeout"}:
            assert stopped_agents == set(request.contract)
        else:
            assert not first_started
