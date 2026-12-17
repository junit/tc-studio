"""CLI entrypoint for running TC Studio Cloud MCP Server standalone."""

from __future__ import annotations

import argparse
import hmac
import json
import os
import sys
from typing import Any

from .policy import load_policy, summarize_policy_coverage
from .server import build_mcp_server


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m core.mcp_server",
        description="Run the standalone TC Studio Cloud MCP Server (no AI agent runtime required).",
    )
    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http"),
        default="stdio",
        help="MCP transport mode (default: stdio)",
    )
    parser.add_argument("--host", default="127.0.0.1", help="HTTP bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="HTTP bind port (default: 8765)")
    parser.add_argument("--config", default=None, help="Path to JSON MCP policy config file")
    parser.add_argument(
        "--mode",
        choices=("readonly", "standard", "full"),
        default=None,
        help="Access mode: readonly | standard | full",
    )
    parser.add_argument(
        "--services",
        default=None,
        help="Comma-separated allowed service IDs (e.g. live,im)",
    )
    parser.add_argument(
        "--allow-api",
        action="append",
        default=None,
        dest="allow_apis",
        help="Allowlist API pattern (repeatable, e.g. live/Describe*)",
    )
    parser.add_argument(
        "--deny-api",
        action="append",
        default=None,
        dest="deny_apis",
        help="Denylist API pattern (repeatable)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=None,
        help="Force dry-run preview mode for all invocations",
    )
    parser.add_argument(
        "--expose-direct-tools",
        action="store_true",
        default=None,
        help="Expose allowlisted APIs (<=20) as individual MCP tools",
    )
    parser.add_argument(
        "--no-high-risk-confirm",
        action="store_true",
        default=None,
        help="Disable explicit confirm_high_risk requirement in full mode",
    )
    parser.add_argument("--env-id", default=None, help="Bind a specific environment ID from environments.json")
    parser.add_argument(
        "--allowed-envs",
        default=None,
        help="Comma-separated environment IDs permitted for per-call switching",
    )
    parser.add_argument(
        "--no-store",
        action="store_true",
        help="Do not read base policy from SQLite store; rely strictly on config/env/CLI",
    )
    parser.add_argument(
        "--print-policy",
        action="store_true",
        help="Print effective policy & catalog coverage JSON and exit",
    )
    parser.add_argument(
        "--auth-token",
        default=None,
        help="Bearer token for streamable-http transport (or set TC_STUDIO_MCP_AUTH_TOKEN)",
    )
    return parser


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _wrap_bearer_auth(app: Any, expected_token: str) -> Any:
    """Wrap an ASGI app with constant-time Bearer token verification."""
    expected_bytes = expected_token.encode("utf-8")

    async def _asgi(scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await app(scope, receive, send)
            return

        auth_header = ""
        for raw_key, raw_val in scope.get("headers") or ():
            if raw_key.lower() == b"authorization":
                auth_header = raw_val.decode("latin-1").strip()
                break

        scheme, _, token = auth_header.partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(
            token.strip().encode("utf-8"), expected_bytes
        ):
            body = json.dumps({"detail": "Unauthorized"}).encode("utf-8")
            await send(
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"www-authenticate", b"Bearer"),
                        (b"content-length", str(len(body)).encode("ascii")),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return

        await app(scope, receive, send)

    return _asgi


def _cli_overrides(args: argparse.Namespace) -> dict[str, Any]:
    overrides: dict[str, Any] = {}
    if args.mode is not None:
        overrides["mode"] = args.mode
    if args.services is not None:
        overrides["allowed_services"] = [s.strip() for s in args.services.split(",") if s.strip()]
    if args.allow_apis is not None:
        overrides["allow_apis"] = args.allow_apis
    if args.deny_apis is not None:
        overrides["deny_apis"] = args.deny_apis
    if args.dry_run:
        overrides["dry_run_only"] = True
    if args.expose_direct_tools:
        overrides["expose_direct_tools"] = True
    if args.no_high_risk_confirm:
        overrides["require_high_risk_confirmation"] = False
    if args.env_id is not None:
        overrides["env_id"] = args.env_id
    if args.allowed_envs is not None:
        overrides["allowed_env_ids"] = [s.strip() for s in args.allowed_envs.split(",") if s.strip()]
    return overrides


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    overrides = _cli_overrides(args)

    def resolve_policy():
        return load_policy(
            config_path=args.config,
            cli_overrides=overrides,
            use_store=not args.no_store,
        )

    effective = resolve_policy()
    if args.print_policy:
        payload = {
            "policy": effective.model_dump(mode="json"),
            "coverage": summarize_policy_coverage(effective),
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    auth_token = (
        args.auth_token
        if args.auth_token is not None
        else os.getenv("TC_STUDIO_MCP_AUTH_TOKEN", "")
    ).strip()

    if args.transport == "streamable-http":
        normalized_host = str(args.host or "").strip().lower()
        if normalized_host not in _LOOPBACK_HOSTS and not auth_token:
            print(
                f"Refusing to bind standalone streamable-http MCP server on non-loopback host {args.host!r} without --auth-token or TC_STUDIO_MCP_AUTH_TOKEN.",
                file=sys.stderr,
            )
            return 2

    server, _sync, _gateway = build_mcp_server(
        resolve_policy,
        enforce_operator_role=False,
    )
    if args.transport == "stdio":
        server.run(transport="stdio")
        return 0

    import uvicorn

    http_app = server.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
        host=args.host,
    )
    if auth_token:
        http_app = _wrap_bearer_auth(http_app, auth_token)
    uvicorn.run(http_app, host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    sys.exit(main())
