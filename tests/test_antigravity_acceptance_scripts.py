"""Exercise the actual CLI wrappers without starting servers or a browser."""

import ast
import json
from pathlib import Path
import runpy
import shutil
import subprocess
from types import SimpleNamespace

import pytest


SCRIPTS = (
    ("verify_extension_discovery_ui.py", 40, False),
    ("verify_network_settings_ui.py", 40, False),
    ("verify_public_bot_ui.py", 45, True),
)


def load_browser(script_name, run):
    path = Path(__file__).resolve().parents[1] / "scripts" / script_name
    namespace = runpy.run_path(str(path), run_name="acceptance_script_under_test")
    module = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    entrypoint = next(node for node in module.body if isinstance(node, ast.FunctionDef)
                      and any(isinstance(child, ast.FunctionDef) and child.name == "browser" for child in node.body))
    wrapper = next(node for node in entrypoint.body if isinstance(node, ast.FunctionDef)
                   and node.name == "browser")
    # Reuse the real command initialization and closure without running the
    # entrypoint's argument parsing, HTTP calls, servers or browser workflow.
    setup = [node for node in entrypoint.body[:entrypoint.body.index(wrapper)]
             if isinstance(node, ast.Assign)
             and any(isinstance(target, ast.Name) and target.id in {"prefix", "command"}
                     for target in node.targets)]
    namespace.update(root=path.parents[1], session="acceptance-cli-test",
                     subprocess=SimpleNamespace(run=run))
    exec(compile(ast.Module(body=[*setup, wrapper], type_ignores=[]), str(path), "exec"), namespace)
    return namespace["browser"]


@pytest.mark.parametrize(("script_name", "timeout", "uses_cwd"), SCRIPTS)
@pytest.mark.parametrize(("rtk_path", "expected_prefix"), (
    (None, ["agent-browser"]),
    ("/tools/rtk", ["rtk", "proxy", "agent-browser"]),
))
def test_browser_cli_runs_with_and_without_rtk(monkeypatch, script_name, timeout, uses_cwd,
                                             rtk_path, expected_prefix):
    def which(name):
        assert name == "rtk"
        return rtk_path

    monkeypatch.setattr(shutil, "which", which)
    calls = []
    expected_data = {"result": "CLI response"}

    def run(command, **kwargs):
        calls.append((command, kwargs))
        if command[0] == "rtk" and rtk_path is None:
            raise FileNotFoundError("rtk is not installed")
        return subprocess.CompletedProcess(
            command, 0, json.dumps({"success": True, "data": expected_data}), ""
        )

    browser = load_browser(script_name, run)
    code = 'document.querySelector("[aria-label=扩展搜索词]").value === "two words"'
    assert browser("eval", code) == expected_data
    expected_options = {"capture_output": True, "text": True, "timeout": timeout}
    if uses_cwd:
        expected_options["cwd"] = Path(__file__).resolve().parents[1]
    assert calls == [(
        [*expected_prefix, "--session", "acceptance-cli-test", "--json", "eval", code],
        expected_options,
    )]
