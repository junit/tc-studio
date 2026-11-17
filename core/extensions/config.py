"""Public extension configuration: credentials are accepted by separate APIs only."""

from typing import Literal
import re

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .network import NetworkPolicy

RESERVED_HEADERS = {"host", "content-length", "transfer-encoding", "connection", "upgrade", "cookie", "set-cookie", "proxy-authorization", "accept", "accept-encoding", "content-encoding", "content-type", "mcp-protocol-version", "mcp-session-id", "mcp-client-info", "last-event-id"}
OAUTH_TYPES = frozenset({"oauth", "client-credentials", "private-key-jwt", "enterprise"})
MACHINE_AUTH_TYPES = OAUTH_TYPES - {"oauth"}
PERSONAL_CLIENT_FIELDS = frozenset({"roots_enabled", "roots", "sampling_enabled", "sampling_max_tokens"})


class McpRoot(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    uri: str = Field(max_length=1024)
    name: str = Field(default="", max_length=128)

    @model_validator(mode="after")
    def valid_root(self):
        from urllib.parse import unquote, urlsplit
        parsed = urlsplit(self.uri)
        path = unquote(parsed.path)
        if (not self.uri.startswith("file:///") or parsed.netloc or parsed.query or parsed.fragment
                or "%" in path or "\\" in path or any(ord(char) < 32 for char in self.uri + path + self.name)
                or not path.startswith("/") or "//" in path or any(part in {".", ".."} for part in path.split("/"))):
            raise ValueError("工作区 URI 必须是无主机、无查询和无路径跳转的 file:/// 绝对地址")
        # Canonical spelling prevents duplicate roots through percent encoding.
        from urllib.parse import quote
        if self.uri != "file://" + quote(path, safe="/:-._~"):
            raise ValueError("工作区 URI 必须使用规范的 URL 编码")
        self.uri = "file://" + quote(path.rstrip("/") or "/", safe="/:-._~")
        return self


class McpConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    transport: Literal["streamable-http", "sse", "stdio"] = "streamable-http"
    url: str = Field(default="", max_length=2048)
    mode: Literal["auto", "legacy", "2026-07-28"] = "auto"
    description: str = Field(default="", max_length=16000)
    auth_type: Literal["none", "bearer", "api-key", "headers", "oauth", "client-credentials", "private-key-jwt", "enterprise"] = "none"
    api_key_header: str = "X-API-Key"
    secret_header_names: list[str] = Field(default_factory=list, max_length=16)
    client_id: str = Field(default="", max_length=2048)
    client_metadata_url: str = Field(default="", max_length=2048)
    scopes: list[str] = Field(default_factory=list, max_length=32)
    token_endpoint_auth_method: Literal["none", "client_secret_post", "client_secret_basic"] = "none"
    oauth_issuer: str = Field(default="", max_length=2048)
    jwt_algorithm: Literal["RS256", "ES256"] = "RS256"
    jwt_key_id: str = Field(default="", max_length=128)
    idp_issuer: str = Field(default="", max_length=2048)
    idp_client_id: str = Field(default="", max_length=2048)
    idp_token_auth_method: Literal["client_secret_basic", "client_secret_post"] = "client_secret_post"
    subject_token_type: Literal["urn:ietf:params:oauth:token-type:id_token", "urn:ietf:params:oauth:token-type:access_token"] = "urn:ietf:params:oauth:token-type:id_token"
    connect_timeout: float = Field(default=15, ge=1, le=120, strict=True, allow_inf_nan=False)
    call_timeout: float = Field(default=60, ge=1, le=300, strict=True, allow_inf_nan=False)
    stream_timeout: float = Field(default=60, ge=1, le=300, strict=True, allow_inf_nan=False)
    max_concurrency: int = Field(default=2, ge=1, le=4, strict=True)
    queue_capacity: int = Field(default=8, ge=0, le=16, strict=True)
    queue_timeout: float = Field(default=10, ge=0, le=30, allow_inf_nan=False, strict=True)
    starts_per_minute: int = Field(default=60, ge=1, le=600, strict=True)
    failure_threshold: int = Field(default=3, ge=1, le=10, strict=True)
    recovery_timeout: float = Field(default=30, ge=1, le=300, allow_inf_nan=False, strict=True)
    backoff_base: float = Field(default=1, ge=0.1, le=30, allow_inf_nan=False, strict=True)
    stdio_template_id: str = Field(default="", max_length=64)
    stdio_template_version: int = Field(default=0, ge=0)
    build_artifact_id: str = Field(default="", pattern=r"^(?:[0-9a-f]{64})?$")
    template_id: str = Field(default="", max_length=64)
    template_version: int = Field(default=0, ge=0)
    roots_enabled: bool = Field(default=False, strict=True)
    roots: list[McpRoot] = Field(default_factory=list, max_length=8)
    sampling_enabled: bool = Field(default=False, strict=True)
    sampling_max_tokens: int = Field(default=1024, ge=1, le=2048, strict=True)

    @field_validator("api_key_header", "secret_header_names")
    @classmethod
    def headers(cls, value):
        for name in [value] if isinstance(value, str) else value:
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9-]{0,63}", name) or name.lower() in RESERVED_HEADERS or name.lower().startswith("mcp-"):
                raise ValueError("扩展请求头名称无效或保留给协议")
        if isinstance(value, list) and len({item.lower() for item in value}) != len(value):
            raise ValueError("扩展请求头不能重复")
        return value

    @field_validator("scopes")
    @classmethod
    def valid_scopes(cls, value):
        if any(not item or len(item) > 128 or any(not 33 <= ord(char) <= 126 or char in {'"', '\\'} for char in item) for item in value) or len(set(value)) != len(value):
            raise ValueError("OAuth scope 无效")
        return value

    @model_validator(mode="after")
    def valid_transport(self):
        if len({root.uri for root in self.roots}) != len(self.roots):
            raise ValueError("工作区 URI 不能重复")
        if self.transport == "stdio":
            if bool(self.stdio_template_id) == bool(self.build_artifact_id) or self.url or self.auth_type not in {"none", "headers"}:
                raise ValueError("stdio 必须选择批准模板或已安装的构建产物，通过个人凭据字段授权")
            if self.build_artifact_id and self.stdio_template_version:
                raise ValueError("自动构建产物不能同时指定模板版本")
        else:
            if self.build_artifact_id or self.stdio_template_id or self.stdio_template_version:
                raise ValueError("HTTP 连接不能引用 stdio 模板或容器构建产物")
            NetworkPolicy().validate_url(self.url)
        if self.transport == "sse" and self.mode != "legacy":
            raise ValueError("旧 SSE 传输仅支持 legacy 模式")
        if self.client_metadata_url:
            if not self.client_metadata_url.startswith("https://"):
                raise ValueError("OAuth 客户端元数据地址必须使用 HTTPS")
            NetworkPolicy().validate_url(self.client_metadata_url)
        for issuer in (self.oauth_issuer, self.idp_issuer):
            if issuer:
                from urllib.parse import urlsplit
                NetworkPolicy().validate_url(issuer)
                if urlsplit(issuer).query:
                    raise ValueError("OAuth issuer 不能包含查询参数")
        if self.auth_type in MACHINE_AUTH_TYPES:
            if not self.oauth_issuer or not self.client_id.strip() or self.client_metadata_url:
                raise ValueError("机器或企业认证必须填写固定授权服务器 issuer 和预注册 client_id，不能使用动态注册")
            if self.auth_type != "private-key-jwt" and self.token_endpoint_auth_method == "none":
                raise ValueError("机器或企业认证必须选择 client_secret_basic 或 client_secret_post")
        if self.auth_type == "enterprise" and (not self.idp_issuer or not self.idp_client_id.strip()):
            raise ValueError("企业授权必须填写企业 IdP issuer 和预注册 IdP client_id")
        if any(any(ord(char) < 32 for char in value) for value in (self.client_id, self.idp_client_id, self.jwt_key_id)):
            raise ValueError("OAuth 客户端标识不能包含控制字符")
        return self
