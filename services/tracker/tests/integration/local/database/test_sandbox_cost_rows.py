from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import Engine, text
from sqlmodel import Session, col, select

import tracker.sandbox_cost as sandbox_cost
from tests.factories import make_benchmark
from tracker.database.models import BenchmarkStatus, Org, OrgProviderSecret, RunCost, SandboxRecord
from tracker.domain import SandboxResource
from tracker.repositories.cost import CostRepository, SandboxDayTotalRow, SandboxUsage
from tracker.sandbox_cost import DaytonaHourReader, HourUsage


@pytest.mark.description(
    (
        "Postgres must place sandbox rows on their UTC day whatever the session time zone.\n"
        "\n"
        "Test cases:\n"
        "- An hourly row ending 23:30 UTC on Nov 4 counts on Nov 4 under a Los Angeles session.\n"
        "- A lifetime row ending Nov 2 counts as lifetime on Nov 2, and rows page in placement order."
    )
)
def test_sandbox_rows_are_placed_on_their_utc_day(postgres_session: Session) -> None:
    org = Org(id=uuid4(), name="sandbox-rows")
    postgres_session.add(org)
    postgres_session.commit()
    run = make_benchmark(
        status=BenchmarkStatus.FINISHED,
        started_at=datetime(2026, 10, 20, tzinfo=UTC),
        org_id=org.id,
        session=postgres_session,
    )
    for source_id, amount_usd, usage_end in (
        ("sb-a:2026-11-04T23:00:00+00:00", 0.25, datetime(2026, 11, 4, 23, 30, tzinfo=UTC)),
        ("sb-october", 4.0, datetime(2026, 11, 2, 3, tzinfo=UTC)),
    ):
        postgres_session.add(
            RunCost(
                benchmark_id=run.id,
                cost_type="sandbox",
                source_id=source_id,
                provider="daytona",
                amount_usd=amount_usd,
                usage_end=usage_end,
            )
        )
    postgres_session.commit()
    postgres_session.connection().execute(text("SET TIME ZONE 'America/Los_Angeles'"))
    repository = CostRepository(postgres_session)
    window = (org.id, "daytona", datetime(2026, 11, 1, tzinfo=UTC), datetime(2026, 11, 6, tzinfo=UTC))

    days = repository.sandbox_day_totals(*window)
    first_page = repository.sandbox_rows(*window, limit=1, offset=0)
    second_page = repository.sandbox_rows(*window, limit=1, offset=1)

    assert list(days) == [
        SandboxDayTotalRow(day=date(2026, 11, 2), hourly=False, amount_usd=4.0, row_count=1),
        SandboxDayTotalRow(day=date(2026, 11, 4), hourly=True, amount_usd=0.25, row_count=1),
    ]
    assert [row.source_id for row in (*first_page, *second_page)] == ["sb-october", "sb-a:2026-11-04T23:00:00+00:00"]


@pytest.mark.description("Modal cost rows for each attempt of a run count as lifetime rows and name their resource.")
def test_modal_attempt_rows_are_lifetime_rows(postgres_session: Session) -> None:
    org = Org(id=uuid4(), name="modal-rows")
    postgres_session.add(org)
    postgres_session.commit()
    run = make_benchmark(
        status=BenchmarkStatus.FINISHED,
        started_at=datetime(2026, 11, 3, tzinfo=UTC),
        org_id=org.id,
        session=postgres_session,
    )
    repository = CostRepository(postgres_session)
    repository.replace_modal_run_costs(
        benchmark_id=run.id,
        costs={
            ("attempt-1", SandboxResource.CPU): 1.5,
            ("attempt-1", SandboxResource.MEMORY): 0.5,
            (None, SandboxResource.CPU): 0.25,
        },
        usage_end=datetime(2026, 11, 4, 2, tzinfo=UTC),
    )
    postgres_session.commit()

    window = (org.id, "modal", datetime(2026, 11, 1, tzinfo=UTC), datetime(2026, 11, 6, tzinfo=UTC))

    days = repository.sandbox_day_totals(*window)
    rows = repository.sandbox_rows(*window, limit=10, offset=0)

    assert list(days) == [SandboxDayTotalRow(day=date(2026, 11, 4), hourly=False, amount_usd=2.25, row_count=3)]
    assert sorted((row.source_id, row.resource) for row in rows) == sorted(
        [("attempt-1", "cpu"), ("attempt-1", "memory"), (str(run.id), "cpu")]
    )


