"""Send local attachment files through a Redmine MCP connection."""

import argparse
import asyncio
import base64
import json
import os
import stat
import sys
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from mcp import ClientSession
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamable_http_client


class CommandError(Exception):
    pass


def parse_object(value, label):
    try:
        data = json.loads(value)
    except (TypeError, ValueError):
        raise CommandError(f"{label} must be a JSON object.") from None
    if not isinstance(data, dict):
        raise CommandError(f"{label} must be a JSON object.")
    return data


def connection_options(args):
    headers = {}
    if args.mcp_config:
        try:
            config = parse_object(args.mcp_config.read_text(encoding="utf-8-sig"), "MCP config")
        except OSError:
            raise CommandError("Could not read the MCP config.") from None
        entries = config.get("mcpServers", config)
        if not isinstance(entries, dict):
            raise CommandError("MCP config must contain a server mapping.")
        matching = [entry for entry in entries.values() if isinstance(entry, dict) and entry.get("url") == args.url]
        if len(matching) != 1:
            raise CommandError("Expected exactly one MCP config server matching --url.")
        headers = matching[0].get("headers", {})
    if not isinstance(headers, dict):
        raise CommandError("MCP headers must be a JSON object.")
    overrides = os.environ.get("REDMINE_MCP_HEADERS")
    if overrides:
        headers = {**headers, **parse_object(overrides, "REDMINE_MCP_HEADERS")}
    if not all(isinstance(key, str) and isinstance(value, str) for key, value in headers.items()):
        raise CommandError("MCP header names and values must be strings.")
    return headers


@asynccontextmanager
async def connect(url, transport, headers):
    if transport == "sse":
        async with sse_client(url, headers=headers, timeout=90, httpx_client_factory=httpx.AsyncClient) as streams:
            yield streams
    else:
        async with httpx.AsyncClient(headers=headers, timeout=httpx.Timeout(90, connect=10)) as http:
            async with streamable_http_client(url, http_client=http) as (read, write, _):
                yield read, write


def tool_name(names, name):
    if name in names:
        return name
    matches = [candidate for candidate in names if candidate.endswith(("-" + name, "_" + name))]
    if len(matches) != 1:
        raise CommandError(f"Expected a single {name} tool. Use the Redmine MCP endpoint or refresh its tool catalog.")
    return matches[0]


async def call_tool(session, name, arguments):
    try:
        response = await session.call_tool(name, arguments)
    except Exception:
        raise CommandError(f"No response from {name}. If this was an issue write, check Redmine before retrying.") from None
    if response.isError:
        raise CommandError(f"{name} returned an error. Check the server response in Redmine or the MCP server logs.")
    data = response.structuredContent
    if data is None:
        text = next((item.text for item in response.content if item.type == "text"), "")
        data = parse_object(text, f"{name} response")
    data = data.get("result", data)
    if not isinstance(data, dict):
        raise CommandError(f"Unexpected response from {name}.")
    return data


async def upload_file(session, tools, path):
    with path.open("rb") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
            raise CommandError(f"Expected a nonempty regular file: {path.name}")
        start = await call_tool(session, tools["begin_attachment_upload"], {"filename": path.name, "size": info.st_size})
        upload_id, chunk_size = start["upload_id"], start["chunk_size"]
        if not isinstance(chunk_size, int) or not 0 < chunk_size <= 1024**2:
            raise CommandError("MCP returned an invalid upload chunk size.")
        offset = 0
        while offset < info.st_size:
            data = file.read(min(chunk_size, info.st_size - offset))
            if not data:
                raise CommandError(f"File changed during upload: {path.name}")
            result = await call_tool(session, tools["append_attachment_upload"], {
                "upload_id": upload_id, "offset": offset, "data_base64": base64.b64encode(data).decode("ascii"),
            })
            offset += len(data)
            if result.get("next_offset") != offset:
                raise CommandError(f"MCP confirmed an unexpected upload offset for {path.name}.")
        if file.read(1) or os.fstat(file.fileno()).st_mtime_ns != info.st_mtime_ns:
            raise CommandError(f"File changed during upload: {path.name}")
        completed = await call_tool(session, tools["finish_attachment_upload"], {"upload_id": upload_id})
        return {"token": completed["token"], "filename": completed["filename"]}


