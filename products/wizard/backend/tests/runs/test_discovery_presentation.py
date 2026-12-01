from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

import time_machine
from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.core.cache import cache
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from parameterized import parameterized

from posthog.models import Team, User
from posthog.models.oauth import OAuthAccessToken, OAuthApplication

from products.wizard.backend.facade import api as wizard_facade
from products.wizard.backend.facade.contracts import CreateWizardRunInput, LocalFolderWorkspace
from products.wizard.backend.facade.enums import WizardRunEnvironment, WizardRunStatus


def _option(path: str, *, eligible: bool = True, exclusion_reason: str | None = None) -> dict[str, Any]:
    return {
        "path": path,
        "framework": "nextjs" if eligible else None,
        "framework_name": "Next.js" if eligible else None,
        "eligible": eligible,
        "exclusion_reason": exclusion_reason,
        "is_main_app": path == "apps/web",
    }


OPTIONS = [
    _option("apps/web"),
    _option("apps/api"),
    _option("packages/ui", eligible=False, exclusion_reason="library"),
]

ASK: dict[str, Any] = {
    "program_id": "posthog-integration",
    "projects": OPTIONS,
    "default_project": "apps/web",
    "timeout_seconds": 300,
}

DISCOVERY: dict[str, Any] = {
    "repo_type": "monorepo",
    "workspace_tool": "turbo",
    "complete": True,
    "project_count": 3,
    "projects": [
        {
            "path": "apps/api",
            "traits": {"framework": "nextjs", "posthogInstalled": "no", "installedSdks": ["stripe"]},
            "sources": {
                "framework": [
                    {"source": "static", "value": "nextjs", "confidence": None},
                    {"source": "decisions", "value": "nextjs", "confidence": 0.97},
                ]
            },
            "unsettled": [],
        }
    ],
    "selection": {
        "program_id": "posthog-integration",
        "projects": OPTIONS,
        "default_project": "apps/web",
        "selected_project": "apps/api",
        "picked_by": "app",
    },
}


