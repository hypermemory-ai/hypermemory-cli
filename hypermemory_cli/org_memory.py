"""Organization memory in server answers: the overview's `organizations` and recall's `organization_memory`.

Both are present only for users who belong to at least one organization. Recall's
`organization_memory.status` says what happened to the organization part of the call:

- included: the organization's results are attached (organization_id, name, graph_id, count, results)
- selection_required: the user belongs to several organizations and the call named none
- excluded: the call sent organization_id "none"
- selected_graph: the credential's own graph is that organization's graph, so the top-level
  results already are its memory (organization_id, name, graph_id)
- failed: the organization search failed (error); the top-level results are still valid

Parsing is strict: a shape outside this contract raises OrgMemoryError.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

STATUSES = ("included", "selection_required", "excluded", "selected_graph", "failed")


class OrgMemoryError(ValueError):
    """A server answer whose organization fields do not match the contract."""


@dataclass(frozen=True)
class Organization:
    organization_id: str
    name: str

    def label(self) -> str:
        return f"{self.name} ({self.organization_id})"

    def as_json(self) -> dict[str, str]:
        return {"organization_id": self.organization_id, "name": self.name}


@dataclass(frozen=True)
class OrgMemory:
    status: str
    organizations: list[Organization]
    organization_id: str | None = None
    name: str | None = None
    graph_id: str | None = None
    count: int | None = None
    results: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None


def _string(value: Any, where: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise OrgMemoryError(f"{where} must be a non-empty string, got {value!r}")
    return value


def parse_organizations(value: Any, where: str) -> list[Organization]:
    if not isinstance(value, list):
        raise OrgMemoryError(f"{where} must be a list")
    organizations = []
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            raise OrgMemoryError(f"{where}[{index}] must be an object")
        organizations.append(
            Organization(
                organization_id=_string(item.get("organization_id"), f"{where}[{index}].organization_id"),
                name=_string(item.get("name"), f"{where}[{index}].name"),
            )
        )
    return organizations


def overview_organizations(overview: Any) -> list[Organization]:
    """The caller's organizations from an overview answer; [] for a user in no organization (field absent)."""
    if not isinstance(overview, dict):
        raise OrgMemoryError("the overview answer is not an object")
    if "organizations" not in overview:
        return []
    return parse_organizations(overview["organizations"], "overview.organizations")


def from_recall(data: Any) -> OrgMemory | None:
    """The recall answer's organization_memory, or None for a user in no organization (field absent)."""
    if not isinstance(data, dict) or "organization_memory" not in data:
        return None
    value = data["organization_memory"]
    where = "organization_memory"
    if not isinstance(value, dict):
        raise OrgMemoryError(f"{where} must be an object")
    status = value.get("status")
    if status not in STATUSES:
        raise OrgMemoryError(f"{where}.status must be one of {', '.join(STATUSES)}, got {status!r}")
    organizations = parse_organizations(value.get("organizations"), f"{where}.organizations")
    if status in ("selection_required", "excluded"):
        return OrgMemory(status=status, organizations=organizations)
    if status == "failed":
        name = value.get("name")
        return OrgMemory(
            status=status,
            organizations=organizations,
            name=name if isinstance(name, str) and name.strip() else None,
            error=_string(value.get("error"), f"{where}.error"),
        )
    selected = {
        "organization_id": _string(value.get("organization_id"), f"{where}.organization_id"),
        "name": _string(value.get("name"), f"{where}.name"),
        "graph_id": _string(value.get("graph_id"), f"{where}.graph_id"),
    }
    if status == "selected_graph":
        return OrgMemory(status=status, organizations=organizations, **selected)
    results = value.get("results")
    if not isinstance(results, list) or not all(isinstance(item, dict) for item in results):
        raise OrgMemoryError(f"{where}.results must be a list of objects")
    count = value.get("count")
    if not isinstance(count, int) or isinstance(count, bool) or count < 0:
        raise OrgMemoryError(f"{where}.count must be a non-negative integer, got {count!r}")
    return OrgMemory(status=status, organizations=organizations, count=count, results=results, **selected)


def choices(organizations: list[Organization]) -> str:
    return ", ".join(org.label() for org in organizations)


def selection_notice(organizations: list[Organization]) -> str:
    """One line for a recall that included no organization memory because the project has no binding."""
    return (
        f"No organization memory included: you belong to {len(organizations)} organizations "
        f"({choices(organizations)}) and this project is not bound to one. "
        "Run `hm org use <organization_id>`, or `hm org use none` for personal memory only."
    )


def failure_notice(memory: OrgMemory) -> str:
    source = f"from {memory.name} " if memory.name else ""
    return f"Organization memory {source}failed: {memory.error}. The results shown are your own memory only."
