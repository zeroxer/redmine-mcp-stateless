"""Serve the Redmine MCP endpoint at /mcp over Streamable HTTP."""

import os

import uvicorn

from redmine_mcp_interface import _CredentialsMiddleware, mcp


app = _CredentialsMiddleware(mcp.streamable_http_app())


if __name__ == "__main__":
    port = int(os.environ.get("REDMINE_MCP_PORT", "8000"))
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="info")
