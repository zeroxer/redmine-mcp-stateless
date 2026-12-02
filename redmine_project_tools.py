"""Redmine project membership, version, category and time-entry tools."""
import re
from datetime import date
from typing import Annotated, Any, Literal

from pydantic import Field


VersionStatus = Literal["open", "locked", "closed"]
VersionSharing = Literal["none", "descendants", "hierarchy", "tree", "system"]
PageSize = Annotated[int, Field(ge=1, le=100)]
PageOffset = Annotated[int, Field(ge=0)]
PositiveId = Annotated[int, Field(gt=0)]
Hours = Annotated[float, Field(gt=0, allow_inf_nan=False)]
RoleIds = Annotated[list[PositiveId], Field(min_length=1)]


def _project(project_id: str) -> str:
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", project_id):
        raise ValueError("Use a numeric Redmine project ID or its identifier.")
    return f"/projects/{project_id}"


def _fields(**kwargs) -> dict[str, Any]:
    return {
        key: value.isoformat() if isinstance(value, date) else value
        for key, value in kwargs.items() if value is not None
    }


def _update(client, path: str, resource: str, fields: dict) -> dict[str, Any]:
    if not fields:
        raise ValueError("Provide at least one field to update.")
    client.api("PUT", path, payload={resource: fields})
    return client.api("GET", path)[resource]


def _delete(client, path: str, resource_id: int, *, params=None) -> dict[str, Any]:
    client.api("DELETE", path, params=params)
    return {"id": resource_id, "deleted": True}