@pytest.mark.description(
    "Daytona's delayed rechecks recover missing hourly charges and correct partial charges without double-counting."
)
async def test_daytona_rechecks_reconcile_hourly_rows(postgres_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    empty_hour = datetime(2026, 12, 1, tzinfo=UTC)
    hour = timedelta(hours=1)
    partial_hour = empty_hour + hour
    just_before = timedelta(seconds=1)
    with Session(postgres_engine, expire_on_commit=False) as session:
        org = Org(id=uuid4(), name="daytona-rechecks")
        session.add(org)
        session.commit()
        run = make_benchmark(started_at=empty_hour, org_id=org.id, session=session)
        session.add(OrgProviderSecret(org_id=org.id, provider="daytona", secret_name="test-provider-secret"))
        for name in ("sb-late", "sb-partial"):
            session.add(SandboxRecord(provider="daytona", sandbox_id=name, benchmark_id=run.id))
        session.commit()

    snapshots: dict[datetime, HourUsage] = {
        partial_hour: {"sb-partial": SandboxUsage("sb-partial", 0.14, partial_hour + hour)},
    }
    reads: list[datetime] = []
    fail_late_read = False

    @asynccontextmanager
    async def open_usage(org: Org, secret: str) -> AsyncIterator[DaytonaHourReader]:
        async def read_hour(start: datetime, end: datetime) -> HourUsage:
            reads.append(start)
            if start == empty_hour and fail_late_read:
                raise TimeoutError
            return snapshots.get(start, {})

        yield read_hour, f"daytona-{org.id}"

    async def sweep_at(now: datetime) -> list[datetime]:
        reads.clear()
        await sandbox_cost.sweep_sandbox_costs(postgres_engine, now=now, open_usage=open_usage)
        return [start for start in reads if start in (empty_hour, partial_hour)]

    def costs() -> list[RunCost]:
        with Session(postgres_engine) as session:
            return list(
                session.exec(
                    select(RunCost).where(col(RunCost.benchmark_id) == run.id).order_by(col(RunCost.usage_end))
                ).all()
            )

    first_pass = empty_hour + timedelta(hours=3)
    monkeypatch.setattr(sandbox_cost, "ACCOUNTING_START", empty_hour)
    assert await sweep_at(first_pass - just_before) == []
    assert await sweep_at(first_pass) == [empty_hour]
    assert costs() == []
    assert await sweep_at(first_pass + hour) == [partial_hour]
    (partial,) = costs()
    assert partial.source_id == f"sb-partial:{partial_hour.isoformat()}"
    assert partial.amount_usd == 0.14

    snapshots[empty_hour] = {"sb-late": SandboxUsage("sb-late", 1.5, partial_hour)}
    snapshots[partial_hour] = {"sb-partial": SandboxUsage("sb-partial", 4.26, partial_hour + hour)}
    first_recheck = empty_hour + hour + timedelta(hours=24)
    assert await sweep_at(first_recheck - just_before) == []
    fail_late_read = True
    assert await sweep_at(first_recheck) == [empty_hour]
    assert reads == [first_recheck - timedelta(hours=3), empty_hour]
    fail_late_read = False
    assert await sweep_at(first_recheck) == [empty_hour]
    assert [row.amount_usd for row in costs()] == [1.5, 0.14]
    assert await sweep_at(first_recheck + hour - just_before) == []
    assert await sweep_at(first_recheck + hour) == [partial_hour]

    late, corrected = costs()
    assert (late.source_id, late.amount_usd) == (f"sb-late:{empty_hour.isoformat()}", 1.5)
    assert (corrected.id, corrected.amount_usd) == (partial.id, 4.26)

    four_day_recheck = empty_hour + hour + timedelta(hours=96)
    assert await sweep_at(four_day_recheck - just_before) == []
    assert await sweep_at(four_day_recheck) == [empty_hour]
    assert [row.model_dump() for row in costs()] == [late.model_dump(), corrected.model_dump()]

    snapshots[partial_hour] = {"sb-partial": SandboxUsage("sb-partial", 5.38, partial_hour + hour)}
    assert await sweep_at(four_day_recheck + hour - just_before) == []
    assert await sweep_at(four_day_recheck + hour) == [partial_hour]
    unchanged, corrected_again = costs()
    assert unchanged.model_dump() == late.model_dump()
    assert (corrected_again.id, corrected_again.amount_usd) == (corrected.id, 5.38)
