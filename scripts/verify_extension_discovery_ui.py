"""Verify simple discovery installation with real HTTP/SQLite on disposable data.

Provider responses are deterministic fixtures; no external service, model or
package manager is called. This does not establish Docker/runtime acceptance.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from urllib.error import URLError
from urllib.parse import unquote
from urllib.request import Request, urlopen
import zipfile


def fixture_server(port):
    import asyncio
    import os
    os.environ["TC_STUDIO_EXTENSION_MASTER_KEY"] = base64.b64encode(b"v" * 32).decode()
    import uvicorn
    from app import app
    from apis import extensions as api
    from core.extensions import market_install, marketplace, build_specs, builds as build_storage
    from core.runtime_context import AuthScope

    contents, blobs, bundles = {}, {}, {}
    for name in ("pdf", "csv-tools", "xlsx-tools"):
        content = f"---\nname: {name}\ndescription: Test instructions\nlicense: MIT\n---\nUse approved tools.\n".encode()
        contents[name] = content
        blobs[name] = hashlib.sha1(f"blob {len(content)}\0".encode() + content).hexdigest()
        bundle = io.BytesIO()
        with zipfile.ZipFile(bundle, "w") as archive:
            archive.writestr(f"{name}/SKILL.md", content)
        bundles[name] = bundle.getvalue()
    parallel_started, parallel_release = set(), asyncio.Event()

    @app.get("/_fixture/installs")
    def install_status():
        return {"started": sorted(parallel_started)}

    @app.put("/_fixture/release-installs")
    async def release_installs():
        parallel_release.set()
        return {"released": True}
    def entry(name, title, **fields):
        return {"server": {"name": name, "title": title, "version": "1.0.0", "description": "Test <img src=x> description with a deliberately long sentence for narrow layouts.", **fields},
                "_meta": {"io.modelcontextprotocol.registry/official": {"status": "active"}}}
    entries = [
        entry("org.example/weather-remote", "Weather Remote", remotes=[{"type": "streamable-http", "url": "https://weather.example/mcp"}]),
        entry("org.example/weather-local", "Weather Local", packages=[{"registryType": "pypi", "identifier": "weather-mcp", "version": "2.0.0", "transport": {"type": "stdio"}}]),
        entry("org.example/weather-blocked", "Weather Not Prepared", packages=[{"registryType": "npm", "identifier": "@org/weather-extra", "version": "3.0.0", "transport": {"type": "stdio"}}]),
    ]
    async def get_json(url, params=None, **kwargs):
        if url == marketplace.SKILLS_API:
            names = ("csv-tools", "xlsx-tools") if params.get("q") == "parallel" else ("pdf",)
            return {"skills": [{"id": f"acme/doc-tools/{name}", "name": name, "source": "acme/doc-tools", "skillId": name, "installs": 1234} for name in names]}
        if url == marketplace.REGISTRY_API:
            return {"servers": json.loads(json.dumps(entries)), "metadata": {}}
        if url.startswith(marketplace.REGISTRY_API + "/"):
            return next(json.loads(json.dumps(item)) for item in entries if "/" + item["server"]["name"] + "/versions/1.0.0" in unquote(url))
        if url.endswith("/commits"):
            return [{"sha": "a" * 40}]
        if "/git/commits/" in url:
            return {"sha": "a" * 40, "tree": {"sha": "b" * 40}}
        if "/git/trees/" in url:
            return {"truncated": False, "tree": [{"path": f"skills/{name}/SKILL.md", "type": "blob", "mode": "100644", "sha": blobs[name], "size": len(value)} for name, value in contents.items()]}
        if "/git/blobs/" in url:
            name = next(name for name, blob in blobs.items() if url.endswith("/" + blob))
            content = contents[name]
            return {"encoding": "base64", "content": base64.b64encode(content).decode()}
        raise AssertionError("Unexpected provider request")
    async def fetch_source(source):
        name = source.subdirectory.rsplit("/", 1)[-1]
        if name != "pdf":
            parallel_started.add(name)
            await parallel_release.wait()
        return bundles[name], {"type": "github", "repository": source.repository, "commit": source.commit, "subdirectory": source.subdirectory}
    marketplace.get_json = get_json
    api.fetch_source = fetch_source
    from core.extensions.mcp_runtime import McpRuntime
    connection_behavior = {"mode": "normal", "asset_id": "", "started": 0, "finished": 0}
    connection_release = asyncio.Event()

    @app.get("/_fixture/connections")
    def connection_status():
        return dict(connection_behavior)

    @app.put("/_fixture/connections")
    def configure_connections(payload: dict):
        connection_release.clear()
        connection_behavior.update(mode=payload.get("mode", "normal"), asset_id=payload.get("asset_id", ""), started=0, finished=0)
        return dict(connection_behavior)

    @app.put("/_fixture/release-connection")
    async def release_connection():
        connection_release.set()
        return {"released": True}

    async def discover(self, scope, asset_id, *, persist=True, **_kwargs):
        asset, _config = self.asset(scope, asset_id)
        if asset_id == connection_behavior["asset_id"]:
            connection_behavior["started"] += 1
            if connection_behavior["mode"] == "slow":
                await connection_release.wait()
            elif connection_behavior["mode"] == "circuit":
                from core.extensions.admission import McpBusy
                raise McpBusy("circuit_open", retry_after=30)
            elif connection_behavior["mode"] == "recovery":
                from core.extensions.stdio import StdioUnavailable
                intent = build_storage.PackageBuilds(self.store).request_template_recovery(scope, asset["config"]["stdio_template_id"])
                raise StdioUnavailable("stdio_image_recovery_queued", "本机服务镜像不存在", recovery_id=intent["id"])
            connection_behavior["finished"] += 1
        catalog = {"protocol_version": "2025-11-25", "tools": [
            {"name": "lookup", "title": "查询报告", "description": "Look up a report by name. " * 12 + "<img src=x onerror=alert(1)> Full description ending.",
             "inputSchema": {"type": "object", "required": ["query"], "properties": {
                 "query": {"type": "string", "description": "报告名称或关键词"},
                 "limit": {"type": "integer", "default": 0, "enum": [0, 10, 20]},
             }}, "outputSchema": {"type": "object"}},
            {"name": "write", "description": "Write a report", "inputSchema": {"type": "object"}},
            *[{"name": f"extra_{index:02}", "description": "Test narrow layout " + "x" * 200 if index == 1 else f"Extra tool description {index}" + (" 分页关键词" if index == 51 else ""), "inputSchema": {"type": "object"}} for index in range(1, 52)],
        ], "resources": [], "prompts": []}
        if persist:
            self.store.save_catalog(scope, asset_id, catalog, version=asset["version"], credential_version=asset["credential_version"])
        return catalog
    # Simulated upstream only; the UI, setup endpoint, permission validation and
    # personal bindings below use the real application and isolated SQLite.
    McpRuntime.discover = discover
    # Only the discovery availability probe is simulated. No Docker operation is
    # invoked, no host execution permission is enabled, no image is downloaded.
    market_install.stdio_deployment_error = lambda: ""
    automatic_builds = [False]
    build_specs.available = lambda: automatic_builds[0]
    build_storage.available = build_specs.available
    api.package_builds_available = build_specs.available
    service = api.service()

    # Exercise response ordering and partial saves against the real endpoints.
    # Only counters are exposed: the fixture never returns credential contents.
    save_behavior = {"definition_calls": 0, "credential_calls": 0, "definition_completed": False,
                     "response_released": False, "fail_credentials": False, "hold_definition": False}
    save_release = asyncio.Event()

    @app.put("/_fixture/save-behavior")
    def configure_save_behavior(payload: dict):
        save_release.clear()
        save_behavior.update(definition_calls=0, credential_calls=0, definition_completed=False,
                             response_released=False, fail_credentials=payload.get("fail_credentials", False),
                             hold_definition=payload.get("hold_definition", False))
        return dict(save_behavior)

    @app.get("/_fixture/saves")
    def saved_request_counts():
        return dict(save_behavior)

    @app.put("/_fixture/release-save")
    async def release_save():
        save_release.set()
        return {"released": True}

    @app.middleware("http")
    async def control_save_responses(request, call_next):
        from starlette.responses import JSONResponse
        path = request.url.path
        if request.method == "PUT" and path.startswith("/api/extensions/mcp/"):
            suffix = path.removeprefix("/api/extensions/mcp/")
            if suffix.endswith("/credentials"):
                save_behavior["credential_calls"] += 1
                if save_behavior["fail_credentials"]:
                    save_behavior["fail_credentials"] = False
                    return JSONResponse({"detail": "Temporary fixture credential failure"}, status_code=503)
            elif "/" not in suffix:
                save_behavior["definition_calls"] += 1
                response = await call_next(request)
                save_behavior["definition_completed"] = response.status_code == 200
                if save_behavior["hold_definition"]:
                    await save_release.wait()
                save_behavior["response_released"] = True
                return response
        return await call_next(request)

    reference = marketplace.registry_item(entries[1])["options"][0]["package"]
    def finish_fixture(builds, job, image):
        package = job["spec"]
        version = package["version"] if package["version"][0].isdigit() else "1.0.0"
        locked = job.get("locked") or ([{
            "name": package["identifier"], "version": version,
            "file": package["identifier"].replace("-", "_") + f"-{version}-py3-none-any.whl", "sha256": "c" * 64,
        }] if package["registry_type"] == "pypi" else {"lockfileVersion": 3, "packages": {
            "": {"dependencies": {package["identifier"]: package["version"]}},
            "node_modules/" + package["identifier"]: {
                "version": version, "resolved": f'https://registry.npmjs.org/{package["identifier"]}/-/fixture-{version}.tgz', "integrity": "sha512-YQ==",
            },
        }})
        builds.save_resolution(job, locked)
        builds.heartbeat(job, "packaging")
        builds.finish(job, {"image": image, "command": ["/app/weather" if package["identifier"] == "weather-mcp" else "/app/fixture", *package["arguments"]], "network": job["profile"]["network"], "secret_env_names": package["secret_env_names"]}, {
            "lock": locked, "package": package, "profile": job["profile"], "resolved_version": version, "expanded_bytes": 1024,
        })

    # A repair may only reuse an already recorded recipe and its original lock;
    # a registry display reference by itself is not reproducible provenance.
    automatic_builds[0] = True
    seeded_builds = build_storage.PackageBuilds(service.store)
    seed_scope = AuthScope(subject="fixture-builder")
    seed = seeded_builds.submit(seed_scope, build_specs.BuildRequest(name="Fixture runtime recipe", package=build_specs.PackageBuild(
        registry_type="pypi", identifier="weather-mcp", version="2.0.0",
    )))
    finish_fixture(seeded_builds, seeded_builds.claim(), "sha256:" + "a" * 64)
    seeded_builds.cancel(seed_scope, seed["id"])
    automatic_builds[0] = False
    service.store.save_asset(AuthScope(subject="local"), kind="stdio_template", name="Test Weather runtime", visibility="shared", admin=True,
                             config={"image": "sha256:" + "a" * 64, "command": ["/app/weather"], "market_package": reference})

    @app.put("/_fixture/package-builds")
    def package_build_fixture(payload: dict):
        # Explicit fake executor only for browser evidence. Queue, cancellation,
        # publication and personal connections remain real HTTP/SQLite code.
        automatic_builds[0] = payload.get("enabled", automatic_builds[0])
        builds = build_storage.PackageBuilds(service.store)
        if payload.get("complete"):
            while job := builds.claim():
                finish_fixture(builds, job, "sha256:" + "b" * 64)
            for pending in builds.pending_publications():
                builds.publish(pending)
            if connection_behavior["mode"] == "recovery":
                connection_behavior["mode"] = "normal"
        return {"items": builds.list(AuthScope(subject="local"))}

    @app.put("/_fixture/completed-activity/{asset_id}")
    def completed_activity(asset_id: str):
        from core.extensions.observation_store import McpActivities
        activities = McpActivities(service.store)
        scope = AuthScope(subject="local")
        job = activities.begin(scope, asset_id, "tool", "completed-history-tool",
                               {"bot_id": "default_assistant", "run_id": "finished-fixture-run"})
        activities.finish(scope, job, succeeded=True)
        return {"activities": activities.list(scope, bot_id="default_assistant")}

    uvicorn.run(app, host="127.0.0.1", port=port)


def isolated_main(root, *, scroll_only=False):
    if not root.name.startswith("tc-studio-checks-"):
        raise RuntimeError("Run through the isolated source-copy runner")
    with tempfile.TemporaryDirectory(prefix="tc-studio-review-ui-") as screenshots:
        _verify_ui(root, Path(screenshots), scroll_only=scroll_only)


def _verify_ui(root, screenshots, *, scroll_only=False):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    base, session = f"http://127.0.0.1:{port}", f"tc-discovery-ui-{port}"
    checks = []
    def http(path, payload=None):
        request = Request(base + path, data=None if payload is None else json.dumps(payload).encode(),
                          headers={"Content-Type": "application/json"}, method="GET" if payload is None else "PUT")
        with urlopen(request, timeout=10) as response:
            return json.load(response)
    def browser(*arguments):
        if arguments[0] in {"find", "click", "fill", "select", "check"}:
            # Refresh accessibility refs after React updates before resolving
            # a semantic action; do not act on a previous page's cached tree.
            browser("snapshot", "-i")
        prefix = ["rtk", "proxy"] if shutil.which("rtk") else []
        result = subprocess.run([*prefix, "agent-browser", "--session", session, "--json", *arguments], capture_output=True, text=True, timeout=40)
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
    def wait_connection_count(field, count):
        deadline = time.monotonic() + 5
        while http("/_fixture/connections")[field] != count:
            if time.monotonic() >= deadline:
                raise AssertionError(f"Connection fixture did not reach {field}={count}")
            time.sleep(0.05)
    def tab(name):
        selector = "#extension-tab-skill_package" if name == "技能包" else "#extension-tab-mcp"
        browser("wait", "--fn", f'!!document.querySelector("{selector}") && !document.querySelector("{selector}").disabled')
        browser("click", selector)
    def checked(name, condition):
        assert condition, name
        checks.append(name)
        print("PASS:", name, flush=True)
    def open_extensions():
        browser("wait", "--fn", r'(()=>{const b=document.querySelector("button[title=我的扩展]");if(!b)return false;const r=b.getBoundingClientRect();return r.width>0&&r.left>=0&&r.right<=innerWidth&&b.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2))})()')
        click("我的扩展")
        browser("wait", "--fn", r'!!document.querySelector("#extension-tab-skill_package") && !document.querySelector("#extension-tab-skill_package").disabled')
    def search(family, text):
        tab(family)
        click("发现技能包" if family == "技能包" else "发现 MCP")
        browser("fill", '[aria-label="扩展搜索词"]', text)
        click("搜索")
        browser("wait", "--fn", r'document.querySelectorAll("[data-market-result]").length > 0')
    def row_actions_right():
        return evaluate(r'Array.from(document.querySelectorAll("[data-market-result]")).every(row=>{const body=row.firstElementChild, action=body.lastElementChild, r=action.getBoundingClientRect(), b=body.getBoundingClientRect();return r.right<=b.right+1&&r.right>=b.right-1&&r.left>b.left&&r.width>0})')
    def tool_wheel_check(label):
        # Place the old nested scroller at its bottom, but leave room in the
        # dialog. A real pointer wheel must still move the dialog's content.
        point = evaluate(r'''(()=>{
          const main=document.querySelector("dialog main"), list=document.querySelector('[aria-label="MCP 工具目录"]');
          main.scrollTop=0; list.scrollTop=list.scrollHeight;
          const m=main.getBoundingClientRect(), r=list.getBoundingClientRect();
          return {x:r.left+12,y:(Math.max(m.top,r.top)+Math.min(m.bottom,r.bottom))/2,before:main.scrollTop};
        })()''')
        browser("mouse", "move", str(point["x"]), str(point["y"]))
        browser("mouse", "wheel", "240")
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            if evaluate('document.querySelector("dialog main").scrollTop') > point["before"] + 20:
                break
            time.sleep(0.05)
        metrics = evaluate(r'''(()=>{
          const main=document.querySelector("dialog main"), list=document.querySelector('[aria-label="MCP 工具目录"]');
          return {mainTop:main.scrollTop,mainMax:main.scrollHeight-main.clientHeight,listTop:list.scrollTop,
            listMax:list.scrollHeight-list.clientHeight,contain:getComputedStyle(list).overscrollBehaviorY};
        })()''')
        print(json.dumps({"wheel": label, "metrics": metrics}), flush=True)
        checked(label, metrics["mainTop"] > point["before"] + 20)
    log_path = root / ".check-tmp" / "discovery-ui-server.log"
    with log_path.open("w") as log:
        server = subprocess.Popen([sys.executable, "scripts/verify_extension_discovery_ui.py", "--fixture-server", str(port)], cwd=root, stdout=log, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 25
            while True:
                try:
                    http("/api/extensions")
                    break
                except (URLError, OSError):
                    if server.poll() is not None or time.monotonic() >= deadline:
                        raise RuntimeError("Fixture server failed: " + log_path.read_text()[-2500:])
                    time.sleep(0.1)
            browser("open", base + "/#agent")
            browser("wait", "--fn", r'!!document.querySelector("aside button[aria-haspopup=dialog]")')
            open_extensions()
            search("技能包", "pdf")
            checked("skill has a preview action before import", evaluate(r'!!document.querySelector("button[aria-label=\"预览 pdf\"]")'))
            checked("desktop result actions align to row right", row_actions_right())
            click("预览 pdf")
            browser("wait", "--text", "确认导入并安装")
            checked("review does not create an asset", not any(value["kind"] == "skill_package" for value in http("/api/extensions")["assets"]))
            click("确认导入并安装")
            browser("wait", "--text", "已安装")
            assets = http("/api/extensions")["assets"]
            skills = [value for value in assets if value["kind"] == "skill_package"]
            checked("confirmed import creates a real inspected SQLite installation and keeps search context", len(skills) == 1 and skills[0]["install"]["enabled"] and skills[0]["install"]["generation"] == 1 and evaluate(r'document.querySelector("[aria-label=扩展搜索词]").value === "pdf"'))
            click("搜索")
            browser("wait", "--text", "已安装")
            checked("repeat search reports installed without duplicate assets", len([value for value in http("/api/extensions")["assets"] if value["kind"] == "skill_package"]) == 1)
            click("管理")
            browser("wait", "--fn", r'!!document.querySelector("[aria-label=技能文件目录]") || document.querySelector("dialog").innerText.includes("SKILL.md")')
            checked("manage opens the existing skill package viewer", evaluate(r'document.querySelector("dialog").innerText.includes("SKILL.md")'))
            browser("screenshot", str(screenshots / "skill-package-desktop.png"))
            search("技能包", "parallel")
            click("预览 csv-tools")
            checked("one active preview leaves another row available", evaluate(r'!document.querySelector("button[aria-label=\"预览 xlsx-tools\"]").disabled'))
            click("预览 xlsx-tools")
            deadline = time.monotonic() + 5
            while len(http("/_fixture/installs")["started"]) != 2 and time.monotonic() < deadline:
                time.sleep(0.05)
            checked("both UI previews reach concurrent bundle inspection", http("/_fixture/installs")["started"] == ["csv-tools", "xlsx-tools"])
            http("/_fixture/release-installs", {})
            browser("wait", "--fn", r'document.querySelectorAll("section[aria-label=市场技能包审阅]").length===2')
            for item in ("csv-tools", "xlsx-tools"):
                selector = f'[data-market-result="acme/doc-tools/{item}"] section > div:last-child button:first-child'
                browser("scrollintoview", selector)
                browser("click", selector)
                browser("wait", "--fn", "document.querySelector(" + json.dumps(f'[data-market-result="acme/doc-tools/{item}"]') + ').innerText.includes("已安装")')
            skills = [value for value in http("/api/extensions")["assets"] if value["kind"] == "skill_package"]
            checked("reviewed parallel results preserve all SQLite installations", len(skills) == 3 and all(value["install"]["generation"] == 1 for value in skills))
            search("MCP", "weather")
            checked("untrusted metadata stays text and result actions remain aligned", evaluate(r'!document.querySelector("[data-market-result] img")') and row_actions_right())
            click("添加 Weather Remote")
            browser("wait", "--fn", r'document.querySelector("[data-market-result=\"org.example/weather-remote@1.0.0\"]").innerText.includes("已添加")')
            checked("remote add persists personal connection without leaving results", len([value for value in http("/api/extensions")["assets"] if value["kind"] == "mcp" and value["config"]["transport"] == "streamable-http"]) == 1 and evaluate(r'document.querySelectorAll("[data-market-result]").length===3'))
            click("添加 Weather Local")
            browser("wait", "--fn", r'document.querySelector("[data-market-result=\"org.example/weather-local@1.0.0\"]").innerText.includes("已添加")')
            locals_ = [value for value in http("/api/extensions")["assets"] if value["kind"] == "mcp" and value["config"]["transport"] == "stdio"]
            checked("stdio add automatically selects approved package environment and empty URL", len(locals_) == 1 and locals_[0]["config"]["url"] == "" and bool(locals_[0]["config"]["stdio_template_id"]))
            template = next(value for value in http("/api/extensions")["assets"] if value["kind"] == "stdio_template")
            updated = http("/api/extensions/stdio-templates/" + template["id"], {"name": template["name"], "config": template["config"], "expected_version": template["version"]})
            click("搜索")
            browser("wait", "--text", "需更新")
            click("更新")
            browser("wait", "--fn", r'document.querySelector("[data-market-result=\"org.example/weather-local@1.0.0\"]").innerText.includes("已添加")')
            current_local = next(value for value in http("/api/extensions")["assets"] if value["id"] == locals_[0]["id"])
            checked("explicit runtime update advances the existing connection without duplicates", current_local["config"]["stdio_template_version"] == updated["version"] and len([value for value in http("/api/extensions")["assets"] if value["kind"] == "mcp"]) == 2)
            checked("unprepared npm package reports its blocker instead of HTTP setup", evaluate(r'(()=>{const r=document.querySelector("[data-market-result=\"org.example/weather-blocked@1.0.0\"]");return r.innerText.includes("npm（stdio）")&&r.innerText.includes("尚未准备本机运行环境")&&!r.innerText.includes("HTTP")})()'))
            browser("click", '[data-market-result="org.example/weather-remote@1.0.0"] button')
            browser("wait", "--text", "已添加，尚未连接")
            checked("saved MCP shows the missing step with optional monitoring absent", evaluate(r'document.querySelector("#mcp-content-connection").hidden&&!document.querySelector("dialog").innerText.includes("启动监听")&&!document.querySelector("dialog").innerText.includes("执行模板")'))
            click("连接并读取工具")
            browser("wait", "--fn", r'!!document.querySelector("[aria-label=\"启用工具 lookup\"]")')
            checked("one connection action persists a directory without silently granting tools", evaluate(r'!document.querySelector("[aria-label=\"启用工具 lookup\"]").checked&&!document.querySelector("[aria-label=\"启用工具 write\"]").checked'))
            checked("53 tools render at most 20 compact rows with descriptions clamped to two lines", evaluate(r'(()=>{const rows=document.querySelectorAll("[data-mcp-tool]"),name=rows[0].querySelector("p");return rows.length===20&&getComputedStyle(name).fontSize==="13px"&&Array.from(rows[0].querySelectorAll("p")).some(p=>getComputedStyle(p).webkitLineClamp==="2"&&getComputedStyle(p).fontSize==="12px")})()'))
            tool_wheel_check("wheel over the tool list continues scrolling the dialog")
            checked("the tool list has no nested vertical scrollbar", evaluate(r'(()=>{const list=document.querySelector("[aria-label=\"MCP 工具目录\"]");return list.scrollHeight<=list.clientHeight+1})()'))
            if scroll_only:
                click("下一页工具")
                checked("pagination returns to the tool heading for reading and keyboard navigation", evaluate(r'(()=>{const heading=document.querySelector("section[aria-label=可用工具] h4"),main=document.querySelector("dialog main"),r=heading.getBoundingClientRect(),m=main.getBoundingClientRect();return document.activeElement===heading&&r.top>=m.top&&r.bottom<=m.bottom&&document.querySelector("[data-mcp-tool]").dataset.mcpTool==="extra_19"})()'))
                browser("set", "viewport", "390", "844")
                tool_wheel_check("wheel over tools also scrolls the dialog at 390px")
                click("选择工具并关联智能体")
                checked("the association control remains reachable by scrolling", evaluate(r'(()=>{const b=Array.from(document.querySelectorAll("section[aria-label=当前智能体关联] button")).find(b=>b.textContent.includes("选择工具")),r=b.getBoundingClientRect();return r.top>=0&&r.bottom<=innerHeight&&b.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2))})()'))
                checked("no browser runtime errors", not browser("errors").get("errors"))
                print(json.dumps({"passed":len(checks),"checks":checks,"evidence":"real browser wheel events and built static UI; deterministic MCP discovery fixture"}, ensure_ascii=False), flush=True)
                return
            click("查看工具 lookup 详情")
            checked("tool detail shows full untrusted descriptions as text", evaluate(r'(()=>{const p=document.querySelector("[role=tabpanel][id^=mcp-tool-body]");return p.innerText.includes("Full description ending.")&&!p.querySelector("img")})()'))
            browser("find", "role", "tab", "click", "--name", "参数", "--exact")
            checked("tool parameters show descriptions, types, required values and defaults", evaluate(r'(()=>{const p=document.querySelector("[role=tabpanel][id^=mcp-tool-body]");return ["报告名称或关键词","string","必填","默认值：0","[0,10,20]"].every(s=>p.innerText.includes(s))})()'))
            browser("screenshot", str(screenshots / "mcp-tools-desktop.png"))
            browser("find", "role", "tab", "click", "--name", "完整定义", "--exact")
            checked("full input and output schemas remain inspectable", evaluate(r'document.querySelector("[role=tabpanel][id^=mcp-tool-body]").innerText.includes("输出定义")'))
            click("查看工具 lookup 详情")
            click("下一页工具")
            click("下一页工具")
            checked("last page displays all remaining tools", evaluate(r'document.querySelectorAll("[data-mcp-tool]").length===13&&!!document.querySelector("[data-mcp-tool=extra_51]")'))
            browser("fill", '[aria-label="搜索 MCP 工具"]', "分页关键词")
            checked("search matches full descriptions on later pages", evaluate(r'document.querySelectorAll("[data-mcp-tool]").length===1&&!!document.querySelector("[data-mcp-tool=extra_51]")'))
            browser("check", '[aria-label="启用工具 extra_51"]')
            browser("select", '[aria-label="筛选 MCP 工具"]', "enabled")
            checked("filtered edits target the actual tool rather than its displayed index", evaluate(r'document.querySelectorAll("[data-mcp-tool]").length===1&&document.querySelector("[aria-label=\"启用工具 extra_51\"]").checked'))
            # This edit intentionally removes the row from the selected filter;
            # use click rather than a checkbox post-check on the removed node.
            browser("click", '[aria-label="启用工具 extra_51"]')
            browser("wait", "--text", "没有匹配的工具")
            click("显示全部工具")
            checked("clearing filters restores all tools without discarding selections", evaluate(r'document.querySelectorAll("[data-mcp-tool]").length===20&&!document.querySelector("[aria-label=\"启用工具 lookup\"]").checked'))
            browser("check", '[aria-label="启用工具 lookup"]')
            click("保存并关联当前智能体")
            browser("wait", "--text", "已为当前智能体配置")
            remote = next(value for value in http("/api/extensions")["assets"] if value["kind"] == "mcp" and value["config"]["transport"] == "streamable-http")
            catalog = http(f'/api/extensions/mcp/{remote["id"]}/catalog')
            links = http("/api/extensions/bots/default_assistant/bindings")
            checked("one explicit selection saves only selected tool and personal agent binding", remote["id"] in links["personal"] and next(tool for tool in catalog["catalog"]["tools"] if tool["name"] == "lookup")["policy"]["enabled"] and not next(tool for tool in catalog["catalog"]["tools"] if tool["name"] == "write")["policy"]["enabled"])
            checked("paging and filtering do not accidentally enable hidden tools", len(catalog["catalog"]["tools"]) == 53 and sum(bool(tool["policy"] and tool["policy"]["enabled"]) for tool in catalog["catalog"]["tools"]) == 1)
            http("/_fixture/connections", {"mode": "slow", "asset_id": remote["id"]})
            click("重新读取工具")
            wait_connection_count("started", 1)
            checked("slow connection keeps close, type navigation and other connections available", evaluate(r'!document.querySelector("button[aria-label=关闭我的扩展]").disabled&&!document.querySelector("#extension-tab-skill_package").disabled&&!Array.from(document.querySelectorAll("aside[aria-label=连接列表] button")).find(b=>b.innerText.includes("Weather Local")).disabled'))
            browser("find", "role", "button", "click", "--name", "Weather Local")
            browser("wait", "--text", "已添加，尚未连接")
            http("/_fixture/release-connection", {})
            wait_connection_count("finished", 1)
            checked("late catalog response cannot replace a different selected connection", evaluate(r'document.querySelector("dialog main h3").innerText==="Weather Local"&&!document.querySelector("[aria-label=\"启用工具 lookup\"]")') and http("/_fixture/connections")["started"] == 1)
            browser("find", "role", "button", "click", "--name", "Weather Remote")
            browser("wait", "--text", "已为当前智能体配置")
            http("/_fixture/connections", {"mode": "circuit", "asset_id": remote["id"]})
            click("重新读取工具")
            browser("wait", "--text", "请等待约 30 秒后重试")
            checked("circuit rejection keeps valid tools checked and editable with the retry delay visible", evaluate(r'(()=>{const tool=document.querySelector("[aria-label=\"启用工具 lookup\"]");return tool.checked&&!tool.matches(":disabled")&&!document.querySelector("dialog").innerText.includes("需要重新读取工具")})()') and http("/api/extensions/bots/default_assistant/bindings")["personal"] == links["personal"])
            browser("screenshot", str(screenshots / "mcp-circuit-preserves-tools.png"))
            http("/_fixture/connections", {"mode": "slow", "asset_id": remote["id"]})
            click("重新读取工具")
            wait_connection_count("started", 1)
            click("关闭我的扩展")
            checked("a slow connection can close immediately without waiting for its response", evaluate(r'!document.querySelector("dialog[open]")') and http("/_fixture/connections")["finished"] == 0)
            http("/_fixture/release-connection", {})
            wait_connection_count("finished", 1)
            http("/_fixture/connections", {"mode": "normal", "asset_id": remote["id"]})
            open_extensions()
            tab("MCP")
            browser("find", "role", "button", "click", "--name", "Weather Local")
            browser("wait", "--text", "已添加，尚未连接")
            local = next(value for value in http("/api/extensions")["assets"] if value["kind"] == "mcp" and value["name"] == "Weather Local")
            previous_bindings = http("/api/extensions/bots/default_assistant/bindings")["personal"]
            http("/_fixture/package-builds", {"enabled": True})
            http("/_fixture/connections", {"mode": "recovery", "asset_id": local["id"]})
            click("连接并读取工具")
            browser("wait", "--text", "系统正在按已审核的软件来源自动恢复")
            checked("missing approved runtime starts a durable repair while navigation remains available", any(value["kind"] == "template_repair" and value["state"] == "queued" for value in http("/api/extensions/mcp/installations")["items"]) and evaluate(r'!document.querySelector("button[aria-label=关闭我的扩展]").disabled&&!document.querySelector("#extension-tab-skill_package").disabled'))
            http("/_fixture/package-builds", {"complete": True})
            browser("wait", "--text", "已连接。选择需要的工具")
            repaired_local = next(value for value in http("/api/extensions")["assets"] if value["id"] == local["id"])
            checked("repair refreshes the same connection and automatically reads its tools", repaired_local["version"] > local["version"] and http("/_fixture/connections")["started"] == 2 and evaluate(r'document.querySelector("dialog main h3").innerText==="Weather Local"&&!!document.querySelector("[aria-label=\"启用工具 lookup\"]")'))
            checked("automatic runtime recovery grants no tools or new agent association", http("/api/extensions/bots/default_assistant/bindings")["personal"] == previous_bindings and not any(tool.get("policy", {}).get("enabled") for tool in http(f'/api/extensions/mcp/{local["id"]}/catalog')["catalog"]["tools"] if tool.get("policy")))
            browser("find", "role", "tab", "click", "--name", "连接设置", "--exact")
            click("管理此运行环境")
            checked("a template connection opens its actual image and command settings without changing the connection", evaluate(r'document.querySelector("[aria-label=启动模板镜像]").value==="sha256:"+"b".repeat(64)&&document.querySelector("[aria-label=启动模板命令]").value==="/app/weather"') and next(value for value in http("/api/extensions")["assets"] if value["id"] == local["id"])["version"] == repaired_local["version"])
            click("返回我的连接")
            http("/_fixture/package-builds", {"enabled": False})
            http("/_fixture/connections", {"mode": "normal", "asset_id": remote["id"]})
            browser("find", "role", "button", "click", "--name", "Weather Remote")
            browser("wait", "--text", "已为当前智能体配置")
            browser("find", "role", "tab", "click", "--name", "连接设置", "--exact")
            browser("wait", "--text", "已关联当前智能体")
            click("查看已关联工具")
            checked("connection settings expose association and return directly to the selected tools", evaluate(r'document.querySelector("#mcp-page-tools").getAttribute("aria-selected")==="true"&&document.querySelector("[aria-label=\"启用工具 lookup\"]").checked') and http("/_fixture/connections")["started"] == 0)
            browser("set", "viewport", "390", "844")
            browser("scrollintoview", 'section[aria-label="当前智能体关联"]')
            checked("compact tool list has no horizontal overflow at 390px and keeps association visible", evaluate(r'(()=>{const d=document.querySelector("dialog"),list=document.querySelector("[aria-label=\"MCP 工具目录\"]"),save=Array.from(d.querySelectorAll("button")).find(b=>b.innerText.includes("停止使用"));return d.scrollWidth<=d.clientWidth+1&&list.scrollWidth<=list.clientWidth+1&&list.getBoundingClientRect().right<=innerWidth&&save&&save.getBoundingClientRect().bottom<=innerHeight})()'))
            click("查看工具 lookup 详情")
            browser("find", "role", "tab", "click", "--name", "参数", "--exact")
            checked("expanded parameter details fit the narrow tool list", evaluate(r'(()=>{const list=document.querySelector("[aria-label=\"MCP 工具目录\"]");return list.scrollWidth<=list.clientWidth+1})()'))
            evaluate(r'document.documentElement.classList.add("dark");true')
            browser("wait", "--fn", r'document.querySelector("dialog").getAnimations({subtree:true}).every(animation=>animation.playState!=="running")')
            audit = browser("a11y", "--selector", "dialog", "--tags", "wcag2a,wcag2aa")
            checked("dark expanded tool details accessibility", audit["counts"]["violations"] == 0)
            browser("screenshot", str(screenshots / "mcp-tools-mobile-dark.png"))
            evaluate(r'document.documentElement.classList.remove("dark");true')
            browser("set", "viewport", "1280", "900")
            click("查看工具 lookup 详情")
            browser("wait", "--fn", r'document.querySelector("dialog").getAnimations({subtree:true}).every(animation=>animation.playState!=="running")')
            audit = browser("a11y", "--selector", "dialog", "--tags", "wcag2a,wcag2aa")
            checked("MCP setup accessibility", audit["counts"]["violations"] == 0)
            checked("daily MCP setup has no capacity or notification diagnostics", evaluate(r'!document.querySelector("dialog").innerText.includes("诊断与可选功能")&&!document.querySelector("[aria-label=工具调用容量]")&&!document.querySelector("[aria-label=\"MCP 变化监听\"]")'))
            browser("click", 'summary[aria-label="更多扩展操作"]')
            click("MCP 诊断")
            browser("wait", "--text", "选择要排查的个人连接")
            browser("find", "role", "button", "click", "--name", "Weather Remote")
            browser("wait", "--text", "此连接执行中的调用")
            checked("administrator diagnostics display invocation counts without starting a notification test or changing associations", evaluate(r'!!document.querySelector("[aria-label=工具调用容量]")&&!document.querySelector("[aria-label=\"MCP 变化监听\"]")&&!document.querySelector("[aria-label=当前智能体关联]")&&!document.querySelector("button[aria-label=删除个人扩展]")'))
            browser("click", 'summary[aria-label="变更通知测试"]')
            browser("wait", "--text", "启动监听")
            checked("notification controls appear only inside explicit administrator testing", http(f'/api/extensions/mcp/{remote["id"]}/observation')["watch"] is None)
            click("返回我的连接")
            checked("leaving diagnostics unmounts both diagnostic readers", evaluate(r'!document.querySelector("[aria-label=工具调用容量]")&&!document.querySelector("[aria-label=\"MCP 变化监听\"]")'))
            click("关闭我的扩展")
            history = http(f'/_fixture/completed-activity/{remote["id"]}', {})["activities"]
            checked("idle conversation never displays an activity area even with real completed SQLite records", bool(history) and all(value["state"] == "succeeded" for value in history) and evaluate(r'!document.querySelector("[aria-label=\"MCP 活动\"]")&&!document.querySelector("[aria-label=当前外部工具调用]")'))
            checked("idle conversation does not request the MCP activity endpoint", evaluate(r'!performance.getEntriesByType("resource").some(entry=>entry.name.includes("/api/extensions/activities"))'))
            open_extensions()
            search("MCP", "weather")
            click("准备运行环境")
            browser("wait", "--fn", r'!!document.querySelector("[aria-label=目录包关联]")')
            checked("administrator setup retains exact registry package identity", evaluate(r'document.querySelector("[aria-label=目录包关联]").innerText.includes("@org/weather-extra")&&!document.querySelector("select[aria-label=连接方式]")'))
            tab("技能包")
            click("放弃更改并继续")
            browser("wait", "--fn", r'!document.querySelector("[aria-label=目录包关联]")')
            click("关闭我的扩展")
            open_extensions()
            search("MCP", "weather")
            checked("reopen reads actual added state from SQLite", evaluate(r'Array.from(document.querySelectorAll("[data-market-result]")).filter(row=>row.innerText.includes("已添加")).length===2'))
            audit = browser("a11y", "--selector", "dialog", "--tags", "wcag2a,wcag2aa")
            checked("desktop discovery accessibility", audit["counts"]["violations"] == 0)
            browser("screenshot", str(screenshots / "mcp-discovery-desktop.png"))
            click("关闭我的扩展")
            browser("set", "viewport", "390", "844")
            browser("open", base + "/?discovery-mobile=1#agent")
            browser("wait", "--fn", r'!!document.querySelector("button[title=打开智能体列表]")')
            browser("wait", "--fn", r'document.querySelector("aside").getBoundingClientRect().right<=1')
            # Extensions lives in the conversation toolbar, outside the drawer.
            # Opening the drawer would correctly cover this toolbar with its
            # dismissal backdrop, so leave the drawer closed for this action.
            open_extensions()
            search("MCP", "weather")
            checked("390px results keep actions right with no horizontal overflow", row_actions_right() and evaluate(r'(()=>{const d=document.querySelector("dialog"),r=d.getBoundingClientRect();return r.left>=0&&r.right<=innerWidth+1&&d.scrollWidth<=innerWidth})()'))
            evaluate(r'document.documentElement.classList.add("dark");true')
            browser("wait", "--fn", r'document.querySelector("dialog").getAnimations({subtree:true}).every(animation=>animation.playState!=="running")')
            audit = browser("a11y", "--selector", "dialog", "--tags", "wcag2a,wcag2aa")
            checked("dark mobile discovery accessibility", audit["counts"]["violations"] == 0)
            browser("screenshot", str(screenshots / "mcp-discovery-mobile-dark.png"))
            browser("click", '[data-market-result="org.example/weather-remote@1.0.0"] button')
            browser("wait", "--text", "已为当前智能体配置")
            checked("390px MCP setup keeps its saved state without horizontal overflow", evaluate(r'(()=>{const d=document.querySelector("dialog");return d.scrollWidth<=innerWidth&&d.innerText.includes("已关联当前智能体")&&!d.innerText.includes("启动监听")})()'))
            audit = browser("a11y", "--selector", "dialog", "--tags", "wcag2a,wcag2aa")
            checked("dark mobile MCP setup accessibility", audit["counts"]["violations"] == 0)
            click("关闭我的扩展")
            http("/_fixture/package-builds", {"enabled": True})
            open_extensions()
            search("MCP", "weather")
            browser("click", '[data-market-result="org.example/weather-blocked@1.0.0"] button')
            browser("wait", "--text", "等待准备")
            intents = http("/api/extensions/mcp/installations")["items"]
            checked("standard npm market add queues a durable install without template setup", len([value for value in intents if value["kind"] == "install"]) == 1 and intents[0]["state"] == "queued" and intents[0]["asset_id"] is None)
            click("关闭我的扩展")
            open_extensions()
            tab("MCP")
            browser("wait", "--text", "等待准备")
            checked("closing and reopening restores pending preparation without cancelling it", http("/api/extensions/mcp/installations")["items"][0]["state"] == "queued")
            checked("390px preparation controls fit without horizontal overflow", evaluate(r'(()=>{const d=document.querySelector("dialog");return d.scrollWidth<=d.clientWidth+1&&!!document.querySelector("[aria-label=\"Weather Not Prepared 安装状态\"]")})()'))
            click("取消添加")
            browser("wait", "--fn", r'!Array.from(document.querySelectorAll("dialog button")).some(b=>b.innerText==="取消添加")')
            checked("cancel is persisted for this installation rather than stopping only browser polling", http("/api/extensions/mcp/installations")["items"][0]["state"] == "cancelled")
            search("MCP", "weather")
            browser("click", '[data-market-result="org.example/weather-blocked@1.0.0"] button')
            browser("wait", "--text", "等待准备")
            http("/_fixture/package-builds", {"complete": True})
            browser("wait", "--fn", r'document.querySelector("[data-market-result=\"org.example/weather-blocked@1.0.0\"]").innerText.includes("已添加")')
            completed = http("/api/extensions/mcp/installations")["items"][0]
            checked("prepared package becomes a personal connection without granting tools or agent access", completed["state"] == "installed" and completed["asset_id"] not in http("/api/extensions/bots/default_assistant/bindings")["personal"])
            browser("click", '[data-market-result="org.example/weather-blocked@1.0.0"] button')
            browser("wait", "--text", "已添加，尚未连接")
            checked("prepared connection has the normal connect and select tools flow", evaluate(r'Array.from(document.querySelectorAll("dialog button")).some(b=>b.innerText==="连接并读取工具")&&!document.querySelector("dialog").innerText.includes("启动监听")'))
            click("关闭我的扩展")
            open_extensions()
            tab("MCP")
            browser("find", "text", "从 npm / PyPI 包添加", "click", "--exact")
            browser("wait", "--fn", r'document.querySelector("[aria-label=\"MCP 包名\"]").closest("details").open')
            browser("fill", '[aria-label="MCP 包名"]', "@org/direct-example")
            browser("fill", '[aria-label="MCP 包版本"]', "^2.0.0")
            browser("wait", "--text", "包表单有未添加的信息")
            before_draft = len(http("/api/extensions/mcp/installations")["items"])
            click("关闭我的扩展")
            browser("wait", "--text", "放弃未保存的更改？")
            checked("unsubmitted package close opens a focused leave confirmation without submitting", evaluate(r'document.activeElement.innerText==="取消"&&document.querySelector("[aria-label=\"MCP 包名\"]").value==="@org/direct-example"') and len(http("/api/extensions/mcp/installations")["items"]) == before_draft)
            click("取消")
            checked("cancelling close preserves package name and version", evaluate(r'document.querySelector("[aria-label=\"MCP 包名\"]").value==="@org/direct-example"&&document.querySelector("[aria-label=\"MCP 包版本\"]").value==="^2.0.0"&&!Array.from(document.querySelectorAll("dialog[open]")).some(dialog=>dialog.querySelector("h2")?.textContent.trim()==="放弃未保存的更改？")'))
            tab("技能包")
            browser("wait", "--text", "放弃未保存的更改？")
            click("取消")
            checked("cancelling a type switch preserves the active MCP package draft", evaluate(r'document.querySelector("#extension-tab-mcp").getAttribute("aria-selected")==="true"&&document.querySelector("[aria-label=\"MCP 包名\"]").value==="@org/direct-example"'))
            tab("技能包")
            click("放弃更改并继续")
            browser("wait", "--fn", r'document.querySelector("#extension-tab-skill_package").getAttribute("aria-selected")==="true"')
            tab("MCP")
            browser("wait", "--fn", r'!!document.querySelector("[aria-label=\"MCP 包名\"]")')
            checked("confirmed type switch discards only the unsubmitted package draft", evaluate(r'document.querySelector("[aria-label=\"MCP 包名\"]").value===""') and len(http("/api/extensions/mcp/installations")["items"]) == before_draft)
            browser("find", "text", "从 npm / PyPI 包添加", "click", "--exact")
            browser("wait", "--fn", r'document.querySelector("[aria-label=\"MCP 包名\"]").closest("details").open')
            browser("fill", '[aria-label="MCP 包名"]', "@org/direct-example")
            browser("fill", '[aria-label="MCP 包版本"]', "^2.0.0")
            package_add_buttons = r'Array.from(document.querySelector("section[aria-label=\"从包添加 MCP\"]").querySelectorAll("button")).filter(button=>button.textContent.trim()==="添加")'
            browser("wait", "--fn", f'(()=>{{const buttons={package_add_buttons};return buttons.length===1&&!buttons[0].disabled}})()')
            evaluate(f'(()=>{{const [button]={package_add_buttons};button.scrollIntoView({{block:"center",inline:"nearest"}});return true}})()')
            # Normal pointer interaction must still fail if the footer covers
            # the button after scrolling; do not bypass a real layout defect.
            browser("wait", "--fn", f'(()=>{{const [button]={package_add_buttons};if(!button||button.disabled)return false;const r=button.getBoundingClientRect();return r.width>0&&r.height>0&&r.left>=0&&r.right<=innerWidth&&r.top>=0&&r.bottom<=innerHeight&&button.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2))}})()')
            click("添加")
            browser("wait", "--text", "等待准备")
            latest = http("/api/extensions/mcp/installations")["items"][0]
            checked("structured npm form submits a separate durable installation", latest["name"] == "@org/direct-example" and latest["state"] == "queued")
            checked("390px package form and pending list fit without overflow", evaluate(r'(()=>{const d=document.querySelector("dialog"),p=document.querySelector("section[aria-label=\"从包添加 MCP\"]");return d.scrollWidth<=d.clientWidth+1&&p.scrollWidth<=p.clientWidth+1})()'))
            audit = browser("a11y", "--selector", "dialog", "--tags", "wcag2a,wcag2aa")
            checked("package preparation form accessibility", audit["counts"]["violations"] == 0)
            click("关闭我的扩展")
            checked("successful package submission clears the leave confirmation marker", evaluate(r'!document.querySelector("dialog[open]")'))
            open_extensions()
            search("MCP", "weather")
            browser("click", '[data-market-result="org.example/weather-remote@1.0.0"] button')
            browser("wait", "--fn", r'!!document.querySelector("#mcp-page-connection")&&!document.querySelector("#extension-tab-mcp").disabled')
            browser("click", "#mcp-page-connection")
            browser("wait", "--fn", r'document.querySelector("#mcp-page-connection").getAttribute("aria-selected")==="true"')
            browser("select", '[aria-label="认证方式"]', "bearer")
            browser("wait", "--fn", r'!!document.querySelector("[aria-label=token]")&&!document.querySelector("[aria-label=token]").disabled')
            browser("fill", 'input[placeholder="https://service.example/mcp"]', "https://weather.example/updated")
            browser("fill", '[aria-label="token"]', "browser-fixture-token")
            http("/_fixture/save-behavior", {"fail_credentials": True})
            click("保存并连接")
            browser("wait", "--text", "连接配置已保存；凭据保存失败")
            failed_save = http("/_fixture/saves")
            saved_remote = next(value for value in http("/api/extensions")["assets"] if value["id"] == remote["id"])
            checked("credential failure preserves the acknowledged real connection and pending secret draft", failed_save["definition_calls"] == 1 and failed_save["credential_calls"] == 1 and saved_remote["config"]["url"] == "https://weather.example/updated" and not saved_remote["credentials"].get("token", {}).get("configured") and evaluate(r'document.querySelector("[aria-label=token]").value.length>0'))
            browser("find", "role", "tab", "click", "--name", "连接设置", "--exact")
            click("保存并连接")
            browser("wait", "--fn", r'!Array.from(document.querySelectorAll("dialog button")).some(b=>b.innerText==="中断等待")&&document.querySelector("[aria-label=token]").value===""&&!document.querySelector("dialog").innerText.includes("凭据保存失败")')
            retried_save = http("/_fixture/saves")
            saved_remote = next(value for value in http("/api/extensions")["assets"] if value["id"] == remote["id"])
            checked("retry writes only unfinished credentials without repeating the real definition PUT", retried_save["definition_calls"] == 1 and retried_save["credential_calls"] == 2 and saved_remote["credentials"].get("token", {}).get("configured") and evaluate(r'document.querySelector("[aria-label=token]").value===""'))
            browser("find", "role", "tab", "click", "--name", "连接设置", "--exact")
            browser("fill", 'input[placeholder="https://service.example/mcp"]', "https://weather.example/interrupted")
            browser("fill", '[aria-label="token"]', "browser-fixture-pending-token")
            http("/_fixture/save-behavior", {"hold_definition": True})
            click("保存并连接")
            deadline = time.monotonic() + 5
            while not http("/_fixture/saves")["definition_completed"] and time.monotonic() < deadline:
                time.sleep(0.05)
            checked("interruption fixture holds a response only after the real definition committed", http("/_fixture/saves")["definition_completed"])
            click("中断等待")
            browser("wait", "--text", "请求已中断")
            http("/_fixture/release-save", {})
            deadline = time.monotonic() + 5
            while not http("/_fixture/saves")["response_released"] and time.monotonic() < deadline:
                time.sleep(0.05)
            interrupted_save = http("/_fixture/saves")
            checked("interrupting a committed definition response sends no subsequent credential write", interrupted_save["response_released"] and interrupted_save["definition_calls"] == 1 and interrupted_save["credential_calls"] == 0 and evaluate(r'document.querySelector("[aria-label=token]").value.length>0&&document.querySelector("dialog").innerText.includes("请求已中断")'))
            click("关闭我的扩展")
            click("放弃更改并继续")
            http("/_fixture/save-behavior", {})
            open_extensions()
            tab("MCP")
            browser("click", 'details[aria-label="导入 MCP 配置"] > summary')
            imported_document = {"mcpServers": {
                "Imported Remote": {"url": "https://imported.example/mcp"},
                "Imported Package": {"command": "npx", "args": ["-y", "example@1.0.0", "--timezone", "UTC"], "env": {"API_KEY": "browser-fixture-import-value"}},
                "Unsupported Shell": {"command": "sh", "args": ["-c", "unsupported"]},
            }}
            browser("fill", '[aria-label="待导入 MCP 配置 JSON"]', json.dumps(imported_document))
            click("预览配置")
            browser("wait", "--text", "目前可转换 npx 和 uvx")
            checked("mixed JSON import previews remote and package entries while preserving unsupported source", evaluate(r'!!document.querySelector("button[aria-label=\"导入 Imported Remote\"]")&&!!document.querySelector("button[aria-label=\"导入 Imported Package\"]")&&!document.querySelector("button[aria-label=\"导入 Unsupported Shell\"]")&&document.querySelector("[aria-label=\"待导入 MCP 配置 JSON\"]").value.includes("Unsupported Shell")'))
            click("导入 Imported Remote")
            browser("wait", "--text", "管理 Imported Remote")
            click("导入 Imported Package")
            browser("wait", "--fn", r'!!document.querySelector("details[aria-label=\"导入 MCP 配置\"] [aria-label=\"Imported Package 安装状态\"]")')
            imported_intent = next(value for value in http("/api/extensions/mcp/installations")["items"] if value["name"] == "Imported Package")
            checked("package JSON becomes a durable installation without exposing values or granting access", imported_intent["state"] == "queued" and imported_intent["asset_id"] is None and "browser-fixture-import-value" not in json.dumps(imported_intent))
            http("/_fixture/package-builds", {"complete": True})
            imported_asset = next(value for value in http("/api/extensions")["assets"] if value["name"] == "Imported Package")
            browser("wait", "--fn", r'Array.from(document.querySelectorAll("select[aria-label=\"已保存的扩展\"] option")).some(option=>option.textContent.includes("Imported Package"))')
            browser("select", '[aria-label="已保存的扩展"]', imported_asset["id"])
            browser("wait", "--text", "放弃未保存的更改？")
            checked("leaving unsupported import entries requires explicit draft discard", evaluate(r'document.querySelector("[aria-label=\"待导入 MCP 配置 JSON\"]").value.includes("Unsupported Shell")'))
            click("放弃更改并继续")
            browser("wait", "--text", "已添加，尚未连接")
            checked("imported credentials are configured on the created connection without automatic association", imported_asset["credentials"].get("env.API_KEY", {}).get("configured") and imported_asset["id"] not in http("/api/extensions/bots/default_assistant/bindings")["personal"])
            click("连接并读取工具")
            browser("wait", "--text", "已连接。选择需要的工具")
            browser("check", '[aria-label="启用工具 lookup"]')
            click("保存并关联当前智能体")
            browser("wait", "--text", "当前智能体工具范围")
            browser("wait", "--fn", r'!!document.querySelector("[aria-label=\"只使用为当前智能体选择的工具\"]")')
            browser("scrollintoview", '[aria-label="只使用为当前智能体选择的工具"]')
            browser("check", '[aria-label="只使用为当前智能体选择的工具"]')
            browser("uncheck", '[aria-label="当前智能体使用 lookup"]')
            click("保存当前智能体工具范围")
            browser("wait", "--fn", r'Array.from(document.querySelectorAll("button")).some(button=>button.textContent.trim()==="保存当前智能体工具范围"&&button.disabled)')
            scope_path = f'/api/extensions/bots/default_assistant/mcp/{imported_asset["id"]}/tools'
            scope_value = http(scope_path)
            imported_catalog = http(f'/api/extensions/mcp/{imported_asset["id"]}/catalog')
            checked("agent-only empty selection leaves the shared connection tool permit intact", scope_value["mode"] == "selected" and not scope_value["effective"] and next(tool for tool in imported_catalog["catalog"]["tools"] if tool["name"] == "lookup")["policy"]["enabled"])
            browser("find", "role", "tab", "click", "--name", "连接设置", "--exact")
            browser("wait", "--fn", r'!!document.querySelector("[aria-label=\"运行版本包版本\"]")')
            checked("existing runtime editor prefills the original package args and environment names", evaluate(r'document.querySelector("[aria-label=\"运行版本包版本\"]").value==="1.0.0"&&document.querySelector("[aria-label=\"运行版本启动参数\"]").value===JSON.stringify(["--timezone","UTC"])&&document.querySelector("[aria-label=\"运行版本环境变量名称\"]").value==="API_KEY"'))
            browser("fill", '[aria-label="运行版本包版本"]', "2.0.0")
            browser("fill", '[aria-label="运行版本环境变量名称"]', "API_KEY, NEW_KEY")
            checked("runtime draft keeps its own controls editable while protecting connection and tool drafts", evaluate(r'!document.querySelector("[aria-label=\"运行版本包版本\"]").disabled&&document.querySelector("[aria-label=\"连接方式\"]").disabled&&document.querySelector("[aria-label=\"启用工具 lookup\"]").disabled'))
            click("准备候选版本")
            browser("wait", "--fn", r'!!document.querySelector("section[aria-label=\"MCP 运行版本管理\"] [aria-label=\"Imported Package 安装状态\"]")')
            before_switch = next(value for value in http("/api/extensions")["assets"] if value["id"] == imported_asset["id"])
            http("/_fixture/package-builds", {"complete": True})
            browser("wait", "--text", "（候选版本）")
            checked("candidate completion does not switch the live connection or create another asset", next(value for value in http("/api/extensions")["assets"] if value["id"] == imported_asset["id"])["version"] == before_switch["version"] and len([value for value in http("/api/extensions")["assets"] if value["name"] == "Imported Package"]) == 1)
            checked("candidate with new environment names cannot validate until the missing input is supplied", evaluate(r'Array.from(document.querySelectorAll("button")).some(button=>button.textContent.trim()==="验证连接与工具"&&button.disabled)'))
            browser("fill", '[aria-label="候选版本变量 NEW_KEY"]', "browser-fixture-new-value")
            click("保存新增变量")
            browser("wait", "--fn", r'document.querySelector("[aria-label=\"候选版本变量 NEW_KEY\"]")?.value===""&&Array.from(document.querySelectorAll("button")).some(button=>button.textContent.trim()==="验证连接与工具"&&!button.disabled)')
            with_new_credentials = next(value for value in http("/api/extensions")["assets"] if value["id"] == imported_asset["id"])
            checked("saving candidate-only credentials preserves the live versions and existing credential metadata", with_new_credentials["version"] == before_switch["version"] and with_new_credentials["credential_version"] == before_switch["credential_version"] and with_new_credentials["credentials"].get("env.API_KEY") == before_switch["credentials"].get("env.API_KEY") and with_new_credentials["credentials"].get("env.NEW_KEY", {}).get("configured"))
            click("验证连接与工具")
            browser("wait", "--text", "验证通过")
            click("使用此版本")
            checked("validated runtime switch still requires explicit confirmation", next(value for value in http("/api/extensions")["assets"] if value["id"] == imported_asset["id"])["version"] == before_switch["version"])
            click("确认切换运行版本")
            browser("wait", "--fn", r'document.querySelector("[aria-label=\"运行版本包版本\"]")?.value==="2.0.0"')
            switched = next(value for value in http("/api/extensions")["assets"] if value["id"] == imported_asset["id"])
            checked("runtime switch preserves connection identity credentials bindings and agent scope", switched["version"] == before_switch["version"] + 1 and switched["credentials"].get("env.API_KEY", {}).get("configured") and imported_asset["id"] in http("/api/extensions/bots/default_assistant/bindings")["personal"] and http(scope_path)["mode"] == "selected")
            browser("find", "role", "tab", "click", "--name", "连接设置", "--exact")
            click("验证连接与工具")
            browser("wait", "--text", "验证通过")
            click("使用此版本")
            click("确认切换运行版本")
            browser("wait", "--fn", r'document.querySelector("[aria-label=\"运行版本包版本\"]")?.value==="1.0.0"')
            checked("retained original runtime can be validated and explicitly restored", next(value for value in http("/api/extensions")["assets"] if value["id"] == imported_asset["id"])["config"]["build_artifact_id"] == before_switch["config"]["build_artifact_id"])
            browser("find", "role", "tab", "click", "--name", "连接设置", "--exact")
            audit = browser("a11y", "--selector", "dialog", "--tags", "wcag2a,wcag2aa")
            checked("390px runtime management fits and passes executed accessibility rules", audit["counts"]["violations"] == 0 and evaluate(r'document.querySelector("dialog").scrollWidth<=document.querySelector("dialog").clientWidth+1'))
            checked("no browser runtime errors", not browser("errors").get("errors"))
            print(json.dumps({"passed": len(checks), "checks": checks, "screenshots": str(screenshots), "a11y_incomplete": audit["counts"]["incomplete"], "evidence": "fixture directory and MCP discovery; actual HTTP/SQLite/browser/setup; no real MCP tool execution or external package installation"}, ensure_ascii=False), flush=True)
        except Exception:
            print(json.dumps({"accessibility": locals().get("audit"), "save_requests": http("/_fixture/saves"), "browser_snapshot": browser("snapshot", "-i"), "viewport": evaluate(r'({width:innerWidth,height:innerHeight,aside:document.querySelector("aside")?.getBoundingClientRect().toJSON()})')}, ensure_ascii=False), flush=True)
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
    root = Path(__file__).resolve().parents[1]
    if len(sys.argv) == 3 and sys.argv[1] == "--fixture-server":
        fixture_server(int(sys.argv[2]))
    elif sys.argv[1:2] == ["--isolated-child"]:
        isolated_main(root, scroll_only="--scroll-only" in sys.argv[2:])
    else:
        raise SystemExit(subprocess.call([sys.executable, str(root / "scripts/run_isolated_checks.py"), sys.executable,
            "scripts/verify_extension_discovery_ui.py", "--isolated-child", *sys.argv[1:]], cwd=root))
