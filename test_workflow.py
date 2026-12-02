import asyncio
import unittest
from unittest.mock import Mock, patch

from mcp.server.fastmcp import FastMCP

import redmine_attachment_tools
import redmine_relation_tools
from redmine_mcp_server import IssueFields, IssueFilters, RedmineClient, RedmineError


class IssueFieldsTests(unittest.TestCase):
    def test_advanced_filters_use_native_parameter_shapes(self):
        filters = IssueFilters(
            issue_ids=[8, 9], tracker_id=2, created_from="2026-01-01", created_to="2026-02-01",
            updated_from="2026-01-15", custom_fields={"4": "~test"}, sort="updated_on:desc",
        )
        self.assertEqual(filters.query_params(), {
            "issue_id": "8,9", "tracker_id": 2, "created_on": "><2026-01-01|2026-02-01",
            "updated_on": ">=2026-01-15", "cf_4": "~test", "sort": "updated_on:desc",
        })
        with self.assertRaises(ValueError):
            IssueFilters(custom_fields={"sort": "id"}).query_params()

    def test_issue_update_sends_clear_fields_and_preserves_false_zero_and_lists(self):
        current = RedmineClient("https://redmine.example", "test-key")
        current._redmine = Mock()
        current.get_issue = Mock(return_value={"id": 42})
        fields = IssueFields(done_ratio=0, is_private=False, custom_fields=[{"id": 3, "value": ["one", "two"]}])
        current.update_issue(42, fields=fields, clear_fields=["assigned_to_id", "parent_issue_id"])
        current._redmine.issue.update.assert_called_once_with(
            42, done_ratio=0, is_private=False, custom_fields=[{"id": 3, "value": ["one", "two"]}],
            assigned_to_id="", parent_issue_id="",
        )

    def test_private_comment_is_rejected_before_any_write_without_permission(self):
        current = RedmineClient("https://redmine.example", "test-key")
        current._redmine = Mock()
        current.api = Mock(side_effect=[
            {"user": {"id": 1, "admin": False, "memberships": [{"project": {"id": 2}, "roles": [{"id": 5}]}]}},
            {"issue": {"project": {"id": 2}, "author": {"id": 1}}},
            {"role": {"permissions": ["add_issue_notes"]}},
        ])
        with self.assertRaisesRegex(RedmineError, "Cannot confirm permission"):
            current.update_issue(42, notes="confidential", private_notes=True)
        current._redmine.issue.update.assert_not_called()

    def test_issue_result_carries_full_history_and_relations(self):
        current = RedmineClient("https://redmine.example", "test-key")
        current.api = Mock(return_value={"issue": {
            "id": 42, "subject": "Simple", "parent": {"id": 30},
            "journals": [{"id": 5, "notes": "", "details": [{"name": "status_id"}]}],
            "attachments": [{"id": 7, "content_url": "https://redmine.example/attachments/download/7"}],
            "relations": [{"id": 9, "issue_id": 42, "issue_to_id": 43, "relation_type": "blocks"}],
            "allowed_statuses": [{"id": 3}],
        }})
        issue = current.get_issue(42)
        self.assertEqual(issue["parent"], {"id": 30})
        self.assertEqual(issue["journals"][0]["details"], [{"name": "status_id"}])
        self.assertEqual(issue["attachments"][0]["id"], 7)
        self.assertEqual(issue["relations"][0]["id"], 9)
        self.assertEqual(issue["allowed_statuses"][0]["id"], 3)


class RelationAndDownloadTests(unittest.TestCase):
    def call(self, module, client, tool, **arguments):
        server = FastMCP("test-workflow")
        module.register(server, lambda: client)
        _, structured = asyncio.run(server.call_tool(tool, arguments))
        return structured.get("result", structured)

    def test_inverse_relation_verifies_existing_without_posting_duplicate(self):
        client = Mock()
        client.api.return_value = {"relations": [{"id": 5, "issue_id": 1, "issue_to_id": 2, "relation_type": "blocks"}]}
        result = self.call(redmine_relation_tools, client, "create_issue_relation",
                           issue_id=2, issue_to_id=1, relation_type="blocked")
        self.assertTrue(result["verified"])
        self.assertFalse(result["created"])
        client.api.assert_called_once_with("GET", "/issues/2/relations.json")

    def test_download_uses_fixed_origin_and_bounds_final_chunk(self):
        client = Mock()
        client.api.return_value = {"attachment": {
            "id": 7, "filename": "capture #.png", "content_url": "https://somewhere.example/file", "filesize": 43,
        }}
        client.download.return_value = b"end"
        result = self.call(redmine_attachment_tools, client, "read_attachment_chunk", attachment_id=7, offset=40)
        client.download.assert_called_once_with("/attachments/download/7/capture%20%23.png", 40, 3, 43)
        self.assertTrue(result["eof"])
        self.assertEqual(result["next_offset"], 43)

    def test_range_ignored_by_backend_still_reads_correct_bytes(self):
        current = RedmineClient("https://redmine.example", "test-key")
        with patch("redmine_mcp_server.requests.get") as get:
            response = get.return_value.__enter__.return_value
            response.headers = {"Content-Length": "8"}
            response.status_code = 200
            response.iter_content.return_value = iter([b"abcd", b"efgh"])
            self.assertEqual(current.download("/attachments/download/7/a.bin", 3, 3, 8), b"def")
            self.assertFalse(get.call_args.kwargs["allow_redirects"])


if __name__ == "__main__":
    unittest.main()
