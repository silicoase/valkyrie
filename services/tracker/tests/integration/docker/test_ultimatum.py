import os
import shlex
from pathlib import Path
from typing import cast
from unittest.mock import Mock
from uuid import uuid4

import pytest
from benchmark_service import ComposeSandbox, Sandbox
from benchmark_service.schemas import StreamResultChunk

from examples.ultimatum import service
from tests.integration.docker.test_agent_slots import ComposeHost
from tracker.agent.contract import get_contract
from tracker.agent.schemas import AgentConfig
from tracker.generation_plan import GenerationPlan
from tracker.local.storage import FilesystemObjectStore
from tracker.sandbox import run_agent_slots


@pytest.mark.description("An accepted offer splits the money and a rejected offer leaves both players with zero.")
@pytest.mark.parametrize("minimum", [3, 4])
async def test_ultimatum(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, minimum: int) -> None:
    monkeypatch.setattr(
        os, "environ", {k: v for k, v in os.environ.items() if k in {"HOME", "PATH"} or k.startswith("DOCKER_")}
    )
    path = str(tmp_path / "compose.yaml")
    command = shlex.join(["docker", "compose", "-f", path, "-p", f"game-{uuid4().hex}"])
    monkeypatch.setattr(service, "COMPOSE_PATH", path)
    monkeypatch.setattr(service, "SOURCE", service.SOURCE.model_copy(update={"compose_command": command}))
    host = cast(Sandbox, ComposeHost())
    game = await service.Ultimatum.create()
    task = await game.retrieve_task("split-ten")
    root = Path(service.__file__).parent
    plan = GenerationPlan.from_task(
        task,
        contract={
            "proposer": get_contract(root / "proposer/contract.yaml", AgentConfig()),
            "responder": get_contract(root / "responder/contract.yaml", AgentConfig(kwargs={"minimum": minimum})),
        },
    )
    try:
        async for chunk in game.setup_task("split-ten", host):
            assert isinstance(chunk, StreamResultChunk) and chunk.data == {"status": "ok"}
        await run_agent_slots(
            {slot: ComposeSandbox(host, service.SOURCE.model_copy(update={"service": slot})) for slot in plan.agents},
            task,
            plan,
            "split-ten",
            "run",
            FilesystemObjectStore(tmp_path / "objects", tmp_path / "staging"),
            log_output=Mock(),
        )
        results = [
            chunk.data
            async for chunk in game.evaluate_instance("split-ten", host)
            if isinstance(chunk, StreamResultChunk)
        ]
        accepted = minimum == 3
        assert results == [
            {"offer": 3, "accepted": accepted, "proposer": 7 if accepted else 0, "responder": 3 if accepted else 0}
        ]
        score = await game.calculate_final_score({"split-ten": results[0]})
        assert score.score == float(accepted) and score.metadata == results[0]
    finally:
        stopped = await host.exec(f"{command} down --timeout 1 --volumes", timeout=30)
        assert stopped.exit_code == 0, stopped.output


@pytest.mark.description("An invalid offer, a mismatched reply or an unknown decision fails grading.")
@pytest.mark.parametrize(("amount", "reply"), [("11", "11 accept"), ("3", "4 accept"), ("3", "3 maybe")])
def test_invalid_result(amount: str, reply: str) -> None:
    with pytest.raises(ValueError):
        service.settle(amount, reply)
