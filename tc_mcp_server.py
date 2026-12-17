#!/usr/bin/env python3
"""Standalone entrypoint script for TC Studio Cloud MCP Server."""

from __future__ import annotations

import sys

from core.mcp_server.__main__ import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
