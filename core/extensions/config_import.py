"""Convert documented client JSON to closed package builds or remote configs."""

import re

from .build_specs import BuildRequest, PackageBuild
from .builds import PackageBuilds
from .config import McpConfig
from .secrets import SecretConfigurationError, validate_credential_entry


def _values(raw, prefix):
    if not isinstance(raw, dict) or len(raw) > 16 or any(not isinstance(name, str) or not isinstance(value, str) for name, value in raw.items()):
        raise ValueError("环境变量或请求头必须是至多 16 项的字符串对象")
    values, unresolved = {}, []
    for name, value in raw.items():
        reference = re.fullmatch(r"\$\{[A-Za-z_][A-Za-z0-9_]*(?::-([^{}]*))?\}", value)
        if "${" in value:
            if reference and reference.group(1) is not None:
                value = reference.group(1)
            else:
                unresolved.append(prefix + name)
                continue
        field = prefix + name
        validate_credential_entry(field, value)
        values[field] = value
    return values, unresolved


def parse_entry(name, definition):
    if not isinstance(name, str) or not name.strip() or len(name) > 128 or any(ord(char) < 32 for char in name):
        raise ValueError("连接名称必须是 1–128 字符")
    if not isinstance(definition, dict):
        raise ValueError("服务配置必须是 JSON 对象")
    data = dict(definition)
    if "command" in data:
        unsupported = set(data) - {"command", "args", "env", "type"}
        if unsupported:
            raise ValueError("命令配置暂不支持字段：" + "、".join(sorted(unsupported)))
        command, args = data.get("command"), data.get("args", [])
        if command not in {"npx", "uvx"} or data.get("type", "stdio") != "stdio":
            raise ValueError("目前可转换 npx 和 uvx；其它命令请使用管理员运行环境模板")
        if not isinstance(args, list) or not args or any(not isinstance(value, str) for value in args):
            raise ValueError("args 必须是包含包名的字符串数组")
        args = list(args)
        entry = ""
        if command == "npx":
            while args and args[0] in {"-y", "--yes", "--"}:
                args.pop(0)
            if not args or args[0].startswith("-"):
                raise ValueError("npx 仅支持 -y / --yes 及包名；自定义索引、运行时选项和脚本不能转换")
            package = args.pop(0)
            split = package.rfind("@")
            identifier, version = (package[:split], package[split + 1:]) if split > 0 else (package, "latest")
            registry = "npm"
        else:
            registry = "pypi"
            if args[0] == "--from":
                if len(args) < 3:
                    raise ValueError("uvx --from 后需要包名和入口名称")
                _, package, entry, *args = args
            else:
                package = args.pop(0)
            if "==" in package:
                identifier, version = package.split("==", 1)
            elif "@" in package:
                identifier, version = package.rsplit("@", 1)
            else:
                identifier, version = package, "latest"
        env = data.get("env", {})
        values, unresolved = _values(env, "env.")
        try:
            spec = PackageBuild(registry_type=registry, identifier=identifier, version=version,
                                entrypoint=entry, arguments=args, secret_env_names=list(env))
            request = BuildRequest(name=name.strip(), package=spec)
        except ValueError:
            raise ValueError("包名、版本、入口、参数或变量名称不符合受控构建要求；不支持路径、私有索引和安装脚本") from None
        return {"name": request.name, "kind": "package", "package": spec.model_dump(), "values": values, "unresolved": unresolved}
    if any(key in data for key in ("args", "env", "cwd", "envFile")):
        raise ValueError("运行参数或环境字段需要受支持的 npx / uvx command")
    transport = data.pop("type", data.get("transport", "streamable-http"))
    headers = data.pop("headers", {})
    if transport == "http":
        transport = "streamable-http"
    values, unresolved = _values(headers, "header.")
    if headers:
        data.update(auth_type="headers", secret_header_names=list(headers))
    try:
        config = McpConfig.model_validate({**data, "transport": transport,
                                         "mode": "legacy" if transport == "sse" else data.get("mode", "auto")})
    except ValueError:
        raise ValueError("远程连接地址、认证或配置字段无效，请检查服务配置") from None
    return {"name": name.strip(), "kind": "remote", "config": config.model_dump(mode="json"), "values": values, "unresolved": unresolved}


def preview(document):
    if not isinstance(document, dict):
        raise ValueError("连接配置必须是 JSON 对象")
    entries = document.get("mcpServers", document.get("servers"))
    if entries is None:
        entries = {document.get("name", "导入的 MCP"): document.get("config", {key: value for key, value in document.items() if key != "name"})}
    if not isinstance(entries, dict) or not 1 <= len(entries) <= 32:
        raise ValueError("每次预览 1–32 个 MCP 服务条目")
    result = []
    for name, definition in entries.items():
        try:
            entry = parse_entry(name, definition)
            values = entry.pop("values")
            result.append({**entry, "credential_names": list(values) + entry["unresolved"], "supported": True})
        except ValueError as exc:
            result.append({"name": name, "supported": False, "reason": str(exc)})
    return result


def submit(service, scope, name, definition):
    entry = parse_entry(name, definition)
    values = entry.pop("values")
    if values and not service.vault:
        raise SecretConfigurationError("导入包含凭据值，管理员需先配置扩展主密钥；配置草稿已保留")
    if entry["kind"] == "package":
        installation = PackageBuilds(service.store).submit(scope, BuildRequest(name=entry["name"], package=entry["package"]),
                                                          secret_values=values, vault=service.vault)
        return {"installation": installation, "unresolved": entry["unresolved"]}
    saved = service.save_mcp(scope, name=entry["name"], config=entry["config"])
    if values:
        # Definition creation is acknowledged even if credential storage fails;
        # the caller receives the actual connection ID and can finish there.
        try:
            service.vault.put(scope, saved["id"], values, expected_version=saved["version"])
        except ValueError:
            return {"asset_id": saved["id"], "credentials_pending": True, "unresolved": entry["unresolved"]}
    return {"asset_id": saved["id"], "unresolved": entry["unresolved"]}
