import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from posthog.test.base import BaseTest
from unittest.mock import AsyncMock, patch

from django.test import override_settings

import pytest_asyncio
from asgiref.sync import async_to_sync, sync_to_async
from parameterized import parameterized
from temporalio import activity
from temporalio.api.enums.v1 import IndexedValueType
from temporalio.api.operatorservice.v1 import AddSearchAttributesRequest
from temporalio.common import SearchAttributeKey, SearchAttributePair, TypedSearchAttributes
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment, WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from posthog.models import Team

from products.data_catalog.backend.logic.metric_suggestions import SuggestionRun
from products.data_catalog.backend.logic.proposed_metrics_capture import RUN_FINISHED_EVENT, TEAM_SUGGESTED_EVENT
from products.data_catalog.backend.logic.proposed_metrics_gate import ComputeListUnavailable
from products.data_catalog.backend.logic.usage_snapshots import SCAN_EXECUTION_TIMEOUT, SCAN_STOPPED_MESSAGE
from products.data_catalog.backend.temporal.effectiveness.types import (
    EffectivenessInput,
    MeasureTeamInput,
    TeamMeasured,
)
from products.data_catalog.backend.temporal.effectiveness.workflows import DataCatalogEffectivenessWorkflow
from products.data_catalog.backend.temporal.proposed_metrics.activities import (
    list_proposed_metrics_teams,
    report_proposed_metrics_run,
    suggest_for_team,
)
from products.data_catalog.backend.temporal.proposed_metrics.types import (
    DeleteExpiredInput,
    ProposedMetricsInput,
    SuggestTeamInput,
    TeamSuggested,
)
from products.data_catalog.backend.temporal.proposed_metrics.workflows import DataCatalogProposedMetricsWorkflow
from products.data_catalog.backend.temporal.usage_scan.activities import create_snapshot, find_uncovered
from products.data_catalog.backend.temporal.usage_scan.types import (
    CreateSnapshotInput,
    FinalizeSnapshotInput,
    ScanStepInput,
    SectionWritten,
)
from products.data_catalog.backend.temporal.usage_scan.workflows import (
    _BOUNDED_RETRY_POLICY,
    _FINALIZE_TIMEOUT,
    _STEP_RETRY_POLICY,
    _STEPS,
    EVERY_STEP_FAILED_MESSAGE,
    STEP_FAILED_MESSAGE,
    STEP_SKIPPED_MESSAGE,
    DataCatalogUsageScanWorkflow,
    DataCatalogUsageScheduleWorkflow,
)

QUEUE = "test-data-catalog-usage-scan"
_ACTIVITIES = "products.data_catalog.backend.temporal.usage_scan.activities"
_CAPTURE = "products.data_catalog.backend.logic.proposed_metrics_capture"
SNAPSHOTS = {1: uuid.UUID(int=1), 2: uuid.UUID(int=2), 4: uuid.UUID(int=4)}
_SCHEDULED = TypedSearchAttributes(
    [SearchAttributePair(SearchAttributeKey.for_keyword("TemporalScheduledById"), "data-catalog-proposed-metrics")]
)


class _Capture:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.events: list[dict[str, Any]] = []

    def __call__(self, *, event_region: str | None) -> Callable[..., None]:
        def capture(*, distinct_id: str, event: str, properties: dict[str, Any]) -> None:
            self.events.append({"event": event, "region": event_region, **properties})
            if self.error is not None:
                raise self.error

        return capture

    def reported(self) -> list[dict[str, Any]]:
        for event in self.events:
            assert event.pop("duration_seconds") >= 0
        return self.events


@pytest_asyncio.fixture
async def environment() -> AsyncIterator[WorkflowEnvironment]:
    async with await WorkflowEnvironment.start_time_skipping() as env:
        yield env


