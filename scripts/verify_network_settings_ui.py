"""Verify network settings through real HTTP/SQLite on a disposable source copy.

Run with the repository venv. Requires agent-browser and the built static assets.
No model calls, external network calls, or developer data are used.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


def isolated_main(root: Path) -> None:
    if not root.name.startswith("tc-studio-checks-"):
        raise RuntimeError("This verifier must run inside the isolated source-copy runner")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    session = f"tc-network-ui-{os.getpid()}"
    checks = []

    def http(path, payload=None):
        request = Request(base + path, data=None if payload is None else json.dumps(payload).encode(),
                          headers={"Content-Type": "application/json"}, method="GET" if payload is None else "PUT")
        try:
            response = urlopen(request, timeout=10)
        except HTTPError as error:
            response = error
        with response:
            return response.status, json.load(response)

    def browser(*arguments):
        if arguments[0] in {"find", "click", "fill", "select", "check"}:
            browser("snapshot", "-i")
        prefix = ["rtk", "proxy"] if shutil.which("rtk") else []
        result = subprocess.run([*prefix, "agent-browser", "--session", session, "--json", *arguments],
                                capture_output=True, text=True, timeout=40)
        if result.returncode:
            raise RuntimeError(result.stdout + result.stderr)
        value = json.loads(result.stdout)
        if not value.get("success"):
            raise RuntimeError(str(value))
        return value["data"]

    def evaluate(code):
        return browser("eval", code).get("result")

    def click(name):
        browser("find", "role", "button", "click", "--name", name, "--exact")

    def network_tab():
        browser("find", "role", "tab", "click", "--name", "网络访问", "--exact")

    def checked(name, success):
        assert success, name
        checks.append(name)
        print("PASS:", name, flush=True)

    def save():
        browser("wait", "--fn", '!document.querySelector("dialog button[type=submit]").disabled')
        click("保存更改")
        browser("wait", "--text", "配置已保存。")

    def reopen():
        click("关闭")
        click("配置")
        network_tab()

    log_path = root / ".check-tmp" / "network-ui-server.log"
    with log_path.open("w") as log:
        server = subprocess.Popen([sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", str(port)],
                                  cwd=root, stdout=log, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 25
            while True:
                try:
                    if http("/api/agent/capabilities")[0] == 200:
                        break
                except (URLError, OSError):
                    pass
                if server.poll() is not None or time.monotonic() >= deadline:
                    raise RuntimeError("Isolated server did not become ready")
                time.sleep(0.1)
            browser("open", base + "/#agent")
            browser("wait", "--fn", '!!document.querySelector("aside button[aria-haspopup=dialog]")')
            click("配置")
            browser("scrollintoview", "#settings-panel-model summary")
            browser("focus", "#settings-panel-model summary")
            browser("press", "Enter")
            browser("wait", "--fn", 'document.querySelector("#settings-panel-model details").open')
            for key, value in (("max_steps", "1"), ("context_budget", "1024"), ("max_context_turns", "1")):
                browser("scrollintoview", f"#model-{key}")
                browser("fill", f"#model-{key}", value)
                browser("wait", "--fn", f'document.querySelector("#model-{key}").value === {json.dumps(value)}')
            checked("backend-valid lower limits are entered and pass native form validation", evaluate('document.querySelector("dialog form").checkValidity()'))
            save()
            status, model = http("/api/agent/config")
            checked("lower model limits save unchanged through real HTTP and SQLite", status == 200 and all(
                model["config"][key] == value for key, value in (("max_steps", 1), ("context_budget", 1024), ("max_context_turns", 1))))
            network_tab()
            checked("safe initial defaults", evaluate('document.querySelector("#web-mode").value === "disabled" && document.querySelector("#extension-mode").value === "all_public"'))
            browser("select", "#web-mode", "all_public")
            browser("fill", "#web-denied", "blocked.example.com\n*.blocked.example.com")
            browser("fill", "#extension-denied", "skills.sh")
            browser("find", "text", "部署级私网例外", "click")
            browser("fill", "#extension-origins", "https://skills.sh\nhttps://registry.modelcontextprotocol.io\nhttps://api.github.com")
            browser("fill", "#web-origins", "https://intranet.example.com")
            save()
            _, stored = http("/api/agent/capabilities")
            checked("shared save persists all sections in real SQLite", stored["version"] == 1 and stored["web_read"]["mode"] == "all_public" and stored["deployment_network"]["version"] == 1)
            status, denial = http("/api/extensions/market/skill-packages?q=pdf")
            checked("deny overrides exact private-origin exception", status == 502 and denial["detail"]["code"] == "market_website_policy")
            checked("only one save button, clean after acknowledgement", evaluate('document.querySelectorAll("dialog button[type=submit]").length === 1 && document.querySelector("dialog button[type=submit]").disabled'))
            reopen()
            browser("find", "text", "部署级私网例外", "click")
            checked("close and reopen preserves rules and deployment settings", evaluate('document.querySelector("#web-denied").value.includes("*.blocked.example.com") && document.querySelector("#extension-origins").value.includes("https://skills.sh")'))
            browser("fill", "#web-origins", "https://*.invalid.example")
            click("保存更改")
            browser("wait", "--fn", 'document.activeElement.id === "web-origins"')
            checked("wildcard origin is rejected locally with focus and no write", evaluate('document.querySelector("#web-origins").getAttribute("aria-invalid") === "true"') and http("/api/agent/capabilities")[1]["deployment_network"]["version"] == 1)
            browser("fill", "#web-origins", "https://intranet.example.com")
            browser("select", "#extension-mode", "allowlist")
            browser("fill", "#extension-domains", "*")
            browser("fill", "#extension-denied", "skills.sh\nextra.example.com")
            save()
            checked("star normalizes to public mode without losing denials", evaluate('document.querySelector("#extension-mode").value === "all_public" && document.querySelector("#extension-denied").value.includes("extra.example.com")'))
            browser("select", "#extension-mode", "allowlist")
            browser("fill", "#extension-domains", "*")
            browser("select", "#extension-mode", "disabled")
            save()
            checked("disabled wins over a retained star draft", http("/api/agent/capabilities")[1]["extension_network"]["mode"] == "disabled")
            browser("select", "#extension-mode", "all_public")
            save()

            # A real competing writer must cause a conflict and retain the draft.
            _, current = http("/api/agent/capabilities")
            status, _ = http("/api/agent/capabilities", {key: current[key] for key in
                ["catalog_version", "disabled_ids", "enabled_ids", "web_read", "extension_network"]} | {"expected_version": current["version"]})
            assert status == 200
            browser("fill", "#extension-denied", "skills.sh\npending.example.com")
            click("保存更改")
            browser("wait", "--fn", 'document.querySelector("dialog button[type=submit]").disabled && document.querySelector("dialog").innerText.includes("重新载入")')
            checked("concurrent write conflict preserves pending draft", evaluate('document.querySelector("#extension-denied").value.includes("pending.example.com")'))
            click("重新载入")
            click("放弃并重新载入")
            browser("wait", "--fn", '!document.querySelector("dialog").innerText.includes("放弃并重新载入")')
            network_tab()
            checked("explicit conflict recovery reloads acknowledged rules", evaluate('document.querySelector("#extension-denied").value.includes("extra.example.com") && !document.querySelector("#extension-denied").value.includes("pending.example.com")'))

            # This file exists only inside the temporary source-copy directory.
            (root / "network.toml").write_text('[network]\nextension_private_origins = ["https://skills.sh"]\n', encoding="utf-8")
            reopen()
            browser("find", "text", "部署级私网例外", "click")
            checked("live file configuration locks only the declared field", evaluate('document.querySelector("#extension-origins").readOnly && document.querySelector("#extension-origins").value === "https://skills.sh" && !document.querySelector("#web-origins").readOnly && document.querySelector("dialog").innerText.includes("部署配置文件")'))
            audit = browser("a11y", "--selector", "dialog", "--tags", "wcag2a,wcag2aa")
            checked("desktop network form accessibility", audit["counts"]["violations"] == 0)
            click("关闭")
            click("我的扩展")
            browser("wait", "--fn", '!!document.querySelector("#extension-tab-skill_package") && !document.querySelector("#extension-tab-skill_package").disabled')
            browser("find", "role", "tab", "click", "--name", "技能包", "--exact")
            browser("find", "role", "button", "click", "--name", "发现技能包", "--exact")
            browser("fill", '[aria-label="扩展搜索词"]', "pdf")
            click("搜索")
            browser("wait", "--text", "私网例外不能覆盖拒绝域名")
            checked("market website denial points to the correct settings", evaluate('document.querySelector("dialog").innerText.includes("配置 → 网络访问 → 技能来源与 MCP HTTP") && !document.querySelector("dialog").innerText.includes("TC_STUDIO_EXTENSION_PRIVATE_ORIGINS")'))
            click("关闭我的扩展")
            browser("set", "viewport", "390", "844")
            browser("open", base + "/?network-mobile=1#agent")
            browser("wait", "--fn", '!!document.querySelector("button[title=打开智能体列表]")')
            browser("wait", "--fn", 'document.querySelector("aside").getBoundingClientRect().right <= 1')
            browser("click", "button[title=打开智能体列表]")
            browser("wait", "--fn", '(() => { const b=document.querySelector("aside button[aria-haspopup=dialog]"); if(!b)return false;const r=b.getBoundingClientRect();return document.querySelector("aside").getBoundingClientRect().left===0&&r.left>=0&&r.right<=innerWidth&&b.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2)); })()')
            click("配置")
            network_tab()
            checked("390px form and shared footer have no horizontal overflow", evaluate('(() => { const d=document.querySelector("dialog"),r=d.getBoundingClientRect(),f=d.querySelector("footer").getBoundingClientRect();return r.left>=0&&r.right<=innerWidth+1&&d.scrollWidth<=innerWidth&&f.bottom<=innerHeight+1; })()'))
            evaluate('document.documentElement.classList.add("dark");true')
            audit = browser("a11y", "--selector", "dialog", "--tags", "wcag2a,wcag2aa")
            checked("dark mobile network form accessibility", audit["counts"]["violations"] == 0)
            checked("no browser runtime errors", not browser("errors").get("errors"))
            print(json.dumps({"passed": len(checks), "checks": checks, "a11y_incomplete": audit["counts"]["incomplete"],
                              "evidence": "isolated real HTTP/SQLite; external requests denied before DNS"}, ensure_ascii=False), flush=True)
        except Exception:
            print("Isolated browser verification failed; developer instance was not modified", file=sys.stderr)
            raise
        finally:
            try:
                browser("close")
            finally:
                server.terminate()
                try:
                    server.wait(5)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait(5)


if __name__ == "__main__":
    source_root = Path(__file__).resolve().parents[1]
    if sys.argv[1:] == ["--isolated-child"]:
        isolated_main(source_root)
    else:
        raise SystemExit(subprocess.call([sys.executable, str(source_root / "scripts/run_isolated_checks.py"),
            sys.executable, "scripts/verify_network_settings_ui.py", "--isolated-child"], cwd=source_root))
