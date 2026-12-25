"""Alias entrypoint for Zero's built-in stdio MCP server.

Run with:  python -m zero_app.zero_mcp
"""

from .igris_mcp import main

if __name__ == "__main__":
    raise SystemExit(main())