async def download_file(session, tools, attachment_id, output):
    metadata = await call_tool(session, tools["get_attachment"], {"attachment_id": attachment_id})
    size = metadata["filesize"]
    offset = 0
    try:
        file = output.open("xb")
    except FileExistsError:
        raise CommandError("Output file already exists.") from None
    try:
        with file:
            while offset < size:
                chunk = await call_tool(session, tools["read_attachment_chunk"], {
                    "attachment_id": attachment_id, "offset": offset,
                })
                data = base64.b64decode(chunk["data_base64"], validate=True)
                next_offset = offset + len(data)
                if (
                    not data or next_offset > size or chunk.get("offset") != offset
                    or chunk.get("next_offset") != next_offset or chunk.get("filesize") != size
                    or chunk.get("eof") != (next_offset == size)
                ):
                    raise CommandError("Redmine returned an unexpected attachment chunk.")
                file.write(data)
                offset = next_offset
    except BaseException:
        output.unlink(missing_ok=True)
        raise
    return {"id": attachment_id, "filesize": offset, "output": str(output)}


async def run(args):
    issue_write = args.command in ("create", "update")
    fields = parse_object(args.fields_json, "--fields-json") if issue_write else {}
    if "attachments" in fields:
        raise CommandError("Pass local attachment filenames as positional arguments.")
    needed = ["begin_attachment_upload", "append_attachment_upload", "finish_attachment_upload"]
    if issue_write:
        needed.append(args.command + "_issue")
    elif args.command == "download":
        needed = ["get_attachment", "read_attachment_chunk"]
    transport = args.transport or ("sse" if urlsplit(args.url).path.rstrip("/").endswith("/sse") else "http")
    async with connect(args.url, transport, connection_options(args)) as (read, write):
        async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=90)) as session:
            await session.initialize()
            listed = await session.list_tools()
            names = {tool.name for tool in listed.tools}
            while listed.nextCursor:
                listed = await session.list_tools(cursor=listed.nextCursor)
                names.update(tool.name for tool in listed.tools)
            tools = {name: tool_name(names, name) for name in needed}
            if args.command == "download":
                return await download_file(session, tools, args.attachment_id, args.output), 0
            attachments = [await upload_file(session, tools, path) for path in args.files]
            if args.command == "upload":
                return attachments, 0
            result = await call_tool(session, tools[args.command + "_issue"], {**fields, "attachments": attachments})
            return result, 0 if result.get("attachment_verification", {}).get("verified") is True else 1


def error_message(error):
    if isinstance(error, CommandError):
        return str(error)
    for nested in getattr(error, "exceptions", ()):
        message = error_message(nested)
        if message:
            return message
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=os.environ.get("REDMINE_MCP_URL"), help="Redmine MCP endpoint")
    parser.add_argument("--transport", choices=("sse", "http"), help="Auto-detected from the URL by default")
    parser.add_argument("--mcp-config", type=Path, help="Read headers from a matching server in a local MCP JSON config")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("upload", "create", "update"):
        command = commands.add_parser(name)
        if name != "upload":
            command.add_argument("--fields-json", required=True, help="JSON object of ordinary issue tool arguments")
        command.add_argument("files", type=Path, nargs="+")
    download = commands.add_parser("download")
    download.add_argument("--attachment-id", required=True, type=int)
    download.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    if not args.url:
        parser.error("--url or REDMINE_MCP_URL is required")
    try:
        result, exit_code = asyncio.run(run(args))
    except Exception as error:
        message = error_message(error)
        print(message or "MCP connection or file operation failed. Check the endpoint, credentials and local files.", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
