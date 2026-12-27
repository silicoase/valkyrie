from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from threading import BoundedSemaphore
from time import monotonic
from typing import Literal
from uuid import NAMESPACE_URL, UUID, uuid5

import httpx
from model_budget_wire import NO_BUDGET_HISTORY, OPENING_HISTORY_UNAVAILABLE, TASK_ERROR_REASONS, ReservationRequest
from sqlmodel import Session

from tracker.clients import model_budget as budget_client
from tracker.clients.model_budget import ReservationDecision
from tracker.database.models import Task
from tracker.domain import BudgetWaitReason, TaskStatus
from tracker.executor.control_queue import task_attempt_id
from tracker.repositories.model_budget import ModelBudgetRepository
from tracker.services.model_budgets.policy import BudgetState, remember_claim_policies
from tracker.types import ModelBudgetDispatchScope, ModelBudgetGrantBinding

_BUDGET_HEAD_RETRY_SECONDS = 5.0


@dataclass(frozen=True)
class BudgetAttempt:
    tracker_id: str
    run_id: str
    task_id: str
    attempt_id: str
    model_key: str | None
    workload_key: str | None
    gateway_source: Literal["dev", "prod"] | None
    gateway_minter_id: str | None


def attempt_identity(scope: ModelBudgetDispatchScope | None, task: Task, started_at: datetime) -> BudgetAttempt:
    binding = scope.binding if scope is not None else None
    model_key = binding.model_key if binding is not None else None
    if (
        scope is None
        or not scope.inference_settings_attested
        or model_key != scope.selected_model
        or (scope.agent_model is not None and scope.agent_model != scope.selected_model)
    ):
        model_key = None
    return BudgetAttempt(
        tracker_id=budget_client.TRACKER_ID,
        run_id=str(task.benchmark),
        task_id=task.task_id,
        attempt_id=task_attempt_id(task.id, started_at),
        model_key=model_key,
        workload_key=binding.workload_key if binding is not None else None,
        gateway_source=binding.gateway_source if binding is not None and model_key is not None else None,
        gateway_minter_id=str(binding.gateway_minter_id)
        if binding is not None and model_key is not None and binding.gateway_minter_id is not None
        else None,
    )


def next_grant_generation(task: Task, attempt_id: str) -> int:
    binding = task.model_budget_grant_binding
    if binding is not None and binding.attempt_id == attempt_id:
        assert task.model_budget_grant_generation is not None
        return task.model_budget_grant_generation + 1
    return 1


def mark_budget_wait(task: Task, wait: str | None) -> None:
    task.admission_wait_reason = wait.value if isinstance(wait, BudgetWaitReason) else wait


def _attempt_state(task: Task) -> tuple[object, ...]:
    return (
        task.id,
        task.started_at,
        task.status,
        task.model_budget_dispatch_id,
        task.model_budget_grant_generation,
        task.model_budget_grant_binding,
        task.model_budget_direct_grant_token,
        task.build_phase_dispatch_id,
        task.build_phase_token,
    )


@dataclass(frozen=True)
class PreparedReservation:
    request: ReservationRequest
    attempt: BudgetAttempt
    dispatch_id: UUID
    expected: tuple[object, ...]
    requested_at: datetime
    revision: tuple[bool, int | None, str | None] | None


def prepare_reservation(
    session: Session,
    task: Task,
    attempt: BudgetAttempt,
    dispatch_id: UUID,
    *,
    database_now: Callable[[], datetime],
    reconfirm_generation: int | None = None,
) -> PreparedReservation | str:
    if (
        not budget_client.budget_configured()
        or attempt.model_key is None
        or attempt.workload_key is None
        or attempt.gateway_source is None
        or attempt.gateway_source != budget_client.GATEWAY_SOURCE
        or attempt.gateway_minter_id is None
    ):
        return BudgetWaitReason.MISCONFIGURED
    previous = task.model_budget_grant_binding
    if (
        reconfirm_generation is None
        and previous is not None
        and previous.attempt_id == attempt.attempt_id
        and (
            not previous.handoff.verified
            or previous.model_key != attempt.model_key
            or previous.workload_key != attempt.workload_key
            or previous.gateway_source != attempt.gateway_source
            or previous.gateway_minter_id != attempt.gateway_minter_id
        )
    ):
        return BudgetWaitReason.MISCONFIGURED
    generation = reconfirm_generation or next_grant_generation(task, attempt.attempt_id)
    repository = ModelBudgetRepository(session)
    repository.fence_claim_batch(shared=True)
    requested_at = database_now()
    first_grant = generation == 1 and reconfirm_generation is None
    request = ReservationRequest(
        tracker_id=attempt.tracker_id,
        run_id=attempt.run_id,
        task_id=attempt.task_id,
        attempt_id=attempt.attempt_id,
        model_key=attempt.model_key,
        workload_key=attempt.workload_key,
        gateway_source=attempt.gateway_source,
        gateway_minter_id=UUID(attempt.gateway_minter_id),
        grant_generation=generation,
        reconfirm_existing=reconfirm_generation is not None,
        task_started_at=task.started_at.replace(tzinfo=UTC) if task.started_at.tzinfo is None else task.started_at,
        benchmark_name=repository.benchmark_name(task.benchmark),
        claim_token=uuid5(NAMESPACE_URL, attempt.attempt_id) if first_grant else None,
        claim_started_at=requested_at if first_grant else None,
    )
    expected = _attempt_state(task)
    policy = repository.policy_state(attempt.model_key, lock=False)
    revision = (policy.enabled, policy.policy_revision, policy.quota_key) if policy is not None else None
    session.rollback()
    return PreparedReservation(request, attempt, dispatch_id, expected, requested_at, revision)


