from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import batched
from typing import Annotated, Any, NamedTuple, cast
from uuid import UUID

from fastapi import Depends
from sqlalchemy import delete, func, text, tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlmodel import Session, col, select

from tracker.database.models import Benchmark, Org, RunCharge, WalletStopCleanup
from tracker.database.session import get_session
from tracker.repositories.advisory_lock import advisory_lock_key, run_charge_lock_resource_id

_ZERO = Decimal(0)
_CHARGE_WRITE_BATCH = 500


class RunChargeTotal(NamedTuple):
    run_id: UUID
    run_name: str
    billed_usd: Decimal
    updated_at: datetime


class WalletRepository:
    def __init__(self, session: Session = Depends(get_session)) -> None:
        self._session = session

    def add_stop_cleanup(self, cleanup: WalletStopCleanup) -> None:
        self._session.add(cleanup)

    def claim_stop_cleanups(self, limit: int) -> list[tuple[WalletStopCleanup, Benchmark, Org]]:
        statement = (
            select(WalletStopCleanup, Benchmark, Org)
            .join(Benchmark, col(Benchmark.id) == col(WalletStopCleanup.run_id))
            .join(Org, col(Org.id) == col(Benchmark.org_id))
            .where(col(WalletStopCleanup.attempted_at) <= datetime.now(UTC))
            .order_by(col(WalletStopCleanup.attempted_at), col(WalletStopCleanup.id))
            .limit(limit)
            .with_for_update(of=WalletStopCleanup, skip_locked=True)
        )
        rows = self._session.exec(statement).all()
        for cleanup, _, _ in rows:
            cleanup.attempted_at = datetime.now(UTC)
            self._session.add(cleanup)
        self._session.commit()
        return [(cleanup, run, org) for cleanup, run, org in rows]

    def complete_stop_cleanup(self, cleanup_id: UUID) -> None:
        self._session.exec(delete(WalletStopCleanup).where(col(WalletStopCleanup.id) == cleanup_id))
        self._session.commit()

    def defer_stop_cleanup(self, cleanup_id: UUID, delay: timedelta) -> None:
        self._session.exec(
            update(WalletStopCleanup)
            .where(col(WalletStopCleanup.id) == cleanup_id)
            .values(attempted_at=datetime.now(UTC) + delay)
        )
        self._session.commit()

    def charged_usd(self, org_id: UUID) -> Decimal:
        statement = select(func.coalesce(func.sum(col(RunCharge.billed_usd)), _ZERO)).where(
            col(RunCharge.org_id) == org_id
        )
        return Decimal(self._session.exec(statement).one())

    def replace_charges(
        self, org_id: UUID, run_ids: Sequence[UUID], charges: Sequence[RunCharge], as_of: datetime
    ) -> None:
        unique_run_ids = sorted(set(run_ids))
        if not unique_run_ids:
            return
        self._session.execute(
            text("SELECT pg_advisory_xact_lock(:key)"),
            {"key": advisory_lock_key(run_charge_lock_resource_id(org_id))},
        )
        existing_run_ids = set(
            self._session.exec(
                select(col(Benchmark.id))
                .where(col(Benchmark.id).in_(unique_run_ids))
                .order_by(col(Benchmark.id))
                .with_for_update(read=True, key_share=True)
            ).all()
        )
        if not existing_run_ids:
            self._session.commit()
            return
        valid_charges = sorted(
            (charge for charge in charges if charge.run_id in existing_run_ids),
            key=lambda charge: (charge.run_id, charge.part),
        )
        existing_keys = set(
            cast(
                Sequence[tuple[UUID, str]],
                self._session.exec(
                    cast(Any, select)(col(RunCharge.run_id), col(RunCharge.part)).where(
                        col(RunCharge.run_id).in_(existing_run_ids),
                        col(RunCharge.updated_at) <= as_of,
                    )
                ).all(),
            )
        )
        stale_keys = sorted(existing_keys - {(charge.run_id, charge.part) for charge in valid_charges})
        for batch in batched(stale_keys, _CHARGE_WRITE_BATCH):
            self._session.exec(
                delete(RunCharge).where(
                    tuple_(col(RunCharge.run_id), col(RunCharge.part)).in_(batch),
                    col(RunCharge.updated_at) <= as_of,
                )
            )
        for batch in batched(valid_charges, _CHARGE_WRITE_BATCH):
            statement = insert(RunCharge).values(
                [
                    {
                        "run_id": charge.run_id,
                        "part": charge.part,
                        "org_id": charge.org_id,
                        "cost_usd": charge.cost_usd,
                        "billed_usd": charge.billed_usd,
                        "updated_at": charge.updated_at,
                    }
                    for charge in batch
                ]
            )
            self._session.exec(
                statement.on_conflict_do_update(
                    index_elements=["run_id", "part"],
                    set_={
                        "org_id": statement.excluded.org_id,
                        "cost_usd": statement.excluded.cost_usd,
                        "billed_usd": statement.excluded.billed_usd,
                        "updated_at": statement.excluded.updated_at,
                    },
                    where=(
                        (col(RunCharge.updated_at) <= statement.excluded.updated_at)
                        & (
                            col(RunCharge.org_id).is_distinct_from(statement.excluded.org_id)
                            | col(RunCharge.cost_usd).is_distinct_from(statement.excluded.cost_usd)
                            | col(RunCharge.billed_usd).is_distinct_from(statement.excluded.billed_usd)
                        )
                    ),
                )
            )
        self._session.commit()

    def recent_run_charges(self, org_id: UUID, limit: int) -> list[RunChargeTotal]:
        statement = (
            cast(Any, select)(
                col(RunCharge.run_id),
                col(Benchmark.name),
                func.sum(col(RunCharge.billed_usd)),
                func.max(col(RunCharge.updated_at)),
            )
            .join(Benchmark, col(Benchmark.id) == col(RunCharge.run_id))
            .where(col(RunCharge.org_id) == org_id)
            .group_by(col(RunCharge.run_id), col(Benchmark.name), col(Benchmark.started_at))
            .order_by(col(Benchmark.started_at).desc())
            .limit(limit)
        )
        rows = cast(Sequence[tuple[UUID, str, Decimal, datetime]], self._session.exec(statement).all())
        return [RunChargeTotal(*row) for row in rows]


WalletRepositoryDependency = Annotated[WalletRepository, Depends(WalletRepository)]
