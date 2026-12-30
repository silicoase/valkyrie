import io
import zipfile
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from benchmark_service.sandbox.types import ImageSource, Resources
from benchmark_service.schemas import RetrieveTaskResponse
from pydantic import ValidationError

from tracker.agent.assignments import SlottedRunRequest
from tracker.generation_plan import GenerationPlan
from tracker.local.storage import FilesystemObjectStore
from tracker.runtime.artifacts import agent_bundle_key, benchmark_agent_bundle_key
from tracker.runtime.storage import StoredObjectCopy
from tracker.types import AgentContractRequest, AgentReleaseSelection, StartBenchmarkRequest


async def upload(store: FilesystemObjectStore, name: str) -> None:
    content = io.BytesIO()
    with zipfile.ZipFile(content, "w") as archive:
        archive.writestr(
            f"{name}/contract.yaml",
            f"name: {name}\ninstall_cmd: echo setup\nrun_cmd: {name} {{problem_statement_path}}\n"
            "kwargs:\n  model: {type: str, required: true}\n  bid: {type: int, required: false, default: 1}\n"
            "secrets:\n  KEY: default\n",
        )
    await store.put_bytes(agent_bundle_key(name), content.getvalue())


@pytest.mark.description("The evaluator can switch two uploaded agents between slots without changing the task.")
@pytest.mark.parametrize(("first", "second"), [("alpha", "beta"), ("beta", "alpha"), ("alpha", "alpha")])
async def test_independent_packages(tmp_path: Path, first: str, second: str) -> None:
    store = FilesystemObjectStore(tmp_path / "objects", tmp_path / "staging")
    for name in {first, second}:
        await upload(store, name)
    selected = SlottedRunRequest.model_validate(
        {
            "benchmark_name": "trade",
            "contract": {
                "proposer": {"name": first, "model": "left", "kwargs": {"bid": "3"}, "secrets": {"KEY": "override"}},
                "responder": {"name": second, "model": "right"},
            },
        }
    )
    resolved = await selected.resolve_agents(store)
    restored = SlottedRunRequest.model_validate(resolved.execution_payload())
    assert restored.concurrency_was_omitted
    task = RetrieveTaskResponse(
        source=ImageSource(image="test-image:latest"),
        problem_path="/task/problem.txt",
        cwd="/task",
        resources=Resources(vcpu=2, memory=4, disk=5),
        agent_slots=["responder", "proposer"],
    )
    plan = GenerationPlan.from_task(task, contract=restored.contract)
    assert list(plan.agents) == task.agent_slots
    left, right = plan.agents["proposer"], plan.agents["responder"]
    assert left.run_cmd == f"{first} {{problem_statement_path}}"
    assert right.run_cmd == f"{second} {{problem_statement_path}}"
    assert left.kwargs == {"model": "left", "bid": "3"}
    assert right.kwargs == {"model": "right", "bid": "1"}
    assert left.secrets == {"KEY": "override"}
    assert right.secrets == {"KEY": "default"}
    assert left.inference_settings_attested and right.inference_settings_attested
    assert selected.contract["proposer"].run_cmd == ""
    left.kwargs.clear()
    assert restored.contract["proposer"].kwargs["bid"] == "3"


@pytest.mark.description("Two slots using one inline contract keep independent settings and cannot assert trust.")
async def test_inline_contract(tmp_path: Path) -> None:
    agent = AgentContractRequest(name="shared", run_cmd="play", inference_settings_attested=True)
    resolved = await SlottedRunRequest(benchmark_name="trade", contract={"a": agent, "b": agent}).resolve_agents(
        FilesystemObjectStore(tmp_path / "objects", tmp_path / "staging")
    )
    resolved.contract["a"].kwargs["bid"] = "2"
    assert resolved.contract["b"].kwargs == agent.kwargs == {}
    assert not resolved.contract["a"].inference_settings_attested
    assert agent.inference_settings_attested