def request_prepared_reservation(prepared: PreparedReservation) -> ReservationDecision | BudgetWaitReason:
    try:
        return budget_client.request_reservation(prepared.request)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as error:
        return (
            BudgetWaitReason.UNREACHABLE
            if isinstance(error, httpx.TransportError)
            or (isinstance(error, httpx.HTTPStatusError) and error.response.is_server_error)
            else BudgetWaitReason.MISCONFIGURED
        )


def finish_reservation(
    session: Session,
    prepared: PreparedReservation,
    response: ReservationDecision | BudgetWaitReason,
    *,
    database_now: Callable[[], datetime],
    current: Task | None,
) -> datetime | str | None:
    if current is None or _attempt_state(current) != prepared.expected:
        return None
    repository = ModelBudgetRepository(session)
    repository.fence_claim_batch(shared=True)
    if not isinstance(response, BudgetWaitReason) and response.reason in TASK_ERROR_REASONS:
        return _fail_pending_attempt(
            session, repository, current, prepared.attempt, prepared.dispatch_id, response, database_now
        )
    policy = repository.policy_state(prepared.request.model_key, lock=False)
    current_revision = (policy.enabled, policy.policy_revision, policy.quota_key) if policy is not None else None
    if current_revision != prepared.revision:
        return BudgetWaitReason.PENDING
    if not prepared.request.reconfirm_existing and (policy is None or not policy.enabled):
        return BudgetWaitReason.PENDING
    quota_key = (policy.quota_key or policy.model_key) if policy is not None else None
    if isinstance(response, BudgetWaitReason):
        if response == BudgetWaitReason.UNREACHABLE and quota_key is not None:
            _record_quota_pause(session, repository, quota_key, "budget_unreachable", prepared.requested_at)
        return response
    if not prepared.request.reconfirm_existing and response.quota_key is not None and response.quota_key != quota_key:
        return BudgetWaitReason.PENDING
    if quota_key is not None and response.quota_key == quota_key:
        if response.quota_pause is not None or response.reason in {"merged_fit", "pacing_bucket"}:
            _record_quota_pause(session, repository, quota_key, response.quota_pause, prepared.requested_at)
    if response.admitted and response.valid_for is not None:
        deadline = prepared.requested_at + response.valid_for
        if database_now() <= deadline:
            if quota_key is not None and response.quota_key == quota_key and response.quota_pause is None:
                _record_quota_pause(session, repository, quota_key, None, prepared.requested_at)
            if not prepared.request.reconfirm_existing and repository.quota_pauses({prepared.request.model_key}):
                return BudgetWaitReason.PENDING
            return deadline
        return BudgetWaitReason.PENDING
    if not response.admitted:
        return _wait_for_reservation(response)
    return BudgetWaitReason.PENDING


def reserve_permission(
    session: Session,
    task: Task,
    attempt: BudgetAttempt,
    dispatch_id: UUID,
    *,
    database_now: Callable[[], datetime],
    lock_current_task: Callable[[], Task | None],
    reconfirm_generation: int | None = None,
) -> datetime | str | None:
    prepared = prepare_reservation(
        session, task, attempt, dispatch_id, database_now=database_now, reconfirm_generation=reconfirm_generation
    )
    if isinstance(prepared, str):
        return prepared
    return finish_reservation(
        session,
        prepared,
        request_prepared_reservation(prepared),
        database_now=database_now,
        current=lock_current_task(),
    )


