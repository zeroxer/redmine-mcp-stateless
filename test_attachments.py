import base64
import io
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from redmine_attachments import AttachmentStaging, CHUNK_SIZE
from redmine_mcp_server import IssueAttachment, RedmineClient, RedmineError


class AttachmentStagingTests(unittest.TestCase):
    def setUp(self):
        self.staging = AttachmentStaging()
        self.owner = b"owner"

    def append(self, upload_id, offset, data):
        return self.staging.append(self.owner, upload_id, offset, base64.b64encode(data).decode())

    def test_multichunk_upload_and_repeated_finish(self):
        first, second = b"a" * CHUNK_SIZE, b"last chunk"
        start = self.staging.begin(self.owner, "capture.mp4", len(first) + len(second))
        upload_id = start["upload_id"]
        self.addCleanup(self.staging._expire, upload_id)
        self.assertEqual(self.append(upload_id, 0, first), {"next_offset": len(first)})
        self.assertEqual(self.append(upload_id, 0, first), {"next_offset": len(first)})
        self.append(upload_id, len(first), second)

        def upload_file(file, filename):
            self.assertEqual(filename, "capture.mp4")
            self.assertEqual(file.read(), first + second)
            return {"id": 12, "token": "12.abcd", "filename": filename}

        upload = Mock(side_effect=upload_file)
        expected = {"id": 12, "token": upload_id, "filename": "capture.mp4"}
        self.assertEqual(self.staging.finish(self.owner, upload_id, upload), expected)
        self.assertEqual(self.staging.finish(self.owner, upload_id, upload), expected)
        upload.assert_called_once()
        self.assertEqual(self.staging.resolve_token(self.owner, upload_id, "capture.mp4"), "12.abcd")
        with self.assertRaisesRegex(ValueError, "unknown or expired"):
            self.staging.resolve_token(b"other", upload_id, "capture.mp4")

    def test_rejects_invalid_input_without_sending_file(self):
        for filename in ("../capture.png", r"C:\capture.png"):
            with self.assertRaises(ValueError):
                self.staging.begin(self.owner, filename, 5)
        upload_id = self.staging.begin(self.owner, "capture.png", 5)["upload_id"]
        self.addCleanup(self.staging._expire, upload_id)
        with self.assertRaisesRegex(ValueError, "base64"):
            self.staging.append(self.owner, upload_id, 0, "@")
        with self.assertRaisesRegex(ValueError, "declared"):
            self.append(upload_id, 0, b"123456")
        with self.assertRaisesRegex(ValueError, "offset 0"):
            self.append(upload_id, 1, b"1234")
        with self.assertRaisesRegex(ValueError, "unknown or expired"):
            self.staging.append(b"other", upload_id, 0, "YQ==")
        send = Mock()
        with self.assertRaisesRegex(ValueError, "incomplete"):
            self.staging.finish(self.owner, upload_id, send)
        send.assert_not_called()


class AttachmentIssueTests(unittest.TestCase):
    def setUp(self):
        self.client = RedmineClient("https://redmine.example", "fake-key")
        self.client._redmine = Mock()
        self.client._redmine.issue.create.return_value = SimpleNamespace(id=42, subject="Example")
        self.attachment = IssueAttachment(token="12.abcd", filename="screenshot.png")

    def test_streams_file_and_checks_returned_id(self):
        response = Mock(status_code=201)
        response.json.return_value = {"upload": {"id": 12, "token": "12.abcd"}}
        stream = io.BytesIO(b"file data")
        with patch("redmine_mcp_server.requests.post", return_value=response) as send:
            result = self.client.upload_attachment(stream, "screenshot.png")
        self.assertEqual(result, {"id": 12, "token": "12.abcd", "filename": "screenshot.png"})
        self.assertIs(send.call_args.kwargs["data"], stream)
        self.assertEqual(send.call_args.kwargs["headers"]["Content-Type"], "application/octet-stream")

    def test_create_reads_back_exact_attachment_id(self):
        with patch.object(self.client, "get_issue", return_value={"id": 42, "attachments": [{"id": 12}]}) as read:
            result = self.client.create_issue("example", "Example", attachments=[self.attachment])
        read.assert_called_once_with(42)
        self.client._redmine.issue.create.assert_called_once_with(
            project_id="example", subject="Example", uploads=[{"token": "12.abcd", "filename": "screenshot.png"}],
        )
        self.assertEqual(result["attachment_verification"]["confirmed_ids"], [12])
        self.assertTrue(result["attachment_verification"]["verified"])

    def test_update_preserves_old_file_and_detects_missing_new_id(self):
        existing = {"id": 99, "filename": "screenshot.png"}
        with patch.object(self.client, "get_issue", return_value={"id": 42, "attachments": [existing]}) as read:
            result = self.client.update_issue(42, notes="Example", attachments=[self.attachment])
        read.assert_called_once_with(42)
        self.client._redmine.issue.update.assert_called_once_with(
            42, notes="Example", uploads=[{"token": "12.abcd", "filename": "screenshot.png"}],
        )
        self.assertEqual(result["attachments"], [existing])
        self.assertEqual(result["attachment_verification"]["unconfirmed_ids"], [12])
        self.assertFalse(result["attachment_verification"]["verified"])

    def test_readback_failure_reports_saved_issue_id_without_retrying_write(self):
        with patch.object(self.client, "get_issue", side_effect=RedmineError("unavailable")):
            result = self.client.create_issue("example", "Example", attachments=[self.attachment])
        self.assertEqual(result["id"], 42)
        self.assertIn("was saved", result["attachment_verification"]["error"])
        self.assertFalse(result["attachment_verification"]["verified"])
        self.client._redmine.issue.create.assert_called_once()

    def test_issue_calls_without_attachments_keep_their_original_arguments(self):
        self.client.create_issue("example", "Example")
        with patch.object(self.client, "get_issue", return_value={"id": 42}):
            self.client.update_issue(42, notes="Example")
        self.client._redmine.issue.create.assert_called_once_with(project_id="example", subject="Example")
        self.client._redmine.issue.update.assert_called_once_with(42, notes="Example")


if __name__ == "__main__":
    unittest.main()