def register(mcp, client) -> None:
    @mcp.tool()
    def list_roles() -> list[dict[str, Any]]:
        """List Redmine role IDs for project memberships."""
        return client().api("GET", "/roles.json")["roles"]

    @mcp.tool()
    def list_project_memberships(
        project_id: str, limit: PageSize = 25, offset: PageOffset = 0,
    ) -> dict[str, Any]:
        """List a project's users, groups and their roles, with Redmine pagination."""
        return client().api(
            "GET", f"{_project(project_id)}/memberships.json",
            params={"limit": limit, "offset": offset},
        )

    @mcp.tool()
    def get_membership(membership_id: PositiveId) -> dict[str, Any]:
        """Read a project membership and its roles."""
        return client().api("GET", f"/memberships/{membership_id}.json")["membership"]

    @mcp.tool()
    def add_project_membership(
        project_id: str, user_id: PositiveId, role_ids: RoleIds,
    ) -> dict[str, Any]:
        """Grant project membership to a Redmine user or group. Pass its principal ID as user_id."""
        return client().api(
            "POST", f"{_project(project_id)}/memberships.json",
            payload={"membership": {"user_id": user_id, "role_ids": role_ids}},
        )["membership"]

    @mcp.tool()
    def update_membership(membership_id: PositiveId, role_ids: RoleIds) -> dict[str, Any]:
        """Replace a project membership's roles and read the result."""
        return _update(client(), f"/memberships/{membership_id}.json", "membership", {"role_ids": role_ids})

    @mcp.tool()
    def delete_membership(membership_id: PositiveId) -> dict[str, Any]:
        """Remove a project membership by ID."""
        return _delete(client(), f"/memberships/{membership_id}.json", membership_id)

    @mcp.tool()
    def list_versions(project_id: str) -> list[dict[str, Any]]:
        """List a project's available target versions."""
        return client().api("GET", f"{_project(project_id)}/versions.json")["versions"]

    @mcp.tool()
    def get_version(version_id: PositiveId) -> dict[str, Any]:
        """Read one target version by ID."""
        return client().api("GET", f"/versions/{version_id}.json")["version"]

    @mcp.tool()
    def create_version(
        project_id: str, name: str, status: VersionStatus = "open", sharing: VersionSharing = "none",
        description: str | None = None, due_date: date | None = None, wiki_page_title: str | None = None,
    ) -> dict[str, Any]:
        """Create a target version in a project."""
        fields = _fields(name=name, status=status, sharing=sharing, description=description,
                         due_date=due_date, wiki_page_title=wiki_page_title)
        return client().api("POST", f"{_project(project_id)}/versions.json", payload={"version": fields})["version"]

    @mcp.tool()
    def update_version(
        version_id: PositiveId, name: str | None = None, status: VersionStatus | None = None,
        sharing: VersionSharing | None = None, description: str | None = None, due_date: date | None = None,
        wiki_page_title: str | None = None, clear_due_date: bool = False,
    ) -> dict[str, Any]:
        """Update a project version and read it back. Use clear_due_date to remove its date."""
        if clear_due_date and due_date is not None:
            raise ValueError("Provide due_date or clear_due_date.")
        fields = _fields(name=name, status=status, sharing=sharing, description=description,
                         due_date="" if clear_due_date else due_date, wiki_page_title=wiki_page_title)
        return _update(client(), f"/versions/{version_id}.json", "version", fields)

    @mcp.tool()
    def delete_version(version_id: PositiveId) -> dict[str, Any]:
        """Delete a target version if Redmine permits deletion."""
        return _delete(client(), f"/versions/{version_id}.json", version_id)

    @mcp.tool()
    def list_issue_categories(project_id: str) -> list[dict[str, Any]]:
        """List a project's issue categories and their default assignees."""
        return client().api("GET", f"{_project(project_id)}/issue_categories.json")["issue_categories"]

    @mcp.tool()
    def get_issue_category(category_id: PositiveId) -> dict[str, Any]:
        """Read one issue category by ID."""
        return client().api("GET", f"/issue_categories/{category_id}.json")["issue_category"]

    @mcp.tool()
    def create_issue_category(
        project_id: str, name: str, assigned_to_id: PositiveId | None = None,
    ) -> dict[str, Any]:
        """Create an issue category, optionally with a default assignee."""
        fields = _fields(name=name, assigned_to_id=assigned_to_id)
        return client().api(
            "POST", f"{_project(project_id)}/issue_categories.json", payload={"issue_category": fields},
        )["issue_category"]

    @mcp.tool()
    def update_issue_category(
        category_id: PositiveId, name: str | None = None, assigned_to_id: PositiveId | None = None,
        clear_assignee: bool = False,
    ) -> dict[str, Any]:
        """Update a category and read it back. Use clear_assignee to remove its default assignee."""
        if clear_assignee and assigned_to_id is not None:
            raise ValueError("Provide assigned_to_id or clear_assignee.")
        fields = _fields(name=name, assigned_to_id="" if clear_assignee else assigned_to_id)
        return _update(client(), f"/issue_categories/{category_id}.json", "issue_category", fields)

    @mcp.tool()
    def delete_issue_category(
        category_id: PositiveId, reassign_to_id: PositiveId | None = None,
    ) -> dict[str, Any]:
        """Delete a category. If provided, transfer matching issues to a category in the same project."""
        path = f"/issue_categories/{category_id}.json"
        current = client()
        if reassign_to_id is not None:
            source = current.api("GET", path)["issue_category"]
            target = current.api("GET", f"/issue_categories/{reassign_to_id}.json")["issue_category"]
            if reassign_to_id == category_id or source["project"]["id"] != target["project"]["id"]:
                raise ValueError("Reassign to a different category in the same project.")
        return _delete(current, path, category_id, params=_fields(reassign_to_id=reassign_to_id))

    @mcp.tool()
    def list_time_entries(
        project_id: str | None = None, issue_id: PositiveId | None = None, user_id: PositiveId | None = None,
        activity_id: PositiveId | None = None, spent_from: date | None = None, spent_to: date | None = None,
        limit: PageSize = 25, offset: PageOffset = 0,
    ) -> dict[str, Any]:
        """List logged time with Redmine pagination and optional project, issue, user, activity and date filters."""
        if spent_from and spent_to and spent_from > spent_to:
            raise ValueError("spent_from must be on or before spent_to.")
        params = _fields(project_id=project_id, issue_id=issue_id, user_id=user_id, activity_id=activity_id,
                         limit=limit, offset=offset, **{"from": spent_from, "to": spent_to})
        return client().api("GET", "/time_entries.json", params=params)

    @mcp.tool()
    def get_time_entry(time_entry_id: PositiveId) -> dict[str, Any]:
        """Read one logged time entry by ID."""
        return client().api("GET", f"/time_entries/{time_entry_id}.json")["time_entry"]

    @mcp.tool()
    def create_time_entry(
        hours: Hours, project_id: PositiveId | None = None, issue_id: PositiveId | None = None,
        spent_on: date | None = None, activity_id: PositiveId | None = None,
        comments: str | None = None, user_id: PositiveId | None = None,
    ) -> dict[str, Any]:
        """Log time against exactly one project or issue using its numeric ID."""
        if (project_id is None) == (issue_id is None):
            raise ValueError("Provide exactly one of project_id or issue_id.")
        fields = _fields(hours=hours, project_id=project_id, issue_id=issue_id, spent_on=spent_on,
                         activity_id=activity_id, comments=comments, user_id=user_id)
        return client().api("POST", "/time_entries.json", payload={"time_entry": fields})["time_entry"]

    @mcp.tool()
    def update_time_entry(
        time_entry_id: PositiveId, hours: Hours | None = None, spent_on: date | None = None,
        activity_id: PositiveId | None = None, comments: str | None = None, issue_id: PositiveId | None = None,
        project_id: PositiveId | None = None, user_id: PositiveId | None = None,
    ) -> dict[str, Any]:
        """Update an existing time entry and read it back."""
        if project_id is not None and issue_id is not None:
            raise ValueError("Provide at most one of project_id or issue_id.")
        fields = _fields(hours=hours, spent_on=spent_on, activity_id=activity_id, comments=comments,
                         issue_id=issue_id, project_id=project_id, user_id=user_id)
        return _update(client(), f"/time_entries/{time_entry_id}.json", "time_entry", fields)

    @mcp.tool()
    def delete_time_entry(time_entry_id: PositiveId) -> dict[str, Any]:
        """Delete a logged time entry by ID."""
        return _delete(client(), f"/time_entries/{time_entry_id}.json", time_entry_id)

    @mcp.tool()
    def list_project_time_entry_activities(project_id: str) -> list[dict[str, Any]]:
        """List the active time-entry activities available in a project."""
        project = client().api(
            "GET", f"{_project(project_id)}.json", params={"include": "time_entry_activities"},
        )["project"]
        return project.get("time_entry_activities", [])