def _fail_pending_attempt(
    session: Session,
    repository: ModelBudgetRepository,
    task: Task,
    attempt: BudgetAttempt,
    dispatch_id: UUID,
    response: ReservationDecision,
    database_now: Callable[[], datetime],
) -> str | None:
    if (
        task.status != TaskStatus.PENDING
        or task.model_budget_grant_binding is not None
        or task.model_budget_dispatch_id not in (None, dispatch_id)
        or response.policy is None
        or response.quota_key is None
    ):
        return BudgetWaitReason.PENDING
    model_key = attempt.model_key
    assert model_key is not None
    observed = remember_claim_policies(session, {model_key: response.policy})
    revision = observed.get((model_key, response.quota_key))
    policy = repository.policy_state(model_key, lock=True)
    if (
        revision is None
        or policy is None
        or not policy.enabled
        or policy.policy_revision != revision
        or (policy.quota_key or policy.model_key) != response.quota_key
    ):
        return BudgetWaitReason.PENDING
    repository.fail_pending_attempt(
        task,
        attempt.attempt_id,
        (
            f"no Budget history for this task, so rerun it with Budget off for {model_key}"
            if response.reason == NO_BUDGET_HISTORY
            else f"this task's estimate exceeds the full admission budget for {model_key}"
        ),
        database_now(),
    )
    return None


def _record_quota_pause(
    session: Session, repository: ModelBudgetRepository, quota_key: str, reason: str | None, observed_at: datetime
) -> None:
    if repository.set_quota_pause(quota_key, reason, observed_at=observed_at) and reason is not None:
        session.info.setdefault("model_budget_quota_pauses", {})[quota_key] = reason


def _wait_for_reservation(response: ReservationDecision) -> str:
    if response.shared_meter_unavailable:
        return BudgetWaitReason.UNREACHABLE
    if response.reason == OPENING_HISTORY_UNAVAILABLE:
        return BudgetWaitReason.HISTORY
    if response.reason == "claim_expired":
        return BudgetWaitReason.PENDING
    if response.reason in {"merged_fit", "pacing_bucket"}:
        return BudgetWaitReason.QUOTA
    return BudgetWaitReason.MISCONFIGURED


def bound_attempt(task: Task, binding: ModelBudgetGrantBinding) -> BudgetAttempt:
    return BudgetAttempt(
        tracker_id=budget_client.TRACKER_ID,
        run_id=str(task.benchmark),
        task_id=task.task_id,
        attempt_id=binding.attempt_id,
        model_key=binding.model_key,
        workload_key=binding.workload_key,
        gateway_source=binding.gateway_source,
        gateway_minter_id=binding.gateway_minter_id,
    )


@dataclass(frozen=True)
class PendingBudgetReservation:
    prepared: PreparedReservation
    future: Future[ReservationDecision | BudgetWaitReason]


@dataclass(frozen=True)
class BudgetHeadWait:
    task_id: UUID
    started_at: datetime
    policies: frozenset[tuple[str, BudgetState, str, int | None]]
    reason: str
    retry_at: float = field(default_factory=lambda: monotonic() + _BUDGET_HEAD_RETRY_SECONDS)
    reservation: PendingBudgetReservation | None = None


MAX_PENDING_RESERVATIONS = 4
_reservation_workers = ThreadPoolExecutor(max_workers=MAX_PENDING_RESERVATIONS, thread_name_prefix="budget-reserve")
_reservation_slots = BoundedSemaphore(MAX_PENDING_RESERVATIONS)


@dataclass
class PoolBudgetAdmission:
    waits: dict[UUID, BudgetHeadWait] = field(default_factory=dict)

    def begin_pass(self) -> None:
        now = monotonic()
        self.waits = {
            key: wait for key, wait in self.waits.items() if wait.reservation is not None or now < wait.retry_at
        }

    def reserve_permission(
        self,
        session: Session,
        task: Task,
        attempt: BudgetAttempt,
        dispatch_id: UUID,
        *,
        database_now: Callable[[], datetime],
    ) -> datetime | str | None | PendingBudgetReservation:
        wait = self.waits.pop(dispatch_id, None)
        if wait is not None and wait.reservation is not None:
            reservation = wait.reservation
            if (
                wait.task_id == task.id
                and wait.started_at == task.started_at
                and reservation.prepared.attempt == attempt
            ):
                return finish_reservation(
                    session,
                    reservation.prepared,
                    reservation.future.result(),
                    database_now=database_now,
                    current=task,
                )

        prepared = prepare_reservation(session, task, attempt, dispatch_id, database_now=database_now)
        if isinstance(prepared, str):
            return prepared
        if not _reservation_slots.acquire(blocking=False):
            return None
        future = _reservation_workers.submit(request_prepared_reservation, prepared)
        future.add_done_callback(lambda _: _reservation_slots.release())
        return PendingBudgetReservation(prepared, future)
