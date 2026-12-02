"""Attachment tools: metadata, rename/describe, delete and ranged content reads.

Registered through ``register(mcp, client)`` where ``client()`` returns the
per-request ``RedmineClient``. Uses only ``client().api(method, path, ...)`` and
``client().download(path, offset, size, total)``; nothing is imported from
``redmine_mcp_server`` to avoid a cyclic import.
"""
import base64
from typing import Any, Dict, Optional
from urllib.parse import quote

from redmine_attachments import validate_filename
from redmine_mcp_server import RedmineError

CHUNK_LIMIT = 512 * 1024


def _positive_id(attachment_id: int) -> int:
    if isinstance(attachment_id, bool) or not isinstance(attachment_id, int) or attachment_id <= 0:
        raise ValueError("attachment_id must be a positive integer.")
    return attachment_id


def _get_metadata(client, attachment_id: int) -> Dict[str, Any]:
    try:
        return client.api("GET", f"/attachments/{attachment_id}.json")["attachment"]
    except RedmineError as exc:
        if exc.status == 404:
            raise ValueError(f"Attachment not found: #{attachment_id}") from exc
        raise


def _download_path(attachment_id: int, filename: str) -> str:
    """Local path of the Redmine core download route; never taken from metadata URLs."""
    return f"/attachments/download/{attachment_id}/{quote(validate_filename(filename), safe='')}"


def register(mcp, client) -> None:
    @mcp.tool()
    def get_attachment(attachment_id: int) -> Dict[str, Any]:
        """Returns metadata of one attachment (id, name/filename, content_type,
        filesize, description, author, created_on, content_url) as returned by Redmine.

        ``content_url`` is informational only: nothing here follows it.

        Args:
            attachment_id: Numeric attachment ID (from an issue's ``attachments`` list)
        """
        attachment_id = _positive_id(attachment_id)
        return _get_metadata(client(), attachment_id)

    @mcp.tool()
    def update_attachment(
        attachment_id: int,
        name: Optional[str] = None,
        description: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Renames and/or re-describes an attachment (Redmine 4.1+ PATCH endpoint).

        Omitted arguments keep their current value; pass an empty string to clear
        the description. The attachment is read back after the update and the
        returned ``attachment`` is the state confirmed by Redmine. Requires edit
        permission on the container (issue, wiki page, ...).

        Args:
            attachment_id: Numeric attachment ID
            name: New filename (basename only, no path separators)
            description: New description (Redmine limits it to 255 characters)
        """
        attachment_id = _positive_id(attachment_id)
        changes: Dict[str, str] = {}
        if name is not None:
            changes["filename"] = validate_filename(name)
        if description is not None:
            if len(description) > 255:
                raise ValueError("description must be at most 255 characters.")
            changes["description"] = description
        if not changes:
            raise ValueError("Provide name and/or description to change.")
        current = client()
        current.api("PATCH", f"/attachments/{attachment_id}.json", payload={"attachment": changes})
        readback = _get_metadata(current, attachment_id)
        mismatches = [
            key for key, value in changes.items()
            if str(readback.get(key) or "") != value
        ]
        if mismatches:
            raise RuntimeError(
                f"Attachment #{attachment_id} was updated, but Redmine reports different "
                f"values for: {', '.join(mismatches)}. Check permissions and Redmine version."
            )
        return readback

    @mcp.tool()
    def delete_attachment(attachment_id: int) -> Dict[str, Any]:
        """Permanently deletes an attachment (Redmine 4.1+ DELETE endpoint). Cannot be undone.

        Requires edit permission on the container; the file is removed from disk.

        Args:
            attachment_id: Numeric attachment ID
        """
        attachment_id = _positive_id(attachment_id)
        client().api("DELETE", f"/attachments/{attachment_id}.json")
        return {"id": attachment_id, "deleted": True}

    @mcp.tool()
    def read_attachment_chunk(
        attachment_id: int, offset: int = 0, length: int = CHUNK_LIMIT
    ) -> Dict[str, Any]:
        """Reads one byte range of an attachment's content as base64 (max 512 KiB per call).

        Call repeatedly from ``next_offset`` until ``eof`` is true. ``offset`` at or
        past the end of the file is a normal EOF result (empty ``data_base64``),
        not an error. Text files need decoding on the caller side; the chunk
        boundaries are raw bytes, so decode only after concatenating.
        ``content_url`` is reported for reference; content is fetched from the
        Redmine instance itself.

        Args:
            attachment_id: Numeric attachment ID
            offset: Zero-based byte offset to start from
            length: Number of bytes to read, 1..524288 (default 524288)
        """
        attachment_id = _positive_id(attachment_id)
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ValueError("offset must be a non-negative integer.")
        if isinstance(length, bool) or not isinstance(length, int) or not 1 <= length <= CHUNK_LIMIT:
            raise ValueError(f"length must be an integer between 1 and {CHUNK_LIMIT}.")
        current = client()
        metadata = _get_metadata(current, attachment_id)
        try:
            total = int(metadata["filesize"])
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeError(f"Redmine returned no valid filesize for attachment #{attachment_id}.") from exc
        result: Dict[str, Any] = {
            "attachment_id": attachment_id,
            "filename": metadata.get("filename"),
            "content_type": metadata.get("content_type"),
            "filesize": total,
            "content_url": metadata.get("content_url"),
            "offset": offset,
            "next_offset": min(offset, total),
            "eof": offset >= total,
            "data_base64": "",
        }
        if total < 0:
            raise RedmineError(f"Redmine returned a negative filesize for attachment #{attachment_id}.")
        if result["eof"]:
            return result
        path = _download_path(attachment_id, result["filename"])
        size = min(length, total - offset)
        data = current.download(path, offset, size, total)
        next_offset = offset + size
        result.update(next_offset=next_offset, eof=next_offset >= total, data_base64=base64.b64encode(data).decode("ascii"))
        return result
