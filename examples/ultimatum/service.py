from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

from benchmark_service import (
    BenchmarkService,
    BenchmarkServiceApp,
    ComposeSandbox,
    ComposeSource,
    ImageSource,
    Resources,
    Sandbox,
)
from benchmark_service.schemas import (
    EvaluateResponseRequest,
    FinalScoreResult,
    JsonValue,
    RetrieveTaskResponse,
    StreamChunk,
    StreamResultChunk,
)


COMPOSE_PATH = "/tmp/ultimatum.yaml"
SOURCE = ComposeSource(
    outer=ImageSource(image="docker:28.3.3-dind"),
    compose_command=f"docker compose -f {COMPOSE_PATH} -p ultimatum",
)
RULES = (
    "Split $10. If the responder accepts, they get the offer and the proposer keeps the rest. Otherwise both get $0."
)
INSTRUCTIONS = {
    "proposer": "Offer the responder a whole number from 0 to 10. Publish it once by renaming /offer/pending to /offer/amount.",
    "responder": "Wait for /offer/amount. Write the amount and your decision to /task/decision, for example '3 accept' or '3 reject'.",
}


def settle(offer: str, reply: str) -> dict[str, JsonValue]:
    if offer not in {str(i) for i in range(11)} or reply not in (f"{offer} accept", f"{offer} reject"):
        raise ValueError("Expected a whole dollar offer from 0 to 10 and a decision for that offer")
    amount = int(offer)
    accepted = reply == f"{offer} accept"
    return {
        "offer": amount,
        "accepted": accepted,
        "proposer": 10 - amount if accepted else 0,
        "responder": amount if accepted else 0,
    }


class Ultimatum(BenchmarkService):
    async def load_datasets(self) -> dict[str, dict[str, Any]]:
        return {"default": {"split-ten": {}}}

    async def retrieve_task(
        self, task_id: str, skip_validation: bool = False, dataset: str | None = None
    ) -> RetrieveTaskResponse:
        if not skip_validation:
            await self.validate_task_ids([task_id], dataset)
        return RetrieveTaskResponse(
            source=SOURCE,
            agent_slots=list(INSTRUCTIONS),
            problem_path="/task/instruction.txt",
            cwd="/task",
            resources=Resources(vcpu=2, memory=4, disk=10),
            agent_timeout=180,
        )

    async def setup_task(
        self, task_id: str, sandbox: Sandbox, dataset: str | None = None
    ) -> AsyncGenerator[StreamChunk, None]:
        await sandbox.upload_file(COMPOSE_PATH, Path(__file__).with_name("compose.yaml").read_bytes())
        if (await sandbox.exec("docker info", timeout=10)).exit_code:
            ready = await sandbox.exec(
                "dockerd-entrypoint.sh dockerd >/tmp/dockerd.log 2>&1 </dev/null & "
                "until docker info >/dev/null 2>&1; do kill -0 $! || exit 1; sleep 1; done",
                timeout=60,
            )
            if ready.exit_code:
                raise RuntimeError("Docker did not start in the outer sandbox")
        result = await sandbox.exec(f"{SOURCE.compose_command} up -d --wait", timeout=120)
        if result.exit_code:
            raise RuntimeError(result.output)
        for slot, instruction in INSTRUCTIONS.items():
            player = ComposeSandbox(sandbox, SOURCE.model_copy(update={"service": slot}))
            await player.upload_file("/task/instruction.txt", f"{RULES}\nYou are the {slot}. {instruction}\n".encode())
        yield StreamResultChunk(type="result", data={"status": "ok"})

    async def evaluate_instance(
        self, task_id: str, sandbox: Sandbox, dataset: str | None = None
    ) -> AsyncGenerator[StreamChunk, None]:
        player = ComposeSandbox(sandbox, SOURCE.model_copy(update={"service": "responder"}))
        offer = await player.exec("cat /offer/amount")
        reply = await player.exec("cat /task/decision")
        if offer.exit_code or reply.exit_code:
            raise ValueError("Missing offer or decision")
        yield StreamResultChunk(type="result", data=settle(offer.output.strip(), reply.output.strip()))

    async def evaluate_response(self, request: EvaluateResponseRequest, dataset: str | None = None) -> Any:
        raise NotImplementedError("This game requires both agents in a shared sandbox")

    async def calculate_final_score(
        self, evaluation_results: dict[str, Any], dataset: str | None = None
    ) -> FinalScoreResult:
        outcome = evaluation_results["split-ten"]
        return FinalScoreResult(score=float(outcome["accepted"]), metadata=outcome)


app = BenchmarkServiceApp(Ultimatum)
