import hashlib
import re
from datetime import date, datetime
from typing import Any, BinaryIO, Dict, List, Literal, Optional

import requests
from pydantic import BaseModel, ConfigDict, Field
from redminelib import Redmine
from redminelib.exceptions import (
    AuthError,
    ForbiddenError,
    ResourceNotFoundError,
)

from redmine_attachments import validate_filename


class IssueAttachment(BaseModel):
    token: str = Field(description="Token from finish_attachment_upload", max_length=128)
    filename: str = Field(description="Attachment filename returned by finish_attachment_upload")
    description: Optional[str] = Field(default=None, max_length=255)


class IssueCustomField(BaseModel):
    id: int = Field(gt=0)
    value: str | int | float | bool | list[str | int | float | bool] | None


ClearableIssueField = Literal[
    "assigned_to_id", "category_id", "fixed_version_id", "parent_issue_id",
    "start_date", "due_date", "estimated_hours",
]


class IssueFields(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category_id: int | None = Field(default=None, gt=0)
    fixed_version_id: int | None = Field(default=None, gt=0)
    parent_issue_id: int | None = Field(default=None, gt=0)
    start_date: date | None = None
    due_date: date | None = None
    done_ratio: int | None = Field(default=None, ge=0, le=100)
    estimated_hours: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    is_private: bool | None = None
    custom_fields: list[IssueCustomField] | None = None

    def api_fields(self) -> dict[str, Any]:
        data = self.model_dump(mode="json", exclude={"custom_fields"}, exclude_none=True)
        if self.custom_fields is not None:
            data["custom_fields"] = [field.model_dump(mode="json") for field in self.custom_fields]
        return data


class IssueFilters(BaseModel):
    model_config = ConfigDict(extra="forbid")

    issue_ids: list[int] | None = Field(default=None, min_length=1, max_length=100)
    tracker_id: int | None = Field(default=None, gt=0)
    category_id: int | None = Field(default=None, gt=0)
    fixed_version_id: int | None = Field(default=None, gt=0)
    parent_id: int | None = Field(default=None, gt=0)
    subproject_id: str | None = Field(default=None, description='Redmine filter, e.g. "!*" to exclude subprojects')
    created_from: date | None = None
    created_to: date | None = None
    updated_from: date | None = None
    updated_to: date | None = None
    custom_fields: dict[str, str] | None = Field(default=None, description="Redmine filter values keyed by custom field ID")
    sort: str | None = Field(default=None, description="Redmine sort string, e.g. updated_on:desc,id")

    def query_params(self) -> dict[str, Any]:
        params = self.model_dump(
            exclude={"issue_ids", "created_from", "created_to", "updated_from", "updated_to", "custom_fields"},
            exclude_none=True,
        )
        if self.issue_ids is not None:
            if any(issue_id <= 0 for issue_id in self.issue_ids):
                raise ValueError("Issue IDs must be positive.")
            params["issue_id"] = ",".join(map(str, self.issue_ids))
        for field, start, end in (
            ("created_on", self.created_from, self.created_to),
            ("updated_on", self.updated_from, self.updated_to),
        ):
            if start is not None and end is not None:
                if start > end:
                    raise ValueError(f"{field} start date must not be after the end date.")
                params[field] = f"><{start}|{end}"
            elif start is not None:
                params[field] = f">={start}"
            elif end is not None:
                params[field] = f"<={end}"
        for field_id, value in (self.custom_fields or {}).items():
            if not re.fullmatch(r"[1-9][0-9]*", field_id):
                raise ValueError("Custom field filter keys must be positive field IDs.")
            params[f"cf_{field_id}"] = value
        return params


def _attachment_id(token: str) -> int:
    match = re.fullmatch(r"([1-9][0-9]{0,18})\.[0-9a-fA-F]{1,128}", token)
    if not match:
        raise ValueError("Expected a Redmine upload token from finish_attachment_upload.")
    return int(match[1])


def _attachment_arguments(attachments: Optional[List[IssueAttachment]]) -> tuple[list[dict], list[int]]:
    uploads = []
    ids = []
    for attachment in attachments or []:
        validate_filename(attachment.filename)
        ids.append(_attachment_id(attachment.token))
        uploads.append(attachment.model_dump(exclude_none=True))
    if len(set(ids)) != len(ids):
        raise ValueError("Each attachment upload token can be used at most once per issue operation.")
    return uploads, ids


class RedmineError(Exception):
    """Redmine operation error"""

    def __init__(self, message: str, *, status: int | None = None):
        super().__init__(message)
        self.status = status


class RedmineClient:
    def __init__(self, url: str, api_key: str):
        self._url = url.rstrip("/")
        self._api_key = api_key
        self._redmine = Redmine(self._url, key=api_key)

    @property
    def attachment_owner(self) -> bytes:
        return hashlib.sha256(f"{self._url}\0{self._api_key}".encode()).digest()

    def api(self, method: str, path: str, *, params=None, payload=None) -> dict[str, Any]:
        """Make a Redmine API call with the current request's credentials."""
        try:
            with requests.request(
                method, self._url + path, params=params, json=payload,
                headers={"X-Redmine-API-Key": self._api_key, "Accept": "application/json"},
                timeout=(5, 30), allow_redirects=False,
            ) as response:
                if response.status_code == 204:
                    return {}
                try:
                    data = response.json()
                except ValueError:
                    data = None
                if not 200 <= response.status_code < 300:
                    errors = data.get("errors") if isinstance(data, dict) else None
                    detail = ""
                    if isinstance(errors, list) and errors:
                        message = ", ".join(map(str, errors))
                        if self._api_key:
                            message = message.replace(self._api_key, "[redacted]")
                        detail = f": {message[:500]}"
                    raise RedmineError(
                        f"Redmine {method} returned HTTP {response.status_code}{detail}",
                        status=response.status_code,
                    )
                if data is None and not response.content:
                    return {}
                if not isinstance(data, dict):
                    raise RedmineError("Redmine returned an unexpected JSON response.")
                return data
        except requests.RequestException as exc:
            raise RedmineError(f"Redmine {method} request did not complete.") from exc

    def download(self, path: str, offset: int, size: int, total: int) -> bytes:
        """Read a bounded range from a Redmine attachment URL built by the caller."""
        end = offset + size - 1
        if not (0 <= offset <= end < total and 0 < size <= 512 * 1024):
            raise ValueError("Invalid attachment byte range.")
        headers = {
            "X-Redmine-API-Key": self._api_key, "Accept-Encoding": "identity",
            "Range": f"bytes={offset}-{end}",
        }
        try:
            with requests.get(
                self._url + path, headers=headers, stream=True,
                timeout=(5, 30), allow_redirects=False,
            ) as response:
                if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                    raise RedmineError("Redmine returned an encoded attachment response.")
                if response.status_code == 206:
                    if response.headers.get("Content-Range") != f"bytes {offset}-{end}/{total}":
                        raise RedmineError("Redmine returned the wrong attachment byte range.")
                    start = 0
                elif response.status_code == 200:
                    # Some Redmine deployments serve the whole attachment regardless of Range.
                    if response.headers.get("Content-Length") not in (None, str(total)):
                        raise RedmineError("The attachment size changed during download.")
                    start = offset
                else:
                    raise RedmineError(
                        f"Redmine attachment download returned HTTP {response.status_code}.",
                        status=response.status_code,
                    )
                remaining = start
                data = bytearray()
                for chunk in response.iter_content(64 * 1024):
                    if remaining >= len(chunk):
                        remaining -= len(chunk)
                        continue
                    to_read = size - len(data)
                    data.extend(chunk[remaining:remaining + to_read])
                    remaining = 0
                    if len(data) == size:
                        return bytes(data)
                raise RedmineError("Redmine returned a truncated attachment.")
        except requests.RequestException as exc:
            raise RedmineError("Redmine attachment download did not complete.") from exc

    def upload_attachment(self, file: BinaryIO, filename: str) -> Dict[str, Any]:
        try:
            response = requests.post(
                f"{self._url}/uploads.json",
                params={"filename": filename},
                data=file,
                headers={"X-Redmine-API-Key": self._api_key, "Content-Type": "application/octet-stream"},
                timeout=(5, 60),
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            raise RedmineError("Could not complete the file upload to Redmine.") from exc
        if response.status_code != 201:
            try:
                errors = response.json().get("errors", [])
            except (ValueError, AttributeError):
                errors = []
            detail = ": " + "; ".join(str(error) for error in errors)[:350] if isinstance(errors, list) and errors else ""
            raise RedmineError(f"Redmine rejected the file upload (HTTP {response.status_code}){detail}")
        try:
            upload = response.json()["upload"]
            token = upload["token"]
            attachment_id = _attachment_id(token)
            if "id" in upload and int(upload["id"]) != attachment_id:
                raise ValueError("Upload ID does not match token.")
        except (KeyError, TypeError, ValueError) as exc:
            raise RedmineError("Redmine returned an invalid attachment upload response.") from exc
        return {"id": attachment_id, "token": token, "filename": filename}

    def list_projects(self) -> List[Dict[str, Any]]:
        try:
            return [_project_dict(p) for p in self._redmine.project.all()]
        except (AuthError, ForbiddenError) as e:
            raise RedmineError(f"Authentication failed: {e}") from e
        except Exception as e:
            raise RedmineError(f"list_projects failed: {e}") from e

    def get_project(self, project_id: str) -> Dict[str, Any]:
        try:
            return _project_dict(self._redmine.project.get(project_id))
        except ResourceNotFoundError:
            raise RedmineError(f"Project not found: {project_id}")
        except (AuthError, ForbiddenError) as e:
            raise RedmineError(f"Authentication failed: {e}") from e
        except Exception as e:
            raise RedmineError(f"get_project failed: {e}") from e

    def list_issues(
        self,
        project_id: Optional[str] = None,
        status_id: Optional[str] = None,
        assigned_to_id: int | Literal["me"] | None = None,
        limit: int = 25,
        offset: int = 0,
        filters: IssueFilters | None = None,
    ) -> List[Dict[str, Any]]:
        try:
            kwargs: Dict[str, Any] = {"limit": limit, "offset": offset}
            if filters is not None:
                kwargs.update(filters.query_params())
            if project_id is not None:
                kwargs["project_id"] = project_id if str(project_id).isdecimal() else self._redmine.project.get(project_id).id
            if status_id is not None:
                kwargs["status_id"] = status_id
            elif "issue_id" in kwargs:
                kwargs["status_id"] = "*"
            if assigned_to_id is not None:
                kwargs["assigned_to_id"] = assigned_to_id
            return [_issue_dict(i) for i in self._redmine.issue.filter(**kwargs)]
        except (AuthError, ForbiddenError) as e:
            raise RedmineError(f"Authentication failed: {e}") from e
        except Exception as e:
            raise RedmineError(f"list_issues failed: {e}") from e

    def get_issue(self, issue_id: int) -> Dict[str, Any]:
        try:
            raw = self.api(
                "GET", f"/issues/{issue_id}.json",
                params={"include": "journals,attachments,relations,children,watchers,allowed_statuses,changesets"},
            )["issue"]
            issue = self._redmine.issue.to_resource(raw)
            return _issue_dict(issue, details=raw)
        except RedmineError as exc:
            if exc.status == 404:
                raise RedmineError(f"Issue not found: #{issue_id}", status=404) from exc
            raise
        except Exception as e:
            raise RedmineError(f"get_issue failed: {e}") from e

    def _verify_attachments(self, issue: Dict[str, Any], expected_ids: list[int]) -> Dict[str, Any]:
        issue_id = issue["id"]
        verification: Dict[str, Any] = {"expected_ids": expected_ids}
        try:
            issue = self.get_issue(issue_id)
        except RedmineError:
            verification["error"] = f"Issue #{issue_id} was saved, but Redmine could not be read back. Read the issue before retrying the write."
        actual_ids = {attachment["id"] for attachment in issue.get("attachments", [])}
        missing_ids = [attachment_id for attachment_id in expected_ids if attachment_id not in actual_ids]
        verification.update(
            verified=not missing_ids,
            confirmed_ids=[attachment_id for attachment_id in expected_ids if attachment_id in actual_ids],
            unconfirmed_ids=missing_ids,
        )
        issue["attachment_verification"] = verification
        return issue

    def _require_privacy(self, actor: dict, project_id: int, permission: str, *, own_issue: bool = False) -> None:
        if actor["admin"]:
            return
        allowed = {permission}
        if own_issue and permission == "set_issues_private":
            allowed.add("set_own_issues_private")
        for membership in actor.get("memberships", []):
            if membership["project"]["id"] == project_id:
                for role in membership["roles"]:
                    permissions = self.api("GET", f"/roles/{role['id']}.json")["role"]["permissions"]
                    if allowed.intersection(permissions):
                        return
        raise RedmineError(
            f"Cannot confirm permission to set privacy in Redmine project {project_id}. Nothing was written.",
            status=403,
        )

    def _current_user(self) -> dict:
        return self.api("GET", "/users/current.json", params={"include": "memberships"})["user"]

    def create_issue(
        self,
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
        uploads, expected_ids = _attachment_arguments(attachments)
        try:
            kwargs: Dict[str, Any] = {
                "project_id": project_id,
                "subject": subject,
            }
            if description is not None:
                kwargs["description"] = description
            if tracker_id is not None:
                kwargs["tracker_id"] = tracker_id
            if status_id is not None:
                kwargs["status_id"] = status_id
            if priority_id is not None:
                kwargs["priority_id"] = priority_id
            if assigned_to_id is not None:
                kwargs["assigned_to_id"] = assigned_to_id
            if fields is not None:
                kwargs.update(fields.api_fields())
                if fields.is_private is True:
                    actor = self._current_user()
                    if not actor["admin"]:
                        self._require_privacy(actor, self.get_project(project_id)["id"], "set_issues_private", own_issue=True)
            if watcher_user_ids is not None:
                kwargs["watcher_user_ids"] = watcher_user_ids
            if uploads:
                kwargs["uploads"] = uploads
            issue = self._redmine.issue.create(**kwargs)
            if expected_ids:
                return self._verify_attachments({"id": issue.id}, expected_ids)
            if fields is not None or watcher_user_ids is not None:
                return self.get_issue(issue.id)
            return _issue_dict(issue)
        except RedmineError:
            raise
        except (AuthError, ForbiddenError) as e:
            raise RedmineError(f"Authentication failed: {e}") from e
        except Exception as e:
            raise RedmineError(f"create_issue failed: {e}") from e

    def update_issue(
        self,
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
        uploads, expected_ids = _attachment_arguments(attachments)
        try:
            kwargs: Dict[str, Any] = {}
            if subject is not None:
                kwargs["subject"] = subject
            if description is not None:
                kwargs["description"] = description
            if status_id is not None:
                kwargs["status_id"] = status_id
            if priority_id is not None:
                kwargs["priority_id"] = priority_id
            if assigned_to_id is not None:
                kwargs["assigned_to_id"] = assigned_to_id
            if notes is not None:
                kwargs["notes"] = notes
            if fields is not None:
                kwargs.update(fields.api_fields())
            if project_id is not None:
                kwargs["project_id"] = project_id
            if tracker_id is not None:
                kwargs["tracker_id"] = tracker_id
            if private_notes is not None:
                kwargs["private_notes"] = private_notes
            private_issue = fields is not None and fields.is_private is True
            if private_issue or private_notes is True:
                actor = self._current_user()
                if not actor["admin"]:
                    existing = self.api("GET", f"/issues/{issue_id}.json")["issue"]
                    source = existing["project"]["id"]
                    own_issue = actor["id"] == existing["author"]["id"]
                    for target in {source, project_id or source}:
                        if private_issue:
                            self._require_privacy(actor, target, "set_issues_private", own_issue=own_issue)
                        if private_notes is True:
                            self._require_privacy(actor, target, "set_notes_private")
            for field in dict.fromkeys(clear_fields or []):
                if field in kwargs:
                    raise RedmineError(f"Cannot both set and clear {field}.")
                # Redmine ignores a null assignee during safe-attribute processing.
                kwargs[field] = ""
            if uploads:
                kwargs["uploads"] = uploads
            self._redmine.issue.update(issue_id, **kwargs)
            if expected_ids:
                return self._verify_attachments({"id": issue_id}, expected_ids)
            return self.get_issue(issue_id)
        except RedmineError:
            raise
        except ResourceNotFoundError:
            raise RedmineError(f"Issue not found: #{issue_id}")
        except (AuthError, ForbiddenError) as e:
            raise RedmineError(f"Authentication failed: {e}") from e
        except Exception as e:
            raise RedmineError(f"update_issue failed: {e}") from e

    def update_journal(
        self, journal_id: int, notes: str | None, private_notes: bool | None = None, issue_id: int | None = None,
    ) -> Dict[str, Any]:
        """Edit a journal (comment). Requires Redmine 5.0+."""
        attributes = {key: value for key, value in {"notes": notes, "private_notes": private_notes}.items() if value is not None}
        if not attributes:
            raise ValueError("Provide notes or private_notes.")
        if private_notes is True:
            if issue_id is None:
                raise ValueError("Provide the journal's issue_id when setting a comment to private.")
            issue = self.api("GET", f"/issues/{issue_id}.json", params={"include": "journals"})["issue"]
            if not any(journal["id"] == journal_id for journal in issue["journals"]):
                raise ValueError("The journal was not found on the specified issue.")
            self._require_privacy(self._current_user(), issue["project"]["id"], "set_notes_private")
        saved = self.api("PUT", f"/journals/{journal_id}.json", payload={"journal": attributes})
        return saved.get("journal", {"id": journal_id, **attributes})

    def list_statuses(self) -> List[Dict[str, Any]]:
        try:
            return [
                {"id": s.id, "name": s.name}
                for s in self._redmine.issue_status.all()
            ]
        except Exception as e:
            raise RedmineError(f"list_statuses failed: {e}") from e

    def list_trackers(self) -> List[Dict[str, Any]]:
        try:
            return [
                {"id": t.id, "name": t.name}
                for t in self._redmine.tracker.all()
            ]
        except Exception as e:
            raise RedmineError(f"list_trackers failed: {e}") from e

    def list_priorities(self) -> List[Dict[str, Any]]:
        try:
            return [
                {"id": p.id, "name": p.name, "is_default": _safe(p, "is_default", False)}
                for p in self._redmine.enumeration.filter(resource="issue_priorities")
            ]
        except Exception as e:
            raise RedmineError(f"list_priorities failed: {e}") from e

    def list_issues_with_journals(
        self,
        assigned_to_id: Optional[int] = None,
        project_id: Optional[str] = None,
        status_id: Optional[str] = None,
        limit: int = 25,
        offset: int = 0,
    ) -> List[Dict[str, Any]]:
        try:
            kwargs: Dict[str, Any] = {"limit": limit, "offset": offset}
            if assigned_to_id is not None:
                kwargs["assigned_to_id"] = assigned_to_id
            if project_id is not None:
                kwargs["project_id"] = project_id
            if status_id is not None:
                kwargs["status_id"] = status_id
            issues = self._redmine.issue.filter(**kwargs)
            result = []
            for issue in issues:
                full = self._redmine.issue.get(issue.id, include=["journals"])
                journals = _safe(full, "journals", [])
                result.append({
                    "id": full.id,
                    "subject": full.subject,
                    "status": _safe(_safe(full, "status"), "name", ""),
                    "tracker": _safe(_safe(full, "tracker"), "name", ""),
                    "priority": _safe(_safe(full, "priority"), "name", ""),
                    "assigned_to": _safe(_safe(full, "assigned_to"), "name", ""),
                    "updated_on": str(_safe(full, "updated_on", "")),
                    "journals": [
                        {
                            "notes": _safe(j, "notes", ""),
                            "created_on": str(_safe(j, "created_on", "")),
                            "user": _safe(_safe(j, "user"), "name", ""),
                        }
                        for j in journals
                        if _safe(j, "notes")
                    ],
                })
            return result
        except (AuthError, ForbiddenError) as e:
            raise RedmineError(f"Authentication failed: {e}") from e
        except Exception as e:
            raise RedmineError(f"list_issues_with_journals failed: {e}") from e

    def search_issues_full(
        self,
        query: str,
        project_id: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        try:
            params: Dict[str, Any] = {
                "q": query,
                "issues": 1,
                "titles_only": 0,
            }
            if project_id is not None:
                params["scope"] = "projects"
                params["project_id"] = project_id
            else:
                params["scope"] = "all"

            issue_ids: List[int] = []
            offset = 0
            page_size = 25
            while True:
                params["offset"] = offset
                params["limit"] = page_size
                resp = requests.get(
                    f"{self._url}/search.json",
                    params=params,
                    headers={"X-Redmine-API-Key": self._api_key},
                    timeout=30,
                )
                if resp.status_code != 200:
                    raise RedmineError(
                        f"search_issues_full failed: HTTP {resp.status_code} {resp.text}"
                    )
                data = resp.json()
                results = data.get("results", [])
                for r in results:
                    if r.get("type") == "issue":
                        issue_ids.append(r["id"])
                if limit is not None and len(issue_ids) >= limit:
                    issue_ids = issue_ids[:limit]
                    break
                total = data.get("total_count", 0)
                offset += page_size
                if offset >= total or not results:
                    break

            output = []
            for issue_id in issue_ids:
                full = self._redmine.issue.get(
                    issue_id, include=["journals"]
                )
                journals = _safe(full, "journals", [])
                output.append({
                    "id": full.id,
                    "subject": full.subject,
                    "description": _safe(full, "description", ""),
                    "status": _safe(_safe(full, "status"), "name", ""),
                    "tracker": _safe(_safe(full, "tracker"), "name", ""),
                    "priority": _safe(_safe(full, "priority"), "name", ""),
                    "assigned_to": _safe(_safe(full, "assigned_to"), "name", ""),
                    "updated_on": str(_safe(full, "updated_on", "")),
                    "journals": [
                        {
                            "notes": _safe(j, "notes", ""),
                            "created_on": str(_safe(j, "created_on", "")),
                            "user": _safe(_safe(j, "user"), "name", ""),
                        }
                        for j in journals
                        if _safe(j, "notes")
                    ],
                })
            return output
        except (AuthError, ForbiddenError) as e:
            raise RedmineError(f"Authentication failed: {e}") from e
        except Exception as e:
            raise RedmineError(f"search_issues_full failed: {e}") from e

    def list_users(self) -> List[Dict[str, Any]]:
        try:
            return [
                {
                    "id": u.id,
                    "login": _safe(u, "login", ""),
                    "firstname": _safe(u, "firstname", ""),
                    "lastname": _safe(u, "lastname", ""),
                    "name": f"{_safe(u, 'lastname', '')} {_safe(u, 'firstname', '')}".strip(),
                }
                for u in self._redmine.user.all()
            ]
        except (AuthError, ForbiddenError) as e:
            raise RedmineError(f"Authentication failed (administrator privileges may be required): {e}") from e
        except Exception as e:
            raise RedmineError(f"list_users failed: {e}") from e


def _safe(obj, attr, default=None):
    try:
        return getattr(obj, attr)
    except Exception:
        return default


def _ref(obj) -> Optional[Dict[str, Any]]:
    if obj is None:
        return None
    try:
        return {"id": obj.id, "name": obj.name}
    except Exception:
        return None


def _project_dict(p) -> Dict[str, Any]:
    return {
        "id": p.id,
        "identifier": _safe(p, "identifier"),
        "name": p.name,
        "description": _safe(p, "description", ""),
        "status": _safe(p, "status"),
    }


def _legacy_timestamp(value: str) -> str:
    try:
        return str(datetime.fromisoformat(value.replace("Z", "+00:00")))
    except (AttributeError, ValueError):
        return str(value or "")


def _issue_dict(issue, details: dict[str, Any] | None = None) -> Dict[str, Any]:
    d: Dict[str, Any] = {
        "id": issue.id,
        "subject": issue.subject,
        "description": _safe(issue, "description", ""),
        "status": _ref(_safe(issue, "status")),
        "project": _ref(_safe(issue, "project")),
        "tracker": _ref(_safe(issue, "tracker")),
        "priority": _ref(_safe(issue, "priority")),
        "assigned_to": _ref(_safe(issue, "assigned_to")),
        "created_on": str(_safe(issue, "created_on", "")),
        "updated_on": str(_safe(issue, "updated_on", "")),
    }
    if details is not None:
        for field in (
            "author", "category", "fixed_version", "parent", "start_date", "due_date",
            "done_ratio", "is_private", "estimated_hours", "total_estimated_hours",
            "spent_hours", "total_spent_hours", "custom_fields", "closed_on",
            "watchers", "allowed_statuses",
        ):
            if field in details and details[field] is not None:
                d[field] = details[field]
        for field in ("relations", "children", "changesets"):
            d[field] = details.get(field) or []
        for field in ("journals", "attachments"):
            d[field] = [
                {**item, "created_on": _legacy_timestamp(item.get("created_on"))}
                for item in details.get(field, [])
            ]
    return d