@pytest.mark.description("A missing saved version fails the whole selection even when the current agent is available.")
async def test_missing_release(tmp_path: Path) -> None:
    store = FilesystemObjectStore(tmp_path / "objects", tmp_path / "staging")
    await upload(store, "player")
    request = SlottedRunRequest(
        benchmark_name="trade",
        contract={
            "first": AgentContractRequest(name="player", model="current"),
            "second": AgentContractRequest(name="player", agent_release=AgentReleaseSelection(reference="missing")),
        },
    )
    with pytest.raises(FileNotFoundError):
        await request.resolve_agents(store)
    assert request.contract["first"].run_cmd == ""


@pytest.mark.description("The single-agent and slotted request validators reject each other's contract shapes.")
def test_request_shapes() -> None:
    with pytest.raises(ValidationError):
        StartBenchmarkRequest.model_validate({"benchmark_name": "trade", "contract": {"x": {"name": "a"}}})
    with pytest.raises(ValidationError):
        SlottedRunRequest.model_validate({"benchmark_name": "trade", "contract": {"name": "a"}})


@pytest.mark.description("An invalid or ambiguous slot selection fails before the run reads any package.")
@pytest.mark.parametrize(
    "payload",
    [
        {"contract": {}},
        {"contract": {"../x": {"name": "a"}}},
        {"contract": {"x": {"name": "a"}, "X": {"name": "b"}}},
        {"contract": {"x": {"name": "../a"}}},
        {"contract": {"x": {"name": "oracle"}}},
        {"contract": {"x": {"name": "a", "install_cmd": "install"}}},
        {"contract": {"x": {"name": "a", "secrets": {"bad name": "key"}}}},
        {"contract": {"x": {"name": "a"}}, "name": "b"},
    ],
)
def test_invalid_selection(payload: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        SlottedRunRequest.model_validate({"benchmark_name": "trade", **payload})


@pytest.mark.description(
    "Each contract comes from the saved package even when the library upload changes during dispatch."
)
async def test_resolve_saved_copy(tmp_path: Path) -> None:
    class ReplacingStore(FilesystemObjectStore):
        async def copy(self, source_key: str, destination_key: str) -> StoredObjectCopy:
            copied = await super().copy(source_key, destination_key)
            await self.put_bytes(source_key, b"replacement")
            return copied

    store = ReplacingStore(tmp_path / "objects", tmp_path / "staging")
    await upload(store, "alpha")
    request = SlottedRunRequest(
        benchmark_name="trade",
        contract={slot: AgentContractRequest(name="alpha", model=slot) for slot in ("left", "right")},
    )
    run_id = uuid4()
    prepared = await request.prepare_execution(store, run_id)
    assert await store.get_bytes(agent_bundle_key("alpha")) == b"replacement"
    assert prepared.slot_contracts is not None
    assert {agent.run_cmd for agent in prepared.slot_contracts.values()} == {"alpha {problem_statement_path}"}
    assert (await request.prepare_execution(store, run_id)).slot_contracts == prepared.slot_contracts


@pytest.mark.description("A failed selection removes only the package copies that it created.")
async def test_failed_preparation(tmp_path: Path) -> None:
    store = FilesystemObjectStore(tmp_path / "objects", tmp_path / "staging")
    run_id = uuid4()
    await upload(store, "alpha")
    existing = benchmark_agent_bundle_key(str(run_id), "beta")
    await store.put_bytes(existing, b"existing package")
    request = SlottedRunRequest(
        benchmark_name="trade",
        contract={slot: AgentContractRequest(name=slot) for slot in ["alpha", "beta", "missing"]},
    )

    with pytest.raises(FileNotFoundError):
        await request.prepare_execution(store, run_id)

    assert not await store.exists(benchmark_agent_bundle_key(str(run_id), "alpha"))
    assert await store.get_bytes(existing) == b"existing package"
    assert await store.exists(agent_bundle_key("alpha"))