@pytest_asyncio.fixture
async def scheduled_environment(environment: WorkflowEnvironment) -> WorkflowEnvironment:
    # A Temporal server defines the attribute that its schedules set, but the test server does not.
    await environment.client.operator_service.add_search_attributes(
        AddSearchAttributesRequest(
            namespace=environment.client.namespace,
            search_attributes={"TemporalScheduledById": IndexedValueType.INDEXED_VALUE_TYPE_KEYWORD},
        )
    )
    return environment


@pytest.mark.asyncio
async def test_a_failed_step_keeps_the_other_sections_and_only_a_full_failure_fails_the_scan(
    environment: WorkflowEnvironment,
) -> None:
    finalized: list[FinalizeSnapshotInput] = []
    created: list[CreateSnapshotInput] = []
    ran: list[tuple[int, str]] = []

    @activity.defn(name="data-catalog-usage-list-teams")
    async def list_teams() -> list[int]:
        return [1, 3, 2, 4]

    @activity.defn(name="data-catalog-usage-create-snapshot")
    async def create(input: CreateSnapshotInput) -> uuid.UUID:
        if input.team_id == 3:
            raise ApplicationError("A usage scan is already running for this team.", non_retryable=True)
        created.append(input)
        return SNAPSHOTS[input.team_id]

    def step(name: str) -> Callable[[ScanStepInput], Awaitable[SectionWritten]]:
        @activity.defn(name=name)
        async def run(input: ScanStepInput) -> SectionWritten:
            ran.append((input.team_id, name))
            if input.team_id == 2 or name == "data-catalog-usage-detect-adjusted-runs":
                raise ApplicationError("ClickHouse refused the query.", non_retryable=True)
            return SectionWritten(rows=1)

        return run

    @activity.defn(name="data-catalog-usage-finalize-snapshot")
    async def finalize(input: FinalizeSnapshotInput) -> None:
        finalized.append(input)
        if input.error == SCAN_STOPPED_MESSAGE:
            raise ApplicationError("The database refused the update.", non_retryable=True)

    async with Worker(
        environment.client,
        task_queue=QUEUE,
        workflows=[DataCatalogUsageScheduleWorkflow, DataCatalogUsageScanWorkflow],
        activities=[
            list_teams,
            create,
            step("data-catalog-usage-collect-metric-runs"),
            step("data-catalog-usage-stitch-sessions"),
            step("data-catalog-usage-detect-adjusted-runs"),
            step("data-catalog-usage-collect-topics"),
            step("data-catalog-usage-collect-table-sources"),
            step("data-catalog-usage-find-uncovered"),
            finalize,
        ],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ):
        result = await environment.client.execute_workflow(
            DataCatalogUsageScheduleWorkflow.run,
            None,
            id=f"test-{uuid.uuid4()}",
            task_queue=QUEUE,
            execution_timeout=timedelta(days=1),
        )

    # Team 4 comes after the failed close of team 2's row, and still gets its scan.
    assert result == {"teams": 4, "scanned": 2, "failed": 2}
    assert all(team != 3 for team, _ in ran)
    partial, failed, closed_by_parent, later_team = finalized
    assert (partial.snapshot_id, partial.error) == (SNAPSHOTS[1], None)
    assert [(step.section, step.reason) for step in partial.failed_sections] == [
        ("adjusted_runs", STEP_FAILED_MESSAGE),
        ("topics", STEP_SKIPPED_MESSAGE),
    ]
    assert (1, "data-catalog-usage-collect-topics") not in ran
    # Every step after the stitch reads its conversations, so it runs before the adjusted runs.
    assert [name for team, name in ran if team == 1][:3] == [
        "data-catalog-usage-collect-metric-runs",
        "data-catalog-usage-stitch-sessions",
        "data-catalog-usage-detect-adjusted-runs",
    ]
    assert (failed.snapshot_id, failed.error) == (SNAPSHOTS[2], EVERY_STEP_FAILED_MESSAGE)
    assert (closed_by_parent.snapshot_id, closed_by_parent.error) == (SNAPSHOTS[2], SCAN_STOPPED_MESSAGE)
    assert "ClickHouse" not in repr(finalized)
    assert later_team.snapshot_id == SNAPSHOTS[4]
    assert len({input.snapshot_id for input in created}) == 3


