from collections.abc import Mapping
from typing import cast

from pydantic import JsonValue

from products.wizard.backend.facade.contracts import (
    WizardDiscovery,
    WizardDiscoveryProject,
    WizardDiscoverySelection,
    WizardProjectOption,
    WizardTraitSourceAnswer,
)
from products.wizard.backend.facade.enums import WizardProjectPickedBy, WizardRepoType, WizardTraitSource


def project_option_to_mapping(option: WizardProjectOption) -> dict[str, object]:
    return {
        "path": option.path,
        "framework": option.framework,
        "framework_name": option.framework_name,
        "eligible": option.eligible,
        "exclusion_reason": option.exclusion_reason,
        "is_main_app": option.is_main_app,
    }


def project_option_from_mapping(value: object) -> WizardProjectOption:
    option = _mapping(value)
    return WizardProjectOption(
        path=_string(option, "path"),
        framework=_optional_string(option, "framework"),
        framework_name=_optional_string(option, "framework_name"),
        eligible=_boolean(option, "eligible"),
        exclusion_reason=_optional_string(option, "exclusion_reason"),
        is_main_app=_boolean(option, "is_main_app"),
    )


def discovery_to_mapping(discovery: WizardDiscovery) -> dict[str, object]:
    return {
        "repo_type": discovery.repo_type.value,
        "workspace_tool": discovery.workspace_tool,
        "complete": discovery.complete,
        "project_count": discovery.project_count,
        "projects": [_project_to_mapping(project) for project in discovery.projects],
        "selection": _selection_to_mapping(discovery.selection) if discovery.selection is not None else None,
    }


def discovery_from_mapping(value: object) -> WizardDiscovery:
    discovery = _mapping(value)
    project_count = discovery.get("project_count")
    if not isinstance(project_count, int) or isinstance(project_count, bool):
        raise ValueError("Wizard discovery field 'project_count' must be an integer")
    selection = discovery.get("selection")
    return WizardDiscovery(
        repo_type=WizardRepoType(_string(discovery, "repo_type")),
        workspace_tool=_optional_string(discovery, "workspace_tool"),
        complete=_boolean(discovery, "complete"),
        project_count=project_count,
        projects=tuple(_project_from_mapping(project) for project in _list(discovery, "projects")),
        selection=_selection_from_mapping(selection) if selection is not None else None,
    )


def _project_to_mapping(project: WizardDiscoveryProject) -> dict[str, object]:
    return {
        "path": project.path,
        "traits": dict(project.traits),
        "sources": {
            trait: [_source_answer_to_mapping(answer) for answer in answers]
            for trait, answers in project.sources.items()
        },
        "unsettled": list(project.unsettled),
    }


def _project_from_mapping(value: object) -> WizardDiscoveryProject:
    project = _mapping(value)
    sources = _mapping(project.get("sources"))
    unsettled = _list(project, "unsettled")
    if not all(isinstance(name, str) for name in unsettled):
        raise ValueError("Wizard discovery field 'unsettled' must hold trait names")
    return WizardDiscoveryProject(
        path=_string(project, "path"),
        traits=cast(dict[str, JsonValue], dict(_mapping(project.get("traits")))),
        sources={
            trait: tuple(_source_answer_from_mapping(answer) for answer in _list(sources, trait)) for trait in sources
        },
        unsettled=tuple(str(name) for name in unsettled),
    )


def _source_answer_to_mapping(answer: WizardTraitSourceAnswer) -> dict[str, object]:
    mapping: dict[str, object] = {"source": answer.source.value, "value": answer.value}
    if answer.confidence is not None:
        mapping["confidence"] = answer.confidence
    return mapping


def _source_answer_from_mapping(value: object) -> WizardTraitSourceAnswer:
    answer = _mapping(value)
    confidence = answer.get("confidence")
    if confidence is not None and (not isinstance(confidence, int | float) or isinstance(confidence, bool)):
        raise ValueError("Wizard discovery field 'confidence' must be a number")
    return WizardTraitSourceAnswer(
        source=WizardTraitSource(_string(answer, "source")),
        value=cast(JsonValue, answer.get("value")),
        confidence=float(confidence) if confidence is not None else None,
    )


def _selection_to_mapping(selection: WizardDiscoverySelection) -> dict[str, object]:
    return {
        "program_id": selection.program_id,
        "projects": [project_option_to_mapping(option) for option in selection.projects],
        "default_project": selection.default_project,
        "selected_project": selection.selected_project,
        "picked_by": selection.picked_by.value,
    }


def _selection_from_mapping(value: object) -> WizardDiscoverySelection:
    selection = _mapping(value)
    return WizardDiscoverySelection(
        program_id=_string(selection, "program_id"),
        projects=tuple(project_option_from_mapping(option) for option in _list(selection, "projects")),
        default_project=_string(selection, "default_project"),
        selected_project=_string(selection, "selected_project"),
        picked_by=WizardProjectPickedBy(_string(selection, "picked_by")),
    )


def _mapping(value: object) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise ValueError("Wizard discovery must be an object")
    return value


def _list(mapping: Mapping[str, object], key: str) -> list[object]:
    value = mapping.get(key)
    if not isinstance(value, list):
        raise ValueError(f"Wizard discovery field {key!r} must be a list")
    return value


def _string(mapping: Mapping[str, object], key: str) -> str:
    value = mapping.get(key)
    if not isinstance(value, str):
        raise ValueError(f"Wizard discovery field {key!r} must be a string")
    return value


def _optional_string(mapping: Mapping[str, object], key: str) -> str | None:
    if mapping.get(key) is None:
        return None
    return _string(mapping, key)


def _boolean(mapping: Mapping[str, object], key: str) -> bool:
    value = mapping.get(key)
    if not isinstance(value, bool):
        raise ValueError(f"Wizard discovery field {key!r} must be a boolean")
    return value
