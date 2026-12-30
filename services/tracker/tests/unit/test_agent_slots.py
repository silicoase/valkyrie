import asyncio
from collections.abc import AsyncIterator, Callable
from unittest.mock import AsyncMock, Mock

import pytest
from benchmark_service import ComposeSource, ExecResult, ImageSource, Resources, Sandbox
from benchmark_service.sandbox import SandboxCommandError
from benchmark_service.schemas import RetrieveTaskResponse

from tracker.exceptions import AgentRunFailedError, InvalidSandboxConfigurationError, SandboxSetupError
from tracker.external_service_gateway import ExternalServiceDeadlineController
from tracker.generation_plan import GenerationPlan
from tracker.sandbox import run_agent_slots
from tracker.types import AgentContractRequest


def target(command: Callable[..., AsyncIterator[str]]) -> Mock:
    sandbox = Mock(spec=Sandbox, command=Mock(side_effect=command))
    sandbox.exec = AsyncMock(return_value=ExecResult(exit_code=0))
    return sandbox


async def run(targets: dict[str, Sandbox]) -> float:
    task = RetrieveTaskResponse(
        source=ComposeSource(outer=ImageSource(image="docker:dind")),
        problem_path="/task/problem.txt",
        cwd="/task",
        resources=Resources(vcpu=1, memory=4, disk=5),
        agent_slots=["first", "second"],
    )
    plan = GenerationPlan.from_task(
        task, contract={slot: AgentContractRequest(name="player", run_cmd="play") for slot in ("first", "second")}
    )
    async with asyncio.timeout(5):
        return await run_agent_slots(targets, task, plan, "round", "run", AsyncMock(), log_output=Mock())


@pytest.mark.description("Missing execution targets fail before any agent enters setup.")
async def test_missing_target() -> None:
    first = Mock(spec=Sandbox)
    with pytest.raises(InvalidSandboxConfigurationError, match="prepared execution target"):
        await run({"first": first})
    assert not first.mock_calls


@pytest.mark.description("A setup failure prevents even an already prepared peer from launching.")
async def test_setup_failure() -> None:
    first = target(Mock())
    second = target(Mock())
    second.exec.return_value = ExecResult(exit_code=1)
    with pytest.raises(SandboxSetupError, match="working directory"):
        await run({"first": first, "second": second})
    first.command.assert_not_called()
    second.command.assert_not_called()


@pytest.mark.description("A normal exit lets a waiting peer finish and overlapping generation time counts once.")
async def test_early_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    waiting = asyncio.Event()
    done = asyncio.Event()
    clocks: list[tuple[float | None, ExternalServiceDeadlineController]] = []
    begin = ExternalServiceDeadlineController.begin_generation

    def record(controller: ExternalServiceDeadlineController, now: float | None = None) -> None:
        clocks.append((now, controller))
        begin(controller, now)

    monkeypatch.setattr(ExternalServiceDeadlineController, "begin_generation", record)

    async def offer(*args: object, **kwargs: object) -> AsyncIterator[str]:
        await waiting.wait()
        yield "offer"
        done.set()

    async def accept(*args: object, **kwargs: object) -> AsyncIterator[str]:
        waiting.set()
        await done.wait()
        yield "accepted"

    first, second = target(offer), target(accept)
    elapsed = await run({"first": first, "second": second})
    assert len(clocks) == 2
    assert clocks[0][0] == clocks[1][0] and clocks[0][0] is not None
    assert elapsed == max(controller.active_elapsed_seconds for _, controller in clocks)
    first.command.assert_called_once()
    second.command.assert_called_once()


@pytest.mark.description("Cancelling the caller stops both command streams and cleans up both process groups.")
async def test_caller_cancellation() -> None:
    started: asyncio.Queue[None] = asyncio.Queue()
    stopped: list[bool] = []

    async def block(*args: object, **kwargs: object) -> AsyncIterator[str]:
        try:
            started.put_nowait(None)
            yield "waiting"
            await asyncio.Event().wait()
        finally:
            stopped.append(True)

    first, second = target(block), target(block)
    trial = asyncio.create_task(run({"first": first, "second": second}))
    async with asyncio.timeout(5):
        await started.get()
        await started.get()
        trial.cancel()
        with pytest.raises(asyncio.CancelledError):
            await trial
    assert len(stopped) == 2
    for service in (first, second):
        assert any("kill -9" in call.args[0] for call in service.exec.await_args_list)


@pytest.mark.description("An operating system kill invalidates the trial and cancels an active peer.")
async def test_os_kill() -> None:
    running = asyncio.Event()
    stopped = asyncio.Event()

    async def killed(*args: object, **kwargs: object) -> AsyncIterator[str]:
        await running.wait()
        yield "started"
        raise SandboxCommandError(137)

    async def block(*args: object, **kwargs: object) -> AsyncIterator[str]:
        try:
            running.set()
            yield "waiting"
            await asyncio.Event().wait()
        finally:
            stopped.set()

    with pytest.raises(AgentRunFailedError, match="OS_KILLED"):
        await run({"first": target(killed), "second": target(block)})
    assert stopped.is_set()