@pytest.mark.asyncio
async def test_a_deleted_team_stops_snapshot_retries() -> None:
    with patch(f"{_ACTIVITIES}.create_usage_snapshot", side_effect=Team.DoesNotExist):
        with pytest.raises(ApplicationError) as raised:
            await ActivityEnvironment().run(
                create_snapshot, CreateSnapshotInput(team_id=1, lookback_days=28, snapshot_id=uuid.UUID(int=9))
            )

    assert raised.value.non_retryable


def test_every_step_with_every_retry_fits_inside_the_scan_timeout() -> None:
    attempts = _STEP_RETRY_POLICY.maximum_attempts
    steps = attempts * sum((timeout for _, _, timeout, _ in _STEPS), timedelta())
    backoff = (attempts - 1) * len(_STEPS) * _STEP_RETRY_POLICY.initial_interval
    finalize = _BOUNDED_RETRY_POLICY.maximum_attempts * _FINALIZE_TIMEOUT

    assert steps + backoff + finalize < SCAN_EXECUTION_TIMEOUT


@pytest.mark.asyncio
async def test_a_failed_team_does_not_stop_the_effectiveness_run(environment: WorkflowEnvironment) -> None:
    @activity.defn(name="data-catalog-effectiveness-list-teams")
    async def list_teams() -> list[int]:
        return [1, 2, 3]

    @activity.defn(name="data-catalog-effectiveness-measure-team")
    async def measure(input: MeasureTeamInput) -> TeamMeasured:
        if input.team_id == 1:
            raise ApplicationError("ClickHouse refused the query.", non_retryable=True)
        return TeamMeasured(skipped=input.team_id == 3, analysis_sessions=5, rows=6)

    async with Worker(
        environment.client,
        task_queue=QUEUE,
        workflows=[DataCatalogEffectivenessWorkflow],
        activities=[list_teams, measure],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ):
        result = await environment.client.execute_workflow(
            DataCatalogEffectivenessWorkflow.run,
            EffectivenessInput(),
            id="effectiveness-run",
            task_queue=QUEUE,
        )

    assert result == {"teams": 3, "measured": 1, "skipped": 1, "failed": 1}


