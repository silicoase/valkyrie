from dataclasses import dataclass, field

from benchmark_service.schemas import Episode, RetrieveTaskResponse

from tracker.exceptions import InvalidSandboxConfigurationError
from tracker.types import AgentContractRequest


@dataclass(frozen=True)
class GenerationPlan:
    allowance_seconds: float | None
    staged: bool
    episode: Episode | None
    agents: dict[str, AgentContractRequest] = field(default_factory=dict, repr=False)

    @classmethod
    def from_task(
        cls,
        task_data: RetrieveTaskResponse,
        *,
        contract: AgentContractRequest | dict[str, AgentContractRequest] | None = None,
    ) -> "GenerationPlan":
        slots = task_data.agent_slots or []
        agents = contract if isinstance(contract, dict) else {}
        if set(slots) != agents.keys():
            raise InvalidSandboxConfigurationError(f"Expected agent slots {sorted(slots)}, got {sorted(agents)}")
        for slot, agent in agents.items():
            if not agent.run_cmd:
                raise InvalidSandboxConfigurationError(f"Agent for slot {slot!r} has no resolved run command")
        return cls(
            allowance_seconds=(
                task_data.credited_generation.allowance_seconds
                if task_data.credited_generation is not None
                else task_data.agent_timeout
            ),
            staged=(
                task_data.credited_generation is not None and task_data.credited_generation.stage_protocol is not None
            ),
            episode=task_data.episode,
            agents={slot: agents[slot].model_copy(deep=True) for slot in slots},
        )
