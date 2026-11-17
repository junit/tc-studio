"""Current source authorization, shared by request and publication transactions."""

from .sources import parse_source
from .store import ExtensionConflict, ExtensionPermissionError


def validate_template(store, connection, scope, config):
    if not config.template_id:
        raise ExtensionPermissionError("个人来源必须从管理员来源创建")
    template = store._get(connection, scope, config.template_id)
    original = parse_source(template["config"]).model_dump(mode="json")
    if (template["kind"] != "source" or template["visibility"] != "shared" or not template["enabled"]
            or template["version"] != config.template_version or original["template_id"]):
        raise ExtensionConflict("来源模板已停用或改版，请重新创建个人来源")
    personal = config.model_dump(mode="json")
    if any(personal[key] != value for key, value in original.items() if key not in {"template_id", "template_version"}):
        raise ExtensionPermissionError("来源定义由管理员维护，个人副本不能修改下载目标或认证方式")


def current_source(store, connection, scope, source_id, version=None):
    source = store._get(connection, scope, source_id)
    if source["kind"] != "source" or not source["enabled"]:
        raise ExtensionConflict("来源已停用")
    if version is not None and source["version"] != version:
        raise ExtensionConflict("来源配置或个人授权已变更")
    config = parse_source(source["config"])
    if source["visibility"] == "personal":
        validate_template(store, connection, scope, config)
    elif config.template_id:
        raise ExtensionPermissionError("共享来源不能引用个人授权")
    return source, config


def source_snapshot(extensions, scope, source_id, expected_version=None):
    with extensions.store.connection() as connection:
        source, config = current_source(extensions.store, connection, scope, source_id, expected_version)
    token = None
    if config.auth_type == "token":
        if source["visibility"] != "personal":
            raise ExtensionPermissionError("请先从共享来源创建个人来源，再保存自己的访问令牌")
        if not extensions.vault:
            from .secrets import SecretConfigurationError
            raise SecretConfigurationError("部署尚未配置扩展主密钥")
        token = extensions.vault.get(scope, source_id, "source.token")
        if not token:
            raise ExtensionPermissionError("请先在个人来源中保存访问令牌")

    def check():
        with extensions.store.connection() as connection:
            current_source(extensions.store, connection, scope, source_id, source["version"])

    # A vault read uses a separate connection. Fence rotation/revocation between
    # the source read and the vault read before sending anything over the wire.
    check()
    return source, config, token, check
