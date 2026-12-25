"""Backward-compatible alias for zero_app.zero_mcp.

Prefer:  python -m zero_app.zero_mcp
"""

from .zero_mcp import PROTOCOL_VERSION, TOOLS, _handle_tool, handle_rpc, main

__all__ = ["PROTOCOL_VERSION", "TOOLS", "_handle_tool", "handle_rpc", "main"]

if __name__ == "__main__":
    raise SystemExit(main())
