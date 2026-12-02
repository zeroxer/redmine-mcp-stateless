#!/usr/bin/env python3
import contextvars
import logging
import logging.handlers
import os
from typing import Any, Dict, List, Literal, Optional

import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from redmine_attachments import AttachmentStaging
import redmine_attachment_tools
import redmine_project_tools
import redmine_relation_tools
from redmine_mcp_server import ClearableIssueField, IssueAttachment, IssueFields, IssueFilters, RedmineClient, RedmineError

LOG_DIR = "/var/log/redmine-mcp-stateless"

logger = logging.getLogger("redmine-mcp-stateless")
logger.setLevel(logging.INFO)

_fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")

try:
    os.makedirs(LOG_DIR, exist_ok=True)
    _fh = logging.handlers.RotatingFileHandler(
        os.path.join(LOG_DIR, "server.log"),
        maxBytes=10 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    _fh.setFormatter(_fmt)
    logger.addHandler(_fh)
except OSError:
    pass  # Skip file logging if directory is not writable (e.g. Glama inspection)

_sh = logging.StreamHandler()
_sh.setFormatter(_fmt)
logger.addHandler(_sh)

_redmine_url: contextvars.ContextVar[str] = contextvars.ContextVar("redmine_url", default="")
_redmine_key: contextvars.ContextVar[str] = contextvars.ContextVar("redmine_key", default="")


class _CredentialsMiddleware:
    """
    ASGI middleware.
    Reads X-Redmine-URL / X-Redmine-API-Key from HTTP request headers
    and propagates them to handlers via ContextVar.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            headers = dict(scope.get("headers", []))
            url = headers.get(b"x-redmine-url", b"").decode()
            key = headers.get(b"x-redmine-api-key", b"").decode()

            if not url or not key:
                logger.warning(
                    "X-Redmine-URL or X-Redmine-API-Key header is missing"
                )

            tok_url = _redmine_url.set(url)
            tok_key = _redmine_key.set(key)
            try:
                await self.app(scope, receive, send)
            finally:
                _redmine_url.reset(tok_url)
                _redmine_key.reset(tok_key)
        else:
            await self.app(scope, receive, send)


def _client() -> RedmineClient:
    """Return a RedmineClient using credentials from ContextVar (SSE) or env vars (stdio)."""
    if os.environ.get("MCP_TRANSPORT") == "stdio":
        url = os.environ.get("REDMINE_URL", "")
        key = os.environ.get("REDMINE_API_KEY", "")
        if not url or not key:
            raise ValueError(
                "REDMINE_URL and REDMINE_API_KEY environment variables are required"
            )
    else:
        url = _redmine_url.get()
        key = _redmine_key.get()
        if not url or not key:
            raise ValueError(
                "X-Redmine-URL and X-Redmine-API-Key headers are required"
            )
    return RedmineClient(url, key)


# The SDK's DNS rebinding protection returns 421 when the Host header
# changes through a proxy/gateway, so disable it here.
# Access control is expected to be enforced at the infrastructure level
# (e.g. reverse proxy).
# see: https://github.com/modelcontextprotocol/python-sdk/issues/1798
mcp = FastMCP(
    "redmine-mcp-stateless-server",
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=False,
    ),
)
_attachment_staging = AttachmentStaging()
redmine_attachment_tools.register(mcp, _client)
redmine_project_tools.register(mcp, _client)
redmine_relation_tools.register(mcp, _client)


def _resolve_attachments(client: RedmineClient, attachments: Optional[List[IssueAttachment]]) -> List[IssueAttachment]:
    return [
        item.model_copy(update={"token": _attachment_staging.resolve_token(client.attachment_owner, item.token, item.filename)})
        for item in attachments or []
    ]


@mcp.tool()
def begin_attachment_upload(filename: str, size: int) -> Dict[str, Any]:
    """Start uploading a client-local file. Pass its basename and exact byte count.

    Returns upload_id and chunk_size (maximum raw bytes per chunk). Keep the same
    authenticated Redmine connection for all calls. Use the local attachment CLI
    to send screenshots and video programmatically without pasting base64 into chat.
    Staging expires after 30 minutes and is cleared when the MCP worker restarts.
    """
    return _attachment_staging.begin(_client().attachment_owner, filename, size)


@mcp.tool()
def append_attachment_upload(upload_id: str, offset: int, data_base64: str) -> Dict[str, int]:
    """Send one base64 file chunk at its raw byte offset, starting at offset 0.

    Returns next_offset. An already received identical chunk can be retried.
    """
    return _attachment_staging.append(_client().attachment_owner, upload_id, offset, data_base64)


@mcp.tool()
def finish_attachment_upload(upload_id: str) -> Dict[str, Any]:
    """Finish a staged file upload and return its scoped token, filename and Redmine ID.

    Attach it by passing its token and filename to create_issue or update_issue.
    A file is attached only after that tool confirms the ID from Redmine.
    """
    client = _client()
    return _attachment_staging.finish(client.attachment_owner, upload_id, client.upload_attachment)


@mcp.tool()
def list_projects() -> List[Dict[str, Any]]:
    """Returns a list of Redmine projects."""
    logger.info("tool=list_projects")
    try:
        return _client().list_projects()
    except RedmineError as e:
        logger.error(f"list_projects error: {e}")
        raise


@mcp.tool()
def get_project(project_id: str) -> Dict[str, Any]:
    """Returns details of the specified project.

    Args:
        project_id: Project ID or identifier
    """
    logger.info(f"tool=get_project project_id={project_id}")
    try:
        return _client().get_project(project_id)
    except RedmineError as e:
        logger.error(f"get_project error: {e}")
        raise


@mcp.tool()
def list_issues(
    project_id: Optional[str] = None,
    status_id: Optional[str] = None,
    assigned_to_id: int | Literal["me"] | None = None,
    limit: int = 25,
    offset: int = 0,
    filters: IssueFilters | None = None,
) -> List[Dict[str, Any]]:
    """Returns a list of issues.

    Args:
        project_id: Project ID (all projects if omitted)
        status_id: Status ID or "open" / "closed" / "*"
        assigned_to_id: Assignee ID, or "me" for the current Redmine user
        limit: Number of results (max 100)
        offset: Starting offset
        filters: IDs, tracker, parent, category, version, creation or update date ranges,
            custom-field filters and sorting. Explicit issue IDs include closed issues
            unless status_id is provided.
    """
    logger.info(
        f"tool=list_issues project_id={project_id} status_id={status_id} limit={limit}"
    )
    try:
        return _client().list_issues(
            project_id=project_id,
            status_id=status_id,
            assigned_to_id=assigned_to_id,
            limit=limit,
            offset=offset,
            filters=filters,
        )
    except RedmineError as e:
        logger.error(f"list_issues error: {e}")
        raise


@mcp.tool()
def get_issue(issue_id: int) -> Dict[str, Any]:
    """Read an issue's native relations, child issues, comments, audit history,
    attachments, and the watchers and workflow statuses visible to the caller.

    Args:
        issue_id: Issue number
    """
    logger.info(f"tool=get_issue issue_id={issue_id}")
    try:
        return _client().get_issue(issue_id)
    except RedmineError as e:
        logger.error(f"get_issue error: {e}")
        raise


@mcp.tool()
def create_issue(
    project_id: str,
    subject: str,
    description: Optional[str] = None,
    tracker_id: Optional[int] = None,
    status_id: Optional[int] = None,
    priority_id: Optional[int] = None,
    assigned_to_id: Optional[int] = None,
    attachments: Optional[List[IssueAttachment]] = None,
    fields: IssueFields | None = None,
    watcher_user_ids: list[int] | None = None,
) -> Dict[str, Any]:
    """Creates a new issue.

    Args:
        project_id: Project ID or identifier
        subject: Subject
        description: Description
        tracker_id: Tracker ID
        status_id: Status ID
        priority_id: Priority ID
        assigned_to_id: Assignee ID
        attachments: Optional files from finish_attachment_upload, one token and filename per file.
        fields: Optional category, target version, parent, dates, progress, estimated hours,
            privacy and custom fields. Omitted values are left to Redmine defaults.
        watcher_user_ids: IDs of users to add as watchers at creation.

    With attachments, inspect attachment_verification. If verified is false, the
    issue was saved but some attachment IDs could not be confirmed. Read the issue
    before retrying the write.
    """
    logger.info(f"tool=create_issue project_id={project_id} subject={subject!r}")
    try:
        client = _client()
        return client.create_issue(
            project_id=project_id,
            subject=subject,
            description=description,
            tracker_id=tracker_id,
            status_id=status_id,
            priority_id=priority_id,
            assigned_to_id=assigned_to_id,
            attachments=_resolve_attachments(client, attachments),
            fields=fields,
            watcher_user_ids=watcher_user_ids,
        )
    except RedmineError as e:
        logger.error(f"create_issue error: {e}")
        raise


@mcp.tool()
def update_issue(
    issue_id: int,
    subject: Optional[str] = None,
    description: Optional[str] = None,
    status_id: Optional[int] = None,
    priority_id: Optional[int] = None,
    assigned_to_id: Optional[int] = None,
    notes: Optional[str] = None,
    attachments: Optional[List[IssueAttachment]] = None,
    fields: IssueFields | None = None,
    project_id: int | None = None,
    tracker_id: int | None = None,
    private_notes: bool | None = None,
    clear_fields: list[ClearableIssueField] | None = None,
) -> Dict[str, Any]:
    """Updates an issue.

    Args:
        issue_id: Issue number
        subject: New subject
        description: New description
        status_id: New status ID
        priority_id: New priority ID
        assigned_to_id: New assignee ID
        notes: Comment
        attachments: Optional new files from finish_attachment_upload, one token and filename per file.
        fields: Optional category, target version, parent, dates, progress, estimated hours,
            privacy and custom fields.
        project_id: Numeric ID of the destination project.
        tracker_id: New tracker ID.
        private_notes: Whether the new comment is private.
        clear_fields: Explicitly clear fields such as assigned_to_id or parent_issue_id.

    With attachments, inspect attachment_verification. If verified is false, the
    issue was saved but some attachment IDs could not be confirmed. Read the issue
    before retrying the write.
    """
    logger.info(f"tool=update_issue issue_id={issue_id}")
    try:
        client = _client()
        return client.update_issue(
            issue_id=issue_id,
            subject=subject,
            description=description,
            status_id=status_id,
            priority_id=priority_id,
            assigned_to_id=assigned_to_id,
            notes=notes,
            attachments=_resolve_attachments(client, attachments),
            fields=fields,
            project_id=project_id,
            tracker_id=tracker_id,
            private_notes=private_notes,
            clear_fields=clear_fields,
        )
    except RedmineError as e:
        logger.error(f"update_issue error: {e}")
        raise


@mcp.tool()
def update_journal(
    journal_id: int, notes: str | None = None, private_notes: bool | None = None, issue_id: int | None = None,
) -> Dict[str, Any]:
    """Edits a journal (comment) on an issue. Requires Redmine 5.0+.

    Args:
        journal_id: Comment ID (journals[].id from get_issue response)
        notes: New comment content. Redmine removes an empty comment when its
            journal has no recorded field changes.
        private_notes: Change comment visibility, subject to Redmine permissions.
        issue_id: The parent issue ID, required when setting private_notes to true.
    """
    logger.info(f"tool=update_journal journal_id={journal_id}")
    try:
        return _client().update_journal(journal_id, notes, private_notes, issue_id)
    except RedmineError as e:
        logger.error(f"update_journal error: {e}")
        raise


@mcp.tool()
def list_statuses() -> List[Dict[str, Any]]:
    """Returns a list of available issue statuses."""
    logger.info("tool=list_statuses")
    try:
        return _client().list_statuses()
    except RedmineError as e:
        logger.error(f"list_statuses error: {e}")
        raise


@mcp.tool()
def list_trackers() -> List[Dict[str, Any]]:
    """Returns a list of available trackers."""
    logger.info("tool=list_trackers")
    try:
        return _client().list_trackers()
    except RedmineError as e:
        logger.error(f"list_trackers error: {e}")
        raise


@mcp.tool()
def list_priorities() -> List[Dict[str, Any]]:
    """Returns a list of available issue priorities. Used for priority_id in create_issue / update_issue."""
    logger.info("tool=list_priorities")
    try:
        return _client().list_priorities()
    except RedmineError as e:
        logger.error(f"list_priorities error: {e}")
        raise


@mcp.tool()
def search_issues_full(
    query: str,
    project_id: Optional[str] = None,
    limit: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Full-text search for issues by keyword. Returns results with description and all comments.
    Searches across subject, description, and all comments.

    Args:
        query: Search keyword
        project_id: Filter by project ID (all projects if omitted)
        limit: Maximum number of results (all results if omitted)
    """
    logger.info(f"tool=search_issues_full query={query!r} project_id={project_id}")
    try:
        return _client().search_issues_full(
            query=query,
            project_id=project_id,
            limit=limit,
        )
    except RedmineError as e:
        logger.error(f"search_issues_full error: {e}")
        raise


@mcp.tool()
def list_issues_with_journals(
    assigned_to_id: Optional[int] = None,
    project_id: Optional[str] = None,
    status_id: Optional[str] = None,
    limit: int = 25,
    offset: int = 0,
) -> List[Dict[str, Any]]:
    """Returns a list of issues with all comments. Useful for reviewing progress per assignee.

    Args:
        assigned_to_id: Assignee ID (obtain via list_users)
        project_id: Project ID (all projects if omitted)
        status_id: Status ID or "open" / "closed" / "*"
        limit: Number of issues to fetch (max 100)
        offset: Starting offset
    """
    logger.info(
        f"tool=list_issues_with_journals assigned_to_id={assigned_to_id} "
        f"project_id={project_id} status_id={status_id} limit={limit}"
    )
    try:
        return _client().list_issues_with_journals(
            assigned_to_id=assigned_to_id,
            project_id=project_id,
            status_id=status_id,
            limit=limit,
            offset=offset,
        )
    except RedmineError as e:
        logger.error(f"list_issues_with_journals error: {e}")
        raise


@mcp.tool()
def list_users() -> List[Dict[str, Any]]:
    """Returns a list of Redmine users. Useful for looking up assignee IDs by name.
    Note: May require Redmine administrator privileges."""
    logger.info("tool=list_users")
    try:
        return _client().list_users()
    except RedmineError as e:
        logger.error(f"list_users error: {e}")
        raise


if __name__ == "__main__":
    _transport = os.environ.get("MCP_TRANSPORT", "sse")

    if _transport == "stdio":
        logger.info("Starting Redmine MCP Server (stdio transport)")
        mcp.run()
    else:
        _port = int(os.environ.get("REDMINE_MCP_PORT", "8000"))
        logger.info(f"Starting Redmine MCP Server on 0.0.0.0:{_port}")

        inner_app = mcp.sse_app()
        app = _CredentialsMiddleware(inner_app)

        uvicorn.run(
            app,
            host="0.0.0.0",
            port=_port,
            log_level="info",
        )
