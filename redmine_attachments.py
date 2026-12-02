"""Bounded, per-credential staging for attachments sent over MCP."""

import base64
import binascii
import os
import secrets
import tempfile
import threading
import time
from dataclasses import dataclass, field
from typing import Any, BinaryIO, Callable


CHUNK_SIZE = 512 * 1024
MAX_ATTACHMENT_BYTES = int(os.getenv("REDMINE_MCP_MAX_ATTACHMENT_BYTES", str(100 * 1024**2)))
MAX_RESERVED_BYTES = max(MAX_ATTACHMENT_BYTES, 256 * 1024**2)
MAX_UPLOADS = 16
MAX_UPLOADS_PER_OWNER = 4
UPLOAD_TTL_SECONDS = 1800


def validate_filename(filename: str) -> str:
    if (
        not filename.strip()
        or filename in {".", ".."}
        or len(filename) > 255
        or any(c in '/\\' or ord(c) < 32 or ord(c) == 127 for c in filename)
    ):
        raise ValueError("Use a filename without directory components or control characters.")
    return filename


@dataclass
class _Upload:
    owner: bytes
    filename: str
    size: int
    file: BinaryIO
    expires: float
    received: int = 0
    lock: Any = field(default_factory=threading.Lock)
    timer: threading.Timer | None = None
    result: dict[str, Any] | None = None


class AttachmentStaging:
    def __init__(self) -> None:
        self._uploads: dict[str, _Upload] = {}
        self._completed: dict[str, _Upload] = {}
        self._lock = threading.Lock()

    def begin(self, owner: bytes, filename: str, size: int) -> dict[str, Any]:
        validate_filename(filename)
        if not 0 < size <= MAX_ATTACHMENT_BYTES:
            raise ValueError(f"Attachment size must be between 1 and {MAX_ATTACHMENT_BYTES} bytes.")
        with self._lock:
            if (
                len(self._uploads) >= MAX_UPLOADS
                or sum(upload.owner == owner for upload in self._uploads.values()) >= MAX_UPLOADS_PER_OWNER
                or sum(upload.size for upload in self._uploads.values()) + size > MAX_RESERVED_BYTES
            ):
                raise ValueError("Too many attachments are being staged. Finish earlier uploads first.")
            upload_id = secrets.token_urlsafe(24)
            upload = _Upload(owner, filename, size, tempfile.TemporaryFile(), time.monotonic() + UPLOAD_TTL_SECONDS)
            timer = threading.Timer(UPLOAD_TTL_SECONDS, self._expire, args=(upload_id,))
            timer.daemon = True
            upload.timer = timer
            self._uploads[upload_id] = upload
            timer.start()
        return {"upload_id": upload_id, "chunk_size": CHUNK_SIZE}

    def _get(self, owner: bytes, upload_id: str) -> _Upload:
        with self._lock:
            upload = self._uploads.get(upload_id) or self._completed.get(upload_id)
        if upload is None or time.monotonic() >= upload.expires or not secrets.compare_digest(upload.owner, owner):
            raise ValueError("Attachment upload is unknown or expired.")
        return upload

    def _expire(self, upload_id: str) -> None:
        with self._lock:
            active = self._uploads.get(upload_id)
        if active is not None:
            with active.lock, self._lock:
                if self._uploads.pop(upload_id, None) is not None:
                    active.file.close()

    def resolve_token(self, owner: bytes, token: str, filename: str) -> str:
        upload = self._get(owner, token)
        with upload.lock:
            if upload.result is None or upload.filename != filename:
                raise ValueError("Attachment is unfinished or the filename does not match the upload.")
            return upload.result["token"]

    def append(self, owner: bytes, upload_id: str, offset: int, data_base64: str) -> dict[str, int]:
        upload = self._get(owner, upload_id)
        if not 0 < len(data_base64) <= 4 * ((CHUNK_SIZE + 2) // 3):
            raise ValueError(f"Attachment chunk must contain at most {CHUNK_SIZE} bytes.")
        try:
            data = base64.b64decode(data_base64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("Attachment chunk is not valid base64.") from exc
        if not 0 < len(data) <= CHUNK_SIZE or not 0 <= offset <= upload.size - len(data):
            raise ValueError("Attachment chunk exceeds the chunk size or declared file size.")
        with upload.lock:
            if upload.file.closed:
                raise ValueError("Attachment upload is already finished or expired.")
            end = offset + len(data)
            if end <= upload.received:
                upload.file.seek(offset)
                if upload.file.read(len(data)) == data:
                    return {"next_offset": upload.received}
            if offset != upload.received:
                raise ValueError(f"Expected attachment chunk at offset {upload.received}.")
            upload.file.seek(offset)
            upload.file.write(data)
            upload.received = end
            return {"next_offset": end}

    def finish(
        self,
        owner: bytes,
        upload_id: str,
        send: Callable[[BinaryIO, str], dict[str, Any]],
    ) -> dict[str, Any]:
        upload = self._get(owner, upload_id)
        with upload.lock:
            if upload.result is None:
                if upload.file.closed:
                    raise ValueError("Attachment upload has expired.")
                if upload.received != upload.size:
                    raise ValueError(f"Attachment is incomplete: received {upload.received} of {upload.size} bytes.")
                upload.file.seek(0)
                upload.result = send(upload.file, upload.filename)
                upload.file.close()
                if upload.timer is not None:
                    upload.timer.cancel()
                with self._lock:
                    self._uploads.pop(upload_id)
                    if len(self._completed) >= 128:
                        self._completed.pop(next(iter(self._completed)))
                    self._completed[upload_id] = upload
            return {"token": upload_id, "filename": upload.filename, "id": upload.result["id"]}
