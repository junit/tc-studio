"""Trusted pip broker running entirely in a network=none container."""

import base64
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import importlib.metadata
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import zipfile
from email.parser import BytesParser

ROOT = Path("/opt/tc-mcp/work")
CONFIG = json.loads(Path("/opt/tc-mcp/config.json").read_text())


def send(value):
    print(json.dumps(value, separators=(",", ":")), flush=True)


class Broker(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        if len(self.path) > 8192:
            self.send_error(400)
            return
        send({"type": "fetch", "id": 1, "path": self.path})
        while True:
            line = sys.stdin.buffer.readline(1024 * 1024)
            if not line:
                raise RuntimeError("Broker closed")
            value = json.loads(line)
            if value["type"] == "headers":
                self.send_response(value["status"])
                for key, content in value["headers"].items():
                    self.send_header(key, content)
                self.end_headers()
            elif value["type"] == "chunk":
                self.wfile.write(base64.b64decode(value["data"]))
            elif value["type"] == "end":
                return


def pip(args):
    process = subprocess.Popen(
        [
            sys.executable,
            "-I",
            "-m",
            "pip",
            "--isolated",
            "--disable-pip-version-check",
            *args,
        ],
        env={
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": "/tmp",
            "PIP_CONFIG_FILE": "/dev/null",
        },
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    tail = b""
    while chunk := process.stderr.read(4096):
        tail = (tail + chunk)[-8192:]
    if process.wait() != 0:
        raise RuntimeError(tail.decode("utf-8", errors="replace"))


def main():
    ROOT.mkdir(parents=True, exist_ok=True)
    wheels = ROOT / "wheels"
    wheels.mkdir()
    server = HTTPServer(("127.0.0.1", 8123), Broker)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        version = CONFIG["version"]
        requirement = CONFIG["identifier"] + (
            ""
            if version == "latest"
            else version
            if version.startswith(("=", ">", "<", "~", "!"))
            else "==" + version
        )
        send({"type": "phase", "state": "resolving"})
        locked = CONFIG.get("locked")
        requirements = ROOT / "requirements.lock"
        if locked:
            requirements.write_text(
                "".join(
                    f"{item['name']}=={item['version']} --hash=sha256:{item['sha256']}\n"
                    for item in locked
                )
            )
        pip(
            [
                "download",
                "--only-binary=:all:",
                "--no-cache-dir",
                "--index-url",
                "http://127.0.0.1:8123/simple/",
                "--dest",
                str(wheels),
                *(
                    ["--require-hashes", "--no-deps", "-r", str(requirements)]
                    if locked
                    else [requirement]
                ),
            ]
        )
        lock = []
        for wheel in sorted(wheels.glob("*.whl")):
            with zipfile.ZipFile(wheel) as archive:
                metadata = [
                    name
                    for name in archive.namelist()
                    if name.endswith(".dist-info/METADATA")
                ]
                if len(metadata) != 1:
                    raise RuntimeError("Invalid wheel")
                value = BytesParser().parsebytes(archive.read(metadata[0]))
            name, fixed = value["Name"], value["Version"]
            if not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9._-]*", name
            ) or not re.fullmatch(r"[A-Za-z0-9.+!-]+", fixed):
                raise RuntimeError("Invalid distribution")
            lock.append(
                {
                    "name": name,
                    "version": fixed,
                    "file": wheel.name,
                    "sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
                }
            )
        if not lock or len(lock) > 256:
            raise RuntimeError("Too many dependencies")
        requirements.write_text(
            "".join(
                f"{item['name']}=={item['version']} --hash=sha256:{item['sha256']}\n"
                for item in lock
            )
        )
        send({"type": "lock", "lock": lock})
        send({"type": "phase", "state": "installing"})
        pip(
            [
                "install",
                "--no-index",
                "--no-deps",
                "--no-compile",
                "--no-cache-dir",
                "--only-binary=:all:",
                "--require-hashes",
                "--find-links",
                str(wheels),
                "--target",
                str(ROOT / "site"),
                "-r",
                str(requirements),
            ]
        )
        normalize = lambda value: re.sub(r"[-_.]+", "-", value).lower()
        distributions = [
            item
            for item in importlib.metadata.distributions(path=[str(ROOT / "site")])
            if normalize(item.metadata["Name"]) == CONFIG["identifier"]
        ]
        if len(distributions) != 1:
            raise RuntimeError("Missing package")
        distribution = distributions[0]
        entries = {
            entry.name: entry.value
            for entry in distribution.entry_points
            if entry.group == "console_scripts"
        }
        chosen = CONFIG["entrypoint"] or (
            next(iter(entries))
            if len(entries) == 1
            else CONFIG["identifier"]
            if CONFIG["identifier"] in entries
            else ""
        )
        if not chosen or chosen not in entries:
            send(
                {"type": "failure", "code": "entrypoint", "entries": list(entries)[:16]}
            )
            return 1
        target = entries[chosen]
        if not re.fullmatch(
            r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*:[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", target
        ):
            raise RuntimeError("Invalid entry point")
        # No imports from the downloaded distribution occur during the build.
        launcher = ROOT / "launch.py"
        launcher.write_text(
            "import importlib, sys\nsys.path.insert(0, '/opt/tc-mcp/work/site')\n"
            + f"module, name = {target!r}.split(':')\nvalue = importlib.import_module(module)\n"
            + "for part in name.split('.'):\n    value = getattr(value, part)\nsys.exit(value())\n"
        )
        shutil.rmtree(wheels)
        send(
            {
                "type": "result",
                "version": distribution.version,
                "command": ["/usr/local/bin/python", "-I", str(launcher)],
                "lock": lock,
            }
        )
        return 0
    except Exception as exc:
        # Host ignores this by default. Isolated acceptance can consume the
        # bounded, credential-free diagnostic without putting it in the API/DB.
        send({"type": "failure", "code": "package", "diagnostic": str(exc)[-8192:]})
        return 1
    finally:
        server.shutdown()


if __name__ == "__main__":
    sys.exit(main())
