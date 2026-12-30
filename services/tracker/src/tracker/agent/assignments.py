from contextlib import AsyncExitStack
from typing import Self
from uuid import UUID

from pydantic import ConfigDict, field_validator

from tracker.agent.contract import resolve_uploaded_agent
from tracker.agent.releases import resolve_agent_release
from tracker.agent.schemas import validate_agent_name
from tracker.clients.model_gateway import MODEL_GATEWAY_API_KEY
from tracker.exceptions import InvalidSandboxConfigurationError
from tracker.runtime.artifacts import benchmark_agent_bundle_key, copy_agent_to_benchmark
from tracker.runtime.storage import ObjectStore
from tracker.secret_access import validate_secret_env_names
from tracker.services.datasets.oracle import ORACLE_AGENT
from tracker.services.gateway.tokens import requires_scoped_gateway
from tracker.types import (
    AgentAssignments,
    AgentContractRequest,
    BenchmarkRunRequest,
    RunExecutionRequest,
    StartBenchmarkRequest,
)


def shared_gateway_contract(agents: list[AgentContractRequest], org_name: str) -> AgentContractRequest | None:
    shared = agents[0]
    if any(agent.secrets != shared.secrets for agent in agents):
        raise InvalidSandboxConfigurationError("Agent slots sharing a sandbox require the same secret references")
    if MODEL_GATEWAY_API_KEY not in shared.secrets and not requires_scoped_gateway(org_name):
        return None
    if any(
        agent.model != shared.model
        or agent.kwargs.get("model", agent.model) != agent.model
        or agent.model_defaults() != shared.model_defaults()
        or agent.inference_settings_attested != shared.inference_settings_attested
        or agent.kwargs.get("companion_models") != shared.kwargs.get("companion_models")
        or agent.allow_provider_tools != shared.allow_provider_tools
        for agent in agents
    ):
        raise InvalidSandboxConfigurationError("Agent slots sharing a model gateway require the same gateway settings")
    return shared


class SlottedRunRequest(BenchmarkRunRequest[AgentAssignments]):
    model_config = ConfigDict(extra="forbid")

    @field_validator("contract")
    @classmethod
    def validate_agents(cls, agents: AgentAssignments) -> AgentAssignments:
        if len({name.casefold() for name in agents}) != len(agents):
            raise ValueError("Agent slot names must be unique ignoring case")
        for slot, contract in agents.items():
            validate_agent_name(contract.name)
            validate_secret_env_names(contract.secrets)
            if contract.name == ORACLE_AGENT:
                raise ValueError(f"Slot {slot!r} cannot run the dataset oracle")
            if contract.install_cmd and not contract.run_cmd:
                raise ValueError(f"Slot {slot!r} specifies install_cmd without run_cmd")
        return agents

    async def resolve_agents(self, store: ObjectStore, *, benchmark_id: str | None = None) -> Self:
        resolved: dict[str, AgentContractRequest] = {}
        for slot, contract in self.contract.items():
            if contract.agent_release is not None:
                resolved[slot] = await resolve_agent_release(store, contract)
            elif contract.run_cmd:
                resolved[slot] = contract.model_copy(deep=True, update={"inference_settings_attested": False})
            else:
                resolved[slot] = await resolve_uploaded_agent(store, contract, benchmark_id=benchmark_id)
        return self.model_copy(update={"contract": resolved})

    async def prepare_execution(
        self,
        store: ObjectStore,
        benchmark_id: UUID,
        *,
        options: StartBenchmarkRequest | None = None,
        org_name: str = "",
        rollback: AsyncExitStack | None = None,
    ) -> RunExecutionRequest:
        run_id = str(benchmark_id)
        names = {agent.name for agent in self.contract.values() if agent.agent_release is None}
        async with AsyncExitStack() as cleanup:
            for name in sorted(names):
                copied = await copy_agent_to_benchmark(store, run_id, name)
                if copied is not None:
                    cleanup.push_async_callback(
                        store.delete, benchmark_agent_bundle_key(run_id, name), deletion_token=copied.deletion_token
                    )
            resolved = await self.resolve_agents(store, benchmark_id=run_id)
            agents = resolved.contract
            if options is not None and options.contract.secrets:
                for agent in agents.values():
                    agent.secrets = agent.secrets | options.contract.secrets
            contracts = list(agents.values())
            gateway = shared_gateway_contract(contracts, org_name)
            request = RunExecutionRequest.model_validate(
                {
                    **(options or self).execution_payload(),
                    "contract": AgentContractRequest.slot_summary(contracts, gateway),
                    "slot_contracts": {
                        slot: agent.model_copy(update={"secrets": {}}) for slot, agent in agents.items()
                    },
                }
            )
            copies = cleanup.pop_all()
            if rollback is not None:
                rollback.push_async_callback(copies.aclose)
            return request
