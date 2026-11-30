"""Access checks for a data quality caller, made through the authorization SDK."""

from typing import TYPE_CHECKING

from posthog.constants import AvailableFeature

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType

if TYPE_CHECKING:
    from posthog.models import Team


def can_access(team: "Team", subject: Subject | None, resource_type: ResourceType, action: Action) -> bool:
    """Whether ``subject`` may take ``action`` on the ``resource_type`` resources of ``team``."""
    return authorization.check(
        resource=Resource(type=resource_type, project_id=team.pk), action=action, subject=subject
    )


def can_edit_organization(team: "Team", subject: Subject | None) -> bool:
    return authorization.check(
        resource=Resource.organization(team.organization_id), action=Action.EDIT, subject=subject
    )


def access_controls_supported(team: "Team") -> bool:
    return team.organization.is_feature_available(AvailableFeature.ACCESS_CONTROL)