@pytest.mark.parametrize(
    "team_ids,ran,expected,reported",
    [
        (
            None,
            [1, 2, 3],
            {"teams": 3, "suggested": 1, "skipped": 1, "failed": 1, "draft_failures": 3, "expired": 5},
            {
                "started_by": "schedule",
                "teams_requested": 3,
                "teams_eligible": 3,
                "teams_suggested": 1,
                "teams_skipped": 1,
                "teams_failed": 1,
                "draft_failures": 3,
                "failed_error_types": {"ServerException": 1},
            },
        ),
        # Team 7 is not on the compute list, so a start that names it does not run it. A manual run does not clean up.
        (
            [2, 7],
            [2],
            {"teams": 2, "suggested": 1, "skipped": 1, "failed": 0, "draft_failures": 3, "expired": 0},
            {
                "started_by": "manual",
                "teams_requested": 2,
                "teams_eligible": 1,
                "teams_suggested": 1,
                "teams_skipped": 1,
                "teams_failed": 0,
                "draft_failures": 3,
                "failed_error_types": {},
            },
        ),
    ],
)
@pytest.mark.asyncio
async def test_a_failed_team_does_not_stop_the_proposed_metrics_run_and_only_eligible_teams_run(
    scheduled_environment: WorkflowEnvironment,
    team_ids: list[int] | None,
    ran: list[int],
    expected: dict[str, int],
    reported: dict[str, Any],
) -> None:
    windows: set[tuple[datetime, datetime]] = set()
    teams_run: list[int] = []
    cutoffs: list[datetime] = []
    capture = _Capture()

    @activity.defn(name="data-catalog-proposed-metrics-delete-expired")
    async def delete_expired(input: DeleteExpiredInput) -> int:
        cutoffs.append(input.renewed_before)
        return 5

    @activity.defn(name="data-catalog-proposed-metrics-list-teams")
    async def list_teams() -> list[int]:
        return [1, 2, 3]

    @activity.defn(name="data-catalog-proposed-metrics-suggest-for-team")
    async def suggest(input: SuggestTeamInput) -> TeamSuggested:
        windows.add((input.window_start, input.window_end))
        teams_run.append(input.team_id)
        if input.team_id == 1:
            raise ApplicationError("ClickHouse refused the query.", type="ServerException", non_retryable=True)
        if input.team_id == 3:
            return TeamSuggested(skipped=True)
        return TeamSuggested(skipped=False, drafted=4, proposals=2, draft_failures=3)

    with patch(f"{_CAPTURE}.ph_background_capture", capture), override_settings(CLOUD_DEPLOYMENT="EU"):
        async with Worker(
            scheduled_environment.client,
            task_queue=QUEUE,
            workflows=[DataCatalogProposedMetricsWorkflow],
            activities=[delete_expired, list_teams, suggest, report_proposed_metrics_run],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            result = await scheduled_environment.client.execute_workflow(
                DataCatalogProposedMetricsWorkflow.run,
                ProposedMetricsInput(team_ids=team_ids),
                id=f"test-{uuid.uuid4()}",
                task_queue=QUEUE,
                execution_timeout=timedelta(days=1),
                # The schedule starts its runs without team ids.
                search_attributes=_SCHEDULED if team_ids is None else TypedSearchAttributes.empty,
            )

    assert (result, teams_run) == (expected, ran)
    # Every team of one run reads the same window.
    [(start, end)] = windows
    assert end - start == timedelta(days=ProposedMetricsInput().lookback_days)
    assert [timedelta(days=30) <= end - cutoff < timedelta(days=30, minutes=1) for cutoff in cutoffs] == (
        [True] if team_ids is None else []
    )
    # The error message can hold the team's SQL, so only the error type reaches the event.
    assert capture.reported() == [
        {"event": RUN_FINISHED_EVENT, "region": "EU", "$process_person_profile": False, **reported}
    ]


@pytest.mark.asyncio
async def test_a_proposed_metrics_run_with_no_eligible_team_reports_even_when_the_capture_fails(
    scheduled_environment: WorkflowEnvironment,
) -> None:
    capture = _Capture(error=RuntimeError("The capture queue is full."))

    @activity.defn(name="data-catalog-proposed-metrics-delete-expired")
    async def delete_expired(input: DeleteExpiredInput) -> int:
        return 0

    @activity.defn(name="data-catalog-proposed-metrics-list-teams")
    async def list_teams() -> list[int]:
        return []

    with patch(f"{_CAPTURE}.ph_background_capture", capture), override_settings(CLOUD_DEPLOYMENT="US"):
        async with Worker(
            scheduled_environment.client,
            task_queue=QUEUE,
            workflows=[DataCatalogProposedMetricsWorkflow],
            activities=[delete_expired, list_teams, report_proposed_metrics_run],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            result = await scheduled_environment.client.execute_workflow(
                DataCatalogProposedMetricsWorkflow.run,
                ProposedMetricsInput(),
                id=f"test-{uuid.uuid4()}",
                task_queue=QUEUE,
                execution_timeout=timedelta(days=1),
                search_attributes=_SCHEDULED,
            )

    assert result == {"teams": 0, "suggested": 0, "skipped": 0, "failed": 0, "draft_failures": 0, "expired": 0}
    assert capture.reported() == [
        {
            "event": RUN_FINISHED_EVENT,
            "region": "US",
            "$process_person_profile": False,
            "started_by": "schedule",
            "teams_requested": 0,
            "teams_eligible": 0,
            "teams_suggested": 0,
            "teams_skipped": 0,
            "teams_failed": 0,
            "draft_failures": 0,
            "failed_error_types": {},
        }
    ]


@pytest.mark.parametrize(
    "run,reported",
    [
        (
            SuggestionRun(
                skipped=False,
                drafted=4,
                proposals=2,
                draft_failures=1,
                definition_failures=2,
                definitions_slow=1,
                definitions_unchecked=3,
            ),
            [
                {
                    "event": TEAM_SUGGESTED_EVENT,
                    "region": "EU",
                    "$process_person_profile": False,
                    "team_id": 5,
                    "drafted": 4,
                    "proposals": 2,
                    "draft_failures": 1,
                    "definition_failures": 2,
                    "definitions_slow": 1,
                    "definitions_unchecked": 3,
                }
            ],
        ),
        # The run event counts a skipped team, which did no work.
        (SuggestionRun(skipped=True), []),
    ],
)
@pytest.mark.asyncio
async def test_a_team_that_stored_its_suggestions_reports_its_counts(
    run: SuggestionRun, reported: list[dict[str, Any]]
) -> None:
    capture = _Capture()

    async def suggest(**_: Any) -> SuggestionRun:
        return run

    end = datetime(2026, 10, 20, tzinfo=UTC)
    with (
        patch("products.data_catalog.backend.temporal.proposed_metrics.activities.suggest_metrics_for_team", suggest),
        patch(f"{_CAPTURE}.ph_background_capture", capture),
        override_settings(CLOUD_DEPLOYMENT="EU"),
    ):
        result = await ActivityEnvironment().run(
            suggest_for_team, SuggestTeamInput(team_id=5, window_start=end - timedelta(days=28), window_end=end)
        )

    assert result == TeamSuggested(
        skipped=run.skipped, drafted=run.drafted, proposals=run.proposals, draft_failures=run.draft_failures
    )
    assert capture.reported() == reported


@pytest.mark.asyncio
async def test_an_unreadable_compute_list_fails_the_run_instead_of_taking_no_team() -> None:
    with patch(
        "products.data_catalog.backend.temporal.proposed_metrics.activities.teams_due_for_proposed_metrics",
        side_effect=ComputeListUnavailable("The payload is not an object with an organization_ids list."),
    ):
        with pytest.raises(ApplicationError) as raised:
            await ActivityEnvironment().run(list_proposed_metrics_teams)

    assert raised.value.non_retryable


def _thread_sensitive(function: Any, thread_sensitive: bool = False) -> Any:
    # The test's transaction is visible only on the test thread's database connection.
    return sync_to_async(function, thread_sensitive=True)


class TestUncoveredStepLeavesServedProjects(BaseTest):
    @parameterized.expand(
        [
            ("served_by_proposed_metrics", True, True, 0),
            ("not_on_the_compute_list", True, False, 7),
            ("no_ai_consent", False, True, 7),
            ("unreadable_compute_list", True, None, 7),
        ]
    )
    @override_settings(DEBUG=False)
    def test_the_uncovered_step_runs_only_for_projects_that_proposed_metrics_leave_out(
        self, _name: str, approved: bool, listed: bool | None, rows: int
    ) -> None:
        self.organization.is_ai_data_processing_approved = approved
        self.organization.save()
        payload = None if listed is None else {"organization_ids": [str(self.organization.id)] if listed else []}
        step_input = ScanStepInput(team_id=self.team.id, snapshot_id=uuid.uuid4())

        async def run() -> SectionWritten:
            return await ActivityEnvironment().run(find_uncovered, step_input)

        with (
            patch(
                "products.data_catalog.backend.logic.proposed_metrics_gate.posthoganalytics.evaluate_flags",
                return_value=SimpleNamespace(get_flag_payload=lambda _key: payload),
            ),
            patch(f"{_ACTIVITIES}.database_sync_to_async", _thread_sensitive),
            patch(f"{_ACTIVITIES}.find_uncovered_into_snapshot", AsyncMock(return_value=7)),
        ):
            written = async_to_sync(run)()

        assert written == SectionWritten(rows=rows)
