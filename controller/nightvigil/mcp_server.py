"""A real Model Context Protocol server (official SDK, stdio) for asking an assistant about incidents.

It can read and it can pause. It deliberately cannot approve, resume or act: a model must not be able
to sign off its own changes.
"""
from __future__ import annotations

from mcp.server.mcpserver import MCPServer

from .cli import call

mcp = MCPServer("nightvigil")


@mcp.tool()
def list_incidents(limit: int = 20, status: str | None = None) -> list[dict]:
    """Recent incidents, newest first. Optional status filter, e.g. awaiting_approval or rolled_back."""
    q = f"/v1/incidents?limit={int(limit)}" + (f"&status={status}" if status and status.isidentifier() else "")
    keep = ("id", "ns", "dep", "kind", "status", "created", "alerts", "action", "detail")
    return [{k: r[k] for k in keep} for r in call("GET", q)]


@mcp.tool()
def get_incident(incident_id: str) -> dict:
    """Everything recorded about one incident, including its audit trail."""
    if not incident_id.isalnum():
        raise ValueError("invalid id")
    return call("GET", f"/v1/incidents/{incident_id}")


@mcp.tool()
def pause(why: str) -> dict:
    """Stop all automatic changes. Only a person can resume."""
    return call("POST", "/v1/pause", {"actor": "mcp", "why": why})


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
