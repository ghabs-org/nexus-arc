"""Opt-in stdio MCP server. Not exposed on Studio's shared HTTP gateway."""

from nexus.connectors.gcp import ObservabilityConnector


def create_server(connector: ObservabilityConnector):
    from mcp.server.fastmcp import FastMCP
    from mcp.types import ToolAnnotations

    server = FastMCP("Nexus ARC GCP Observability")
    read_only = ToolAnnotations(
        readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True
    )

    @server.tool(annotations=read_only)
    def gcp_check_workload(target: str, minutes: int = 60) -> dict:
        """Check a configured GKE workload or Cloud Run service. Metrics only; no GCP changes."""
        return connector.check_workload(target, minutes)

    @server.tool(annotations=read_only)
    def gcp_compare_windows(target: str, minutes: int = 60) -> dict:
        """Compare two adjacent equal windows for one configured GCP workload."""
        return connector.compare_windows(target, minutes)

    return server


def main():
    create_server(ObservabilityConnector.from_env()).run(transport="stdio")


if __name__ == "__main__":
    main()
