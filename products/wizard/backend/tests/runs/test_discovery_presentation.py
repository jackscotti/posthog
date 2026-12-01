from datetime import timedelta
from typing import Any
from uuid import uuid4

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from parameterized import parameterized

from posthog.models import Team, User
from posthog.models.oauth import OAuthAccessToken, OAuthApplication

from products.wizard.backend.facade import api as wizard_facade
from products.wizard.backend.facade.contracts import CreateWizardRunInput, LocalFolderWorkspace
from products.wizard.backend.facade.enums import WizardRunEnvironment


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
            for endpoint in ("discovery",)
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
            DISCOVERY,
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
