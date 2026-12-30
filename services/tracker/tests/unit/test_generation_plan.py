import pytest

from benchmark_service.sandbox.types import ImageSource, Resources
from benchmark_service.schemas import CreditedGeneration, Episode, RetrieveTaskResponse
from tracker.exceptions import InvalidSandboxConfigurationError
from tracker.generation_plan import GenerationPlan
from tracker.types import AgentContractRequest


@pytest.mark.description("A task fills in the default clock and staging.")
@pytest.mark.parametrize(
    ("credited_generation", "agent_timeout", "expected_allowance", "expected_staged"),
    [
        (None, None, None, False),
        (None, 12.0, 12.0, False),
        (CreditedGeneration(allowance_seconds=30.0, stage_protocol=None), 12.0, 30.0, False),
        (CreditedGeneration(allowance_seconds=30.0, stage_protocol="valkyrie-stage/1"), 12.0, 30.0, True),
    ],
)
def test_task_normalizes_default_clock_and_staging(
    credited_generation: CreditedGeneration | None,
    agent_timeout: float | None,
    expected_allowance: float | None,
    expected_staged: bool,
) -> None:
    episode = Episode(command="run-stage", parallel_agents=1) if expected_staged else None
    task = RetrieveTaskResponse(
        source=ImageSource(image="test-image:latest"),
        problem_path="/task/problem.txt",
        cwd="/task",
        resources=Resources(vcpu=2, memory=4, disk=5),
        agent_timeout=agent_timeout,
        credited_generation=credited_generation,
        episode=episode,
    )

    plan = GenerationPlan.from_task(task)

    assert plan.allowance_seconds == expected_allowance
    assert plan.staged is expected_staged


def _task_with_slots(names: list[str] | None) -> RetrieveTaskResponse:
    return RetrieveTaskResponse(
        source=ImageSource(image="test-image:latest"),
        problem_path="/task/problem.txt",
        cwd="/task",
        resources=Resources(vcpu=2, memory=4, disk=5),
        agent_slots=names,
        agent_timeout=12,
    )


@pytest.mark.description("The evaluator can assign the declared names in any order under one task deadline.")
def test_agent_slot_assignments() -> None:
    buyer = AgentContractRequest(name="cautious", run_cmd="bid")
    seller = AgentContractRequest(name="bold", run_cmd="offer")
    plan = GenerationPlan.from_task(_task_with_slots(["seller", "buyer"]), contract={"buyer": buyer, "seller": seller})
    assert list(plan.agents.items()) == [("seller", seller), ("buyer", buyer)]
    assert plan.allowance_seconds == 12
    assert plan.episode is None


@pytest.mark.description("A slotted task cannot silently fall back to the single agent.")
def test_no_agent_slot_assignments() -> None:
    with pytest.raises(InvalidSandboxConfigurationError, match="Expected agent slots"):
        GenerationPlan.from_task(_task_with_slots(["seller", "buyer"]), contract=AgentContractRequest(name="default"))


@pytest.mark.description("A task cannot start until the uploaded agent has a run command.")
def test_unresolved_contract() -> None:
    with pytest.raises(InvalidSandboxConfigurationError, match="seller"):
        GenerationPlan.from_task(_task_with_slots(["seller"]), contract={"seller": AgentContractRequest(name="a")})


@pytest.mark.description("A run rejects missing, extra, or incorrectly named agent assignments.")
@pytest.mark.parametrize(
    ("declared", "assigned"),
    [
        (["a", "b"], {"a"}),
        (["a"], {"a", "b"}),
        (["a"], {"A"}),
        (None, {"a"}),
    ],
)
def test_mismatched_agent_slots(declared: list[str] | None, assigned: set[str]) -> None:
    with pytest.raises(InvalidSandboxConfigurationError, match="Expected agent slots"):
        GenerationPlan.from_task(
            _task_with_slots(declared),
            contract={name: AgentContractRequest(name="example") for name in assigned},
        )