class TestWizardRunDiscovery(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.wizard_run = wizard_facade.create_run(
            CreateWizardRunInput(
                team_id=self.team.id,
                created_by_id=self.user.id,
                program_id="posthog-integration",
                environment=WizardRunEnvironment.LOCAL,
                workspace=LocalFolderWorkspace(project_name="example-project"),
            )
        )
        self.run_url = f"/api/projects/{self.team.id}/wizard/runs/{self.wizard_run.id}/"
        self.discovery_url = f"{self.run_url}discovery/"
        self.selection_url = f"{self.run_url}project_selection/"
        self.answer_url = f"{self.selection_url}answer/"

    def _authenticate_agent(self, scope: str = "wizard_run:read wizard_run:write") -> None:
        application = OAuthApplication.objects.create(
            name="Wizard",
            user=self.user,
            organization=self.organization,
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            algorithm="RS256",
        )
        token = f"pha_{uuid4().hex}"
        OAuthAccessToken.objects.create(
            user=self.user,
            application=application,
            token=token,
            expires=timezone.now() + timedelta(hours=1),
            scope=scope,
            scoped_teams=[self.team.id],
        )
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

    def _sign_in(self) -> None:
        self.client.credentials()
        self.client.force_login(self.user)

    def _ask(self, **overrides: Any) -> dict[str, Any]:
        self._authenticate_agent()
        response = self.client.put(self.selection_url, {**ASK, **overrides}, format="json")
        assert response.status_code == 200, response.json()
        return response.json()

    def test_agent_reports_discovery_and_only_the_run_read_returns_it(self) -> None:
        self._authenticate_agent()

        with (
            patch("products.wizard.backend.logic.runs.pubsub.get_client") as redis,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.put(self.discovery_url, DISCOVERY, format="json")

        assert response.status_code == 204
        assert not response.content
        assert redis.return_value.publish.call_args.args == (
            f"wizard_runs:team:{self.team.id}:run:{self.wizard_run.id}",
            b"{}",
        )
        assert self.client.get(self.run_url).json()["discovery"] == DISCOVERY
        with CaptureQueriesContext(connection) as queries:
            listed = self.client.get(f"/api/projects/{self.team.id}/wizard/runs/").json()["results"]
        assert [run["id"] for run in listed] == [str(self.wizard_run.id)]
        assert "discovery" not in listed[0]
        assert not [query["sql"] for query in queries if '"discovery"' in query["sql"]]

    @parameterized.expand(
        [
            (endpoint, case, expected)
            for endpoint in ("discovery", "project_selection")
            for case, expected in (("session", 403), ("read_scope", 403), ("other_owner", 403), ("other_team", 404))
        ]
    )
    def test_only_the_runs_own_agent_writes(self, endpoint: str, case: str, expected: int) -> None:
        if case != "session":
            self._authenticate_agent("wizard_run:read" if case == "read_scope" else "wizard_run:write")
        run_id = self.wizard_run.id
        if case in ("other_owner", "other_team"):
            owner = User.objects.create_and_join(self.organization, "other@example.com", None)
            team = self.team if case == "other_owner" else Team.objects.create(organization=self.organization)
            run_id = wizard_facade.create_run(
                CreateWizardRunInput(
                    team_id=team.id,
                    created_by_id=owner.id,
                    program_id="posthog-integration",
                    environment=WizardRunEnvironment.LOCAL,
                    workspace=LocalFolderWorkspace(project_name="another-project"),
                )
            ).id

        response = self.client.put(
            f"/api/projects/{self.team.id}/wizard/runs/{run_id}/{endpoint}/",
            DISCOVERY if endpoint == "discovery" else ASK,
            format="json",
        )

        assert response.status_code == expected

    @parameterized.expand(
        [
            ("too_many_projects", {"projects": [{**DISCOVERY["projects"][0], "path": f"apps/{n}"} for n in range(26)]}),
            (
                "too_many_options",
                {"selection": {**DISCOVERY["selection"], "projects": [_option(f"apps/{n}") for n in range(26)]}},
            ),
            (
                "too_large",
                {"projects": [{**DISCOVERY["projects"][0], "traits": {"notes": "x" * (64 * 1024)}}]},
            ),
            (
                "unknown_source",
                {
                    "projects": [
                        {**DISCOVERY["projects"][0], "sources": {"framework": [{"source": "guess", "value": 1}]}}
                    ]
                },
            ),
            ("null_character", {"projects": [{**DISCOVERY["projects"][0], "traits": {"note": "a\u0000b"}}]}),
        ]
    )
    def test_discovery_over_a_limit_is_rejected_and_not_stored(self, _name: str, overrides: dict[str, Any]) -> None:
        self._authenticate_agent()

        response = self.client.put(self.discovery_url, {**DISCOVERY, **overrides}, format="json")

        assert response.status_code == 400
        assert self.client.get(self.run_url).json()["discovery"] is None

    @parameterized.expand([(300, 300), (3600, 900)])
    def test_run_asks_for_a_project_and_the_app_answers(self, timeout_seconds: int, expected_wait: int) -> None:
        with (
            patch("products.wizard.backend.logic.runs.pubsub.get_client") as redis,
            self.captureOnCommitCallbacks(execute=True),
        ):
            asked = self._ask(timeout_seconds=timeout_seconds)
        assert redis.return_value.publish.call_count == 1

        assert asked["status"] == "pending"
        assert asked["projects"] == OPTIONS
        assert asked["selected_project"] is None
        waited = datetime.fromisoformat(asked["expires_at"]) - datetime.fromisoformat(asked["asked_at"])
        assert waited == timedelta(seconds=expected_wait)
        with CaptureQueriesContext(connection) as queries:
            assert self.client.get(self.selection_url).json() == asked
        assert not [query["sql"] for query in queries if '"discovery"' in query["sql"]]
        assert self.client.get(self.run_url).json()["project_selection"] == asked

        self._sign_in()
        with (
            patch("products.wizard.backend.logic.runs.pubsub.get_client") as redis,
            self.captureOnCommitCallbacks(execute=True),
        ):
            answered = self.client.post(self.answer_url, {"project": "apps/api"}, format="json")
        assert redis.return_value.publish.call_count == 1

        assert answered.status_code == 200
        assert answered.json() == {
            **asked,
            "status": "answered",
            "selected_project": "apps/api",
            "answered_at": answered.json()["answered_at"],
        }
        assert answered.json()["answered_at"] is not None
        self._authenticate_agent()
        assert self.client.get(self.selection_url).json() == answered.json()

    def test_a_selection_expires_when_nobody_answers(self) -> None:
        with time_machine.travel("2026-05-19T10:00:00Z", tick=False) as clock:
            self._ask()
            clock.shift(timedelta(seconds=301))

            assert self.client.get(self.selection_url).json()["status"] == "expired"
            assert self.client.get(self.run_url).json()["project_selection"]["status"] == "expired"
            self._sign_in()
            response = self.client.post(self.answer_url, {"project": "apps/api"}, format="json")

        assert response.status_code == 409
        assert response.json()["code"] == "selection_not_pending"

    @parameterized.expand(
        [
            ("excluded_project", "packages/ui", 400),
            ("unknown_project", "apps/missing", 400),
            ("already_answered", "apps/web", 409),
            ("run_finished", "apps/web", 409),
            ("agent_token", "apps/web", 403),
            ("teammate", "apps/web", 403),
        ]
    )
    def test_answer_is_refused(self, case: str, project: str, expected: int) -> None:
        self._ask()
        self._sign_in()
        if case == "already_answered":
            self.client.post(self.answer_url, {"project": "apps/api"}, format="json")
        if case == "run_finished":
            wizard_facade.update_run_status(self.team.id, self.wizard_run.id, WizardRunStatus.CANCELLED)
        if case == "agent_token":
            self._authenticate_agent()
        if case == "teammate":
            self.client.force_login(User.objects.create_and_join(self.organization, "teammate@example.com", None))

        response = self.client.post(self.answer_url, {"project": project}, format="json")

        assert response.status_code == expected
        self._sign_in()
        selected = self.client.get(self.selection_url).json()["selected_project"]
        assert selected == ("apps/api" if case == "already_answered" else None)

    @override_settings(WIZARD_RUN_PROJECT_SELECTION_POLL_THROTTLE_RATE="1/minute")
    def test_reading_the_selection_has_its_own_rate_limit(self) -> None:
        self._ask()
        cache.clear()

        first = self.client.get(self.selection_url)
        second = self.client.get(self.selection_url)

        assert first.status_code == 200
        assert second.status_code == 429
        assert self.client.get(self.run_url).status_code == 200

    @override_settings(WIZARD_RUN_READ_THROTTLE_RATE="1/minute")
    def test_the_apps_read_limit_does_not_stop_a_waiting_run(self) -> None:
        self._ask()
        cache.clear()

        assert self.client.get(self.run_url).status_code == 200
        assert self.client.get(self.run_url).status_code == 429
        assert [self.client.get(self.selection_url).status_code for _ in range(3)] == [200, 200, 200]

    def test_nothing_asked_reads_as_not_found(self) -> None:
        assert self.client.get(self.selection_url).status_code == 404
        assert (
            self.client.get(f"/api/projects/{self.team.id}/wizard/runs/{uuid4()}/project_selection/").status_code == 404
        )
        assert self.client.post(self.answer_url, {"project": "apps/web"}, format="json").status_code == 404
        assert self.client.get(self.run_url).json()["project_selection"] is None

    @parameterized.expand([("finished_run", "run_not_active"), ("second_ask", "selection_already_asked")])
    def test_an_ask_is_refused(self, case: str, code: str) -> None:
        if case == "finished_run":
            wizard_facade.update_run_status(self.team.id, self.wizard_run.id, WizardRunStatus.COMPLETED)
        else:
            self._ask()
            self._sign_in()
            self.client.post(self.answer_url, {"project": "apps/api"}, format="json")
        self._authenticate_agent()

        response = self.client.put(self.selection_url, ASK, format="json")

        assert response.status_code == 409
        assert response.json()["code"] == code
        if case == "second_ask":
            assert self.client.get(self.selection_url).json()["selected_project"] == "apps/api"

    @parameterized.expand(
        [
            ("duplicate_paths", [_option("apps/web"), _option("apps/web")]),
            ("no_eligible_project", [_option("packages/ui", eligible=False, exclusion_reason="library")]),
        ]
    )
    def test_an_ask_nobody_could_answer_is_rejected(self, _name: str, projects: list[dict[str, Any]]) -> None:
        self._authenticate_agent()

        response = self.client.put(self.selection_url, {**ASK, "projects": projects}, format="json")

        assert response.status_code == 400
        assert self.client.get(self.selection_url).status_code == 404
