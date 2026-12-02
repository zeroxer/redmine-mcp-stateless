"""Native Redmine relations and watcher operations."""
from threading import Lock
from typing import Any, Literal

from redmine_mcp_server import RedmineError


RelationType = Literal[
    "relates", "duplicates", "duplicated", "blocks", "blocked",
    "precedes", "follows", "copied_to", "copied_from",
]
INVERSE = {
    "relates": "relates",
    "duplicates": "duplicated", "duplicated": "duplicates",
    "blocks": "blocked", "blocked": "blocks",
    "precedes": "follows", "follows": "precedes",
    "copied_to": "copied_from", "copied_from": "copied_to",
}
_relation_locks = [Lock() for _ in range(64)]


def _relation_path(issue_id: int) -> str:
    return f"/issues/{issue_id}/relations.json"


def _relations(client, issue_id: int) -> list[dict[str, Any]]:
    return client.api("GET", _relation_path(issue_id))["relations"]


def _existing(relations, issue_id, issue_to_id, kind):
    direct = (issue_id, issue_to_id, kind)
    inverse = (issue_to_id, issue_id, INVERSE[kind])
    return next(
        (relation for relation in relations
         if (relation["issue_id"], relation["issue_to_id"], relation["relation_type"]) in (direct, inverse)),
        None,
    )


def _relation_result(relation, delay, created):
    if delay is not None and (relation.get("delay") or 0) != delay:
        raise RedmineError(
            f"Relation {relation['id']} has delay {relation.get('delay') or 0}. "
            f"Requested delay was {delay}."
        )
    return {**relation, "created": created, "already_exists": not created, "verified": True}


def _ensure_relation(current, issue_id, issue_to_id, relation_type, delay):
    existing = _existing(_relations(current, issue_id), issue_id, issue_to_id, relation_type)
    if existing is not None:
        return _relation_result(existing, delay, created=False)
    fields = {"issue_to_id": issue_to_id, "relation_type": relation_type}
    if delay is not None:
        fields["delay"] = delay
    try:
        result = current.api("POST", _relation_path(issue_id), payload={"relation": fields})
    except RedmineError as exc:
        if exc.status not in (409, 422):
            raise
        existing = _existing(_relations(current, issue_id), issue_id, issue_to_id, relation_type)
        if existing is None:
            raise
        return _relation_result(existing, delay, created=False)

    created = result.get("relation", {})
    try:
        confirmed = _existing(_relations(current, issue_id), issue_id, issue_to_id, relation_type)
    except RedmineError:
        confirmed = None
    if confirmed is not None and confirmed["id"] == created.get("id"):
        return _relation_result(confirmed, delay, created=True)
    return {
        **created, "created": True, "already_exists": False, "verified": False,
        "error": f"Read relations on issue #{issue_id} before repeating the write.",
    }


def _watchers(client, issue_id: int) -> list[dict[str, Any]]:
    issue = client.api("GET", f"/issues/{issue_id}.json", params={"include": "watchers"})["issue"]
    if "watchers" not in issue:
        raise RedmineError(f"Redmine did not expose watchers for issue #{issue_id}.")
    return issue["watchers"]


def _watcher_change(client, method: str, issue_id: int, user_id: int) -> dict[str, Any]:
    wanted = method == "POST"
    path = (f"/issues/{issue_id}/watchers.json" if wanted
            else f"/issues/{issue_id}/watchers/{user_id}.json")
    try:
        client.api(method, path, payload={"user_id": user_id} if wanted else None)
    except RedmineError as exc:
        if exc.status not in ((409, 422) if wanted else (404,)):
            raise
        if any(watcher["id"] == user_id for watcher in _watchers(client, issue_id)) != wanted:
            raise
        return {"issue_id": issue_id, "user_id": user_id, "watching": wanted, "verified": True}
    try:
        watching = any(watcher["id"] == user_id for watcher in _watchers(client, issue_id))
    except RedmineError:
        return {"issue_id": issue_id, "user_id": user_id, "watching": None, "verified": False}
    return {"issue_id": issue_id, "user_id": user_id, "watching": watching, "verified": watching == wanted}


def register(mcp, client):
    @mcp.tool()
    def list_issue_relations(issue_id: int) -> list[dict[str, Any]]:
        """List the native relations on an issue, including the stored direction and delay."""
        return _relations(client(), issue_id)

    @mcp.tool()
    def get_issue_relation(relation_id: int) -> dict[str, Any]:
        """Read one native Redmine relation by its ID."""
        return client().api("GET", f"/relations/{relation_id}.json")["relation"]

    @mcp.tool()
    def create_issue_relation(
        issue_id: int, issue_to_id: int, relation_type: RelationType, delay: int | None = None
    ) -> dict[str, Any]:
        """Ensure a native relation exists and verify it by reading back the relation list.

        The type is relative to issue_id. Equivalent inverse or repeated requests
        return the existing relation. Delay is in days for precedes/follows only.
        """
        if issue_id == issue_to_id:
            raise ValueError("An issue cannot be related to itself.")
        if delay is not None and relation_type not in ("precedes", "follows"):
            raise ValueError("Delay applies to precedes and follows.")
        pair = tuple(sorted((issue_id, issue_to_id)))
        with _relation_locks[hash(pair) % len(_relation_locks)]:
            return _ensure_relation(client(), issue_id, issue_to_id, relation_type, delay)

    @mcp.tool()
    def delete_issue_relation(issue_id: int, relation_id: int) -> dict[str, Any]:
        """Delete a native relation that belongs to the given issue, then check it is absent."""
        current = client()
        if not any(relation["id"] == relation_id for relation in _relations(current, issue_id)):
            raise ValueError(f"Relation {relation_id} was not found on issue #{issue_id}.")
        current.api("DELETE", f"/relations/{relation_id}.json")
        try:
            verified = all(relation["id"] != relation_id for relation in _relations(current, issue_id))
        except RedmineError:
            verified = False
        return {"id": relation_id, "issue_id": issue_id, "deleted": True, "verified": verified}

    @mcp.tool()
    def list_issue_watchers(issue_id: int) -> list[dict[str, Any]]:
        """List watchers when the caller has Redmine's permission to see them."""
        return _watchers(client(), issue_id)

    @mcp.tool()
    def add_issue_watcher(issue_id: int, user_id: int) -> dict[str, Any]:
        """Add a watcher and verify membership when the caller may view watchers."""
        return _watcher_change(client(), "POST", issue_id, user_id)

    @mcp.tool()
    def remove_issue_watcher(issue_id: int, user_id: int) -> dict[str, Any]:
        """Remove a watcher and verify its absence when the caller may view watchers."""
        return _watcher_change(client(), "DELETE", issue_id, user_id)
