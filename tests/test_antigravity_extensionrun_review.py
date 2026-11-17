"""Resume authorization only when the pinned connection definition is unchanged."""

import pytest

from tests.test_extensions_agent import setup  # noqa: F401
from core.extensions.agent_tools import SkillPackageRun, McpConnectionRun
from core.extensions.oauth import AuthorizationRequired
from core.extensions.secrets import SecretVault
from core.extensions.store import ExtensionConflict


@pytest.mark.parametrize("change_definition", [False, True])
def test_authorization_resume_accepts_credential_only_rotation(setup, change_definition):
    scope, service, context = setup
    service.vault = SecretVault(service.store, key=b"m" * 32)
    saved = service.save_mcp(scope, name="resume", config={"url": "https://fixture.invalid/mcp", "auth_type": "bearer"})
    service.store.replace_bindings(scope, context.bot_id, [saved["id"]])
    calls = []

    async def operation():
        calls.append(True)
        if len(calls) == 1:
            raise AuthorizationRequired()
        return "completed"

    def approve(_request):
        service.vault.put(scope, saved["id"], {"token": "synthetic-credential"})
        if change_definition:
            current = service.store.get_asset(scope, saved["id"])
            service.save_mcp(scope, name=current["name"], asset_id=saved["id"], expected_version=current["version"],
                config={**current["config"], "url": "https://changed.invalid/mcp"})
        return "approve"

    context.approval_requester = approve
    run = McpConnectionRun(context)
    if change_definition:
        with pytest.raises(ExtensionConflict):
            run.authorized_call(saved["id"], operation)
        assert len(calls) == 1
    else:
        assert run.authorized_call(saved["id"], operation) == "completed"
        run.check(saved["id"])


def test_resolved_personal_clone_replaces_template_in_directory(setup):
    scope, service, context = setup
    template = service.save_mcp(scope, name="template", visibility="shared", admin=True, config={"url": "https://fixture.invalid/mcp"})
    service.store.replace_bot_templates(scope, context.bot_id, [template["id"]])
    run = McpConnectionRun(context)
    personal = service.clone_mcp(scope, template["id"], name="personal")
    service.store.replace_bindings(scope, context.bot_id, [personal["id"]])
    assert run.personal_mcp(template["id"]) == personal["id"]
    assert [item["id"] for item in run.directory()["mcp_connections"]] == [personal["id"]]
