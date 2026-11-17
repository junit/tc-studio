"""Closed package-build interface. Package metadata never supplies shell commands."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .stdio import StdioTemplate

RECIPE_VERSION = 1
BASE_IMAGES = {
    "npm": "node@sha256:dc26ae92c9fb15cf6b1d63e20f0944b2efe0f115b20e00be48fb23fceb061c54",
    "pypi": "python@sha256:935c3c5b12357a7e10caa9c1e6ca5692344d97cf229832ef584be2cec9fc03df",
}
REGISTRIES = {
    "npm": ("registry.npmjs.org",),
    "pypi": ("pypi.org", "files.pythonhosted.org"),
}


class PackageBuild(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    registry_type: Literal["npm", "pypi"]
    identifier: str = Field(min_length=1, max_length=214)
    version: str = Field(default="latest", min_length=1, max_length=128)
    entrypoint: str = Field(default="", max_length=128)
    arguments: list[str] = Field(default_factory=list, max_length=24)
    secret_env_names: list[str] = Field(default_factory=list, max_length=16)

    @field_validator("version")
    @classmethod
    def version_spec(cls, value):
        if not re.fullmatch(r"[A-Za-z0-9.*+!~^<>=|, -]+", value) or value.startswith(
            "-"
        ):
            raise ValueError(
                "包版本必须是版本号、标签或版本范围，不能使用 URL、路径或命令"
            )
        return value

    @field_validator("entrypoint")
    @classmethod
    def executable_name(cls, value):
        if value and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value):
            raise ValueError("启动入口必须是包声明的可执行名称")
        return value

    @field_validator("arguments")
    @classmethod
    def argv(cls, values):
        if any(
            len(value) > 1024 or any(ord(char) < 32 for char in value)
            for value in values
        ):
            raise ValueError("启动参数过长或包含控制字符")
        return values

    @field_validator("secret_env_names")
    @classmethod
    def env(cls, values):
        StdioTemplate.env(values)
        if len(set(values)) != len(values):
            raise ValueError("环境变量名称不能重复")
        return values

    @model_validator(mode="after")
    def package_name(self):
        pattern = (
            r"(?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*"
            if self.registry_type == "npm"
            else r"[A-Za-z0-9][A-Za-z0-9._-]*"
        )
        if not re.fullmatch(pattern, self.identifier):
            raise ValueError(
                "仅支持官方 npm / PyPI 的包名，不接受仓库、路径或自定义索引"
            )
        if self.registry_type == "pypi":
            self.identifier = re.sub(r"[-_.]+", "-", self.identifier).lower()
        return self


class BuildRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str = Field(min_length=1, max_length=128)
    package: PackageBuild

    @field_validator("name")
    @classmethod
    def visible_name(cls, value):
        value = value.strip()
        if not value or any(ord(char) < 32 for char in value):
            raise ValueError("连接名称不能为空或包含控制字符")
        return value


def profile(registry: str, *, network: str | None = None) -> dict:
    image = os.getenv(
        "TC_STUDIO_MCP_BUILD_" + registry.upper() + "_IMAGE", BASE_IMAGES[registry]
    )
    StdioTemplate.fixed_image(image)
    target = os.getenv(
        "TC_STUDIO_MCP_BUILD_PLATFORM",
        "linux/arm64"
        if platform.machine().lower() in {"aarch64", "arm64"}
        else "linux/amd64",
    )
    if target not in {"linux/amd64", "linux/arm64"}:
        raise ValueError("自动构建仅支持 linux/amd64 或 linux/arm64")
    network = (
        os.getenv("TC_STUDIO_MCP_BUILD_RUNTIME_NETWORK", "none")
        if network is None
        else network
    )
    StdioTemplate.approved_network(network)
    return {
        "recipe": RECIPE_VERSION,
        "image": image,
        "platform": target,
        "network": network,
    }


def fingerprint(value) -> str:
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=True
        ).encode()
    ).hexdigest()


def available() -> bool:
    return (
        os.getenv("TC_STUDIO_EXTENSION_DOCKER_ENABLED", "").lower() == "true"
        and os.getenv("TC_STUDIO_MCP_BUILD_ENABLED", "true").lower() == "true"
    )


def registry_package(package: dict) -> PackageBuild:
    """Only documented literal arguments and credential *names* survive discovery."""
    arguments = []
    bases = {
        "npm": {None, "https://registry.npmjs.org"},
        "pypi": {None, "https://pypi.org", "https://pypi.org/simple"},
    }
    if package.get("registryBaseUrl") not in bases.get(package["registryType"], set()):
        raise ValueError("此包使用私有索引，需要管理员提供专用构建配置")
    # Runtime flags could change npm/pip behaviour; package flags are runtime argv.
    if package.get("runtimeArguments"):
        raise ValueError("此包需要自定义运行时选项，请使用结构化包安装填写服务参数")
    supplied, environment = (
        package.get("packageArguments", []),
        package.get("environmentVariables", []),
    )
    if (
        not isinstance(supplied, list)
        or len(supplied) > 24
        or not isinstance(environment, list)
        or len(environment) > 16
    ):
        raise ValueError("包参数或凭据声明超过自动构建限制")
    for item in supplied:
        if not isinstance(item, dict) or item.get("variables") or item.get("isSecret"):
            raise ValueError("此包需要填写启动参数，请使用结构化包安装")
        value = item.get("value")
        if value is None:
            if item.get("isRequired"):
                raise ValueError("此包需要填写启动参数，请使用结构化包安装")
            continue
        if not isinstance(value, str) or any(char in value for char in "{}"):
            raise ValueError("包启动参数需要填写，请使用结构化包安装")
        if item.get("type") == "named":
            name = item.get("name")
            if not isinstance(name, str) or not name:
                raise ValueError("命名启动参数缺少名称，请使用结构化包安装")
            arguments.append(name)
        arguments.append(value)
    names = [item["name"] for item in environment]
    return PackageBuild(
        registry_type=package["registryType"],
        identifier=package["identifier"],
        version=package.get("version") or "latest",
        arguments=arguments,
        secret_env_names=names,
    )
