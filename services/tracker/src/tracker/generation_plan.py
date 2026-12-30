from collections.abc import Set
from dataclasses import dataclass

from benchmark_service.schemas import Episode, RetrieveTaskResponse

from tracker.exceptions import InvalidSandboxConfigurationError


@dataclass(frozen=True)
class GenerationPlan:
    allowance_seconds: float | None
    staged: bool
    episode: Episode | None

    @classmethod
    def from_task(cls, task_data: RetrieveTaskResponse, *, assigned_slots: Set[str] = frozenset()) -> "GenerationPlan":
        expected = set(task_data.agent_slots or ())
        if expected != assigned_slots:
            raise InvalidSandboxConfigurationError(
                f"Expected agent slots {sorted(expected)}, got {sorted(assigned_slots)}"
            )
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
        )
