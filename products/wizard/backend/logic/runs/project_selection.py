from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime, timedelta

from products.wizard.backend.facade.config import WIZARD_PROJECT_SELECTION_MAX_WAIT
from products.wizard.backend.facade.contracts import AskWizardProjectSelectionInput, WizardProjectSelectionDTO
from products.wizard.backend.facade.enums import WizardProjectSelectionStatus
from products.wizard.backend.facade.errors import WizardProjectNotEligibleError, WizardProjectSelectionNotPendingError
from products.wizard.backend.logic.discovery import project_option_from_mapping, project_option_to_mapping


def selection_status(
    *, answered_at: datetime | None, expires_at: datetime, now: datetime
) -> WizardProjectSelectionStatus:
    if answered_at is not None:
        return WizardProjectSelectionStatus.ANSWERED
    if now > expires_at:
        return WizardProjectSelectionStatus.EXPIRED
    return WizardProjectSelectionStatus.PENDING


def ask(params: AskWizardProjectSelectionInput, now: datetime) -> WizardProjectSelectionDTO:
    wait = min(timedelta(seconds=params.timeout_seconds), WIZARD_PROJECT_SELECTION_MAX_WAIT)
    return WizardProjectSelectionDTO(
        status=WizardProjectSelectionStatus.PENDING,
        program_id=params.program_id,
        projects=params.projects,
        default_project=params.default_project,
        selected_project=None,
        asked_at=now,
        expires_at=now + wait,
        answered_at=None,
    )


def answer(selection: WizardProjectSelectionDTO, project: str, now: datetime) -> WizardProjectSelectionDTO:
    status = selection_status(answered_at=selection.answered_at, expires_at=selection.expires_at, now=now)
    if status != WizardProjectSelectionStatus.PENDING:
        raise WizardProjectSelectionNotPendingError
    if not any(option.eligible and option.path == project for option in selection.projects):
        raise WizardProjectNotEligibleError
    return replace(
        selection,
        status=WizardProjectSelectionStatus.ANSWERED,
        selected_project=project,
        answered_at=now,
    )


def selection_to_record(selection: WizardProjectSelectionDTO) -> dict[str, object]:
    # The status is not stored: it follows from the answer, the expiry and the clock on every read.
    return {
        "program_id": selection.program_id,
        "projects": [project_option_to_mapping(option) for option in selection.projects],
        "default_project": selection.default_project,
        "selected_project": selection.selected_project,
        "asked_at": selection.asked_at.isoformat(),
        "expires_at": selection.expires_at.isoformat(),
        "answered_at": selection.answered_at.isoformat() if selection.answered_at is not None else None,
    }


def selection_from_record(record: object, now: datetime) -> WizardProjectSelectionDTO:
    if not isinstance(record, Mapping):
        raise ValueError("Wizard project selection must be an object")
    projects = record.get("projects")
    if not isinstance(projects, list):
        raise ValueError("Wizard project selection field 'projects' must be a list")
    selected_project = record.get("selected_project")
    if selected_project is not None and not isinstance(selected_project, str):
        raise ValueError("Wizard project selection field 'selected_project' must be a string")
    answered_at = record.get("answered_at")
    answered = _timestamp(answered_at) if answered_at is not None else None
    expires_at = _timestamp(record.get("expires_at"))
    return WizardProjectSelectionDTO(
        status=selection_status(answered_at=answered, expires_at=expires_at, now=now),
        program_id=_string(record, "program_id"),
        projects=tuple(project_option_from_mapping(option) for option in projects),
        default_project=_string(record, "default_project"),
        selected_project=selected_project,
        asked_at=_timestamp(record.get("asked_at")),
        expires_at=expires_at,
        answered_at=answered,
    )


def _string(record: Mapping[str, object], key: str) -> str:
    value = record.get(key)
    if not isinstance(value, str):
        raise ValueError(f"Wizard project selection field {key!r} must be a string")
    return value


def _timestamp(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError("Wizard project selection timestamps must be strings")
    return datetime.fromisoformat(value)
