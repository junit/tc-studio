"""Exercise both skill forms in a browser against disposable HTTP/SQLite data.

Market responses are fixtures. Python argument execution is real; no cloud API,
external model, Docker installation or production data is used.
"""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from urllib.request import Request, urlopen


def isolated_main():
    root = Path(__file__).resolve().parents[1]
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    session = "skill-forms-acceptance-" + str(port)
    prefix = ["rtk", "proxy"] if shutil.which("rtk") else []
    checks = []

    def browser(*args):
        if args[0] in {"find", "click", "fill", "select", "check"}:
            browser("snapshot", "-i")
        result = subprocess.run([*prefix, "agent-browser", "--session", session, "--json", *args],
                                capture_output=True, text=True, timeout=40)
        value = json.loads(result.stdout)
        if result.returncode or not value.get("success"):
            raise AssertionError({"arguments": args, "result": value, "stderr": result.stderr})
        return value.get("data", {})

    def click(name):
        refs = browser("snapshot", "-i")["refs"]
        matches = [key for key, item in refs.items() if item["role"] == "button" and item["name"] == name]
        if len(matches) != 1:
            raise AssertionError({"button": name, "matches": matches})
        browser("scrollintoview", "@" + matches[0])
        browser("click", "@" + matches[0])

    def fill(label, value):
        if label in {"入参契约 JSON", "Python 脚本", "直接调试参数 JSON", "SKILL.md 内容"}:
            refs = browser("snapshot", "-i")["refs"]
            ref = next(key for key, item in refs.items() if item["role"] == "textbox" and item["name"] == label)
            browser("scrollintoview", "@" + ref)
            browser("focus", "@" + ref)
            browser("press", "Meta+a" if sys.platform == "darwin" else "Control+a")
            browser("keyboard", "inserttext", value)
        else:
            browser("find", "label", label, "fill", value)

    def http(path):
        with urlopen(base + path, timeout=10) as response:
            return json.load(response)

    def check(label, condition):
        if not condition:
            raise AssertionError(label)
        checks.append(label)
        print(json.dumps({"passed": label}, ensure_ascii=False), flush=True)

    with tempfile.TemporaryFile(mode="w+") as output:
        server = subprocess.Popen([sys.executable, "scripts/verify_extension_discovery_ui.py", "--fixture-server", str(port)],
                                  cwd=root, stdout=output, stderr=output)
        try:
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                try:
                    http("/api/extensions")
                    break
                except Exception:
                    if server.poll() is not None:
                        output.seek(0)
                        raise RuntimeError(output.read())
                    time.sleep(0.1)
            browser("open", base + "/#agent")
            browser("wait", "--text", "我的扩展")
            browser("snapshot", "-i")
            click("设置")
            browser("wait", "--fn", 'Array.from(document.querySelectorAll("button")).some(e => e.textContent.trim()==="技能 (0)" && e.getBoundingClientRect().right<=innerWidth)')
            click("技能 (0)")
            browser("wait", "--text", "已关联技能包")
            check("drawer distinguishes script skills and bound packages", True)
            click("新建脚本技能")
            fill("脚本英文标识", "acceptance_calc")
            fill("功能描述", "参数回显")
            click("保存脚本技能")
            browser("wait", "--text", "技能 (1)")
            first = http("/api/agent/bots/default_assistant/script-skills/acceptance_calc")["skill"]
            check("creating through CodeEditor persists revision one", first["revision"] == 1 and "return kwargs" in first["code"])
            click("编辑")
            browser("wait", "--text", "编辑脚本技能")
            browser("wait", "--fn", '!document.querySelector("[aria-label=\\"Python 脚本\\"]").closest("dialog").querySelector(".cm-content").hasAttribute("aria-readonly")')
            browser("select", "select", "json-schema-2020-12")
            contract = {"type": "object", "required": ["value"], "properties": {"value": {"type": "integer"}}, "additionalProperties": False}
            fill("入参契约 JSON", json.dumps(contract))
            fill("Python 脚本", "def execute(value):\n    return value * 2\n")
            click("保存脚本技能")
            browser("wait", "--fn", '!document.querySelector("dialog[aria-label=\\"编辑脚本技能\\"]")')
            changed = http("/api/agent/bots/default_assistant/script-skills/acceptance_calc")["skill"]
            check("editing persists JSON Schema and publishes revision two", changed["revision"] == 2 and changed["schema_format"] == "json-schema-2020-12" and "value * 2" in changed["code"])
            click("源码")
            browser("wait", "--text", "直接参数调试")
            browser("find", "text", "直接参数调试", "click")
            fill("直接调试参数 JSON", '{"value":7}')
            click("执行参数调试")
            browser("wait", "--text", '"result": 14')
            check("direct parameters execute the actual isolated Python worker", True)
            browser("select", '[aria-label="脚本历史版本"]', "1")
            browser("wait", "--fn", 'document.querySelector("[aria-label=\\"版本 1 完整源码\\"]")?.textContent.includes("return kwargs")')
            check("selecting history shows that revision's complete source", True)
            click("回滚到此版本")
            click("确认回滚")
            browser("wait", "--fn", '!document.querySelector("[aria-label=\\"脚本历史版本\\"]")')
            rolled = http("/api/agent/bots/default_assistant/script-skills/acceptance_calc")["skill"]
            check("rollback appends a version without overwriting history", rolled["revision"] == 3 and rolled["code"] == first["code"])
            click("源码")
            browser("wait", "--text", "历史版本")
            browser("select", '[aria-label="脚本历史版本"]', "2")
            click("归档此历史版本")
            click("归档版本")
            browser("wait", "--fn", '!document.querySelector("[aria-label=\\"脚本历史版本\\"]")')
            check("script archive removes only the selected historical version", len(http("/api/agent/bots/default_assistant/script-skills/acceptance_calc/versions")["versions"]) == 2)
            click("生成技能包草稿")
            browser("wait", "--text", "草稿包含")
            check("conversion opens a package draft without persisting or installing", not any(a["name"] == "acceptance-calc" for a in http("/api/extensions")["assets"]))
            click("保存技能包")
            browser("wait", "--text", "技能已创建")
            asset = next(a for a in http("/api/extensions")["assets"] if a["name"] == "acceptance-calc")
            check("package draft retains the Python file and requires installation", not asset["install"])
            click("安装此版本")
            browser("wait", "--text", "已安装所选版本")
            click("关联到当前智能体")
            browser("wait", "--text", "已关联当前智能体")
            click("关闭")
            browser("wait", "--text", "acceptance-calc")
            browser("find", "role", "button", "click", "--name", "acceptance-calc")
            browser("wait", "--text", "编辑 SKILL.md")
            check("bound package jump opens the exact package and correct tab", browser("eval", 'document.querySelector("#extension-tab-skill_package")?.getAttribute("aria-selected")==="true"').get("result"))
            click("编辑 SKILL.md")
            browser("wait", "--text", "保留当前包的所有其他文件")
            versions = http(f"/api/extensions/skill-packages/{asset['id']}/versions")["versions"]
            text = http(f"/api/extensions/skill-packages/{asset['id']}/versions/{versions[0]['id']}/resources?path=SKILL.md")["text"]
            fill("SKILL.md 内容", text + "\n在线编辑验证。\n")
            click("发布新版本")
            browser("wait", "--text", "技能已创建")
            updated = http(f"/api/extensions/skill-packages/{asset['id']}/versions")["versions"]
            check("online Markdown edit preserves the package Python file", len(updated) == 2 and updated[0]["manifest"]["files"]["scripts/acceptance_calc.py"] == updated[1]["manifest"]["files"]["scripts/acceptance_calc.py"])
            click("切换安装到此版本")
            browser("wait", "--text", "已安装所选版本")
            browser("select", '[aria-label="查看技能版本"]', updated[1]["id"])
            click("归档此历史版本")
            click("归档版本")
            browser("wait", "--text", "历史版本已归档")
            check("bound package history can be archived after install moves", len(http(f"/api/extensions/skill-packages/{asset['id']}/versions")["versions"]) == 1)
            click("发布共享副本")
            browser("click", "dialog[open]:last-of-type button:last-child")
            browser("wait", "--text", "共享副本已发布")
            click("设为智能体公共模板")
            browser("wait", "--text", "从智能体公共配置移除")
            check("administrator shared-copy publication connects to public templates", bool(http("/api/extensions/bots/default_assistant/bindings")["templates"]))
            click("发现技能包")
            fill("扩展搜索词", "pdf")
            click("搜索")
            browser("wait", "--text", "acme/doc-tools")
            click("预览 pdf")
            browser("wait", "--text", "确认导入并安装")
            check("market preview shows full fixed instructions before creating an asset", not any(a["name"] == "pdf" for a in http("/api/extensions")["assets"]))
            click("确认导入并安装")
            browser("wait", "--fn", 'document.querySelector(\'[data-market-result="acme/doc-tools/pdf"]\')?.textContent.includes("已安装")')
            check("confirmed market import installs the reviewed package", next(a for a in http("/api/extensions")["assets"] if a["name"] == "pdf")["install"]["enabled"])
            click("关闭")
            browser("set", "viewport", "390", "844")
            check("drawer remains within the narrow viewport", browser("eval", "document.documentElement.scrollWidth<=innerWidth+1").get("result"))
            click("删除技能")
            click("取消")
            check("cancelling deletion keeps the script", len(http("/api/agent/bots/default_assistant/script-skills")["script_skills"]) == 1)
            click("删除技能")
            click("删除脚本技能")
            browser("wait", "--text", "技能 (0)")
            check("confirmed script deletion refreshes the drawer count", not http("/api/agent/bots/default_assistant/script-skills")["script_skills"])
            errors = browser("errors").get("errors")
            print(json.dumps({"browser_errors": errors}, ensure_ascii=False), flush=True)
            check("browser reported no runtime errors", not errors)
            print(json.dumps({"passed": len(checks), "checks": checks, "boundary": "isolated browser + HTTP + SQLite + Python worker; fixture marketplace; no external cloud/model/Docker"}, ensure_ascii=False), flush=True)
        except Exception:
            print(json.dumps({"snapshot": browser("snapshot", "-i")}, ensure_ascii=False), flush=True)
            output.seek(0)
            print(output.read()[-5000:], flush=True)
            raise
        finally:
            try:
                browser("close")
            finally:
                server.terminate()
                try: server.wait(5)
                except subprocess.TimeoutExpired: server.kill(); server.wait(5)


if __name__ == "__main__":
    if sys.argv[1:] == ["--isolated-child"]:
        isolated_main()
    else:
        root = Path(__file__).resolve().parents[1]
        raise SystemExit(subprocess.call([sys.executable, "scripts/run_isolated_checks.py", sys.executable,
                                         "scripts/verify_skill_forms_ui.py", "--isolated-child"], cwd=root))
