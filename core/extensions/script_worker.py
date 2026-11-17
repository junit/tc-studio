"""Trusted stdlib launcher copied into an isolated container, never imported by the app.

The command line fixes the workspace; the JSON input cannot choose a host path.
All scripts and their descendants share the container's unprivileged identity.
"""

import base64
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import threading

MAX_INPUT = 12 * 1024 * 1024
MAX_STDOUT = 128 * 1024
MAX_STDERR = 32 * 1024
MAX_FILE = 1024 * 1024
MAX_FILES = 16
MAX_ARTIFACTS = 4 * 1024 * 1024


def main():
    root = Path(sys.argv[1])
    raw = sys.stdin.buffer.read(MAX_INPUT + 1)
    if len(raw) > MAX_INPUT:
        raise ValueError("input_limit")
    payload = json.loads(raw)
    package = root / "package"
    output = root / "output"
    package.mkdir(mode=0o700)
    output.mkdir(mode=0o700)
    outfd = os.open(output, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    for name, content in payload["files"].items():
        if name.startswith("/") or any(part in {"", ".", ".."} for part in name.split("/")) or "\\" in name:
            raise ValueError("package_path")
        path = package / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as stream:
            stream.write(base64.b64decode(content, validate=True))
    argv = [str(package / payload["script"]) if value == "{script}" else value for value in payload["command"]]
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": str(root), "TMPDIR": "/tmp", "TC_STUDIO_OUTPUT_DIR": str(output)}
    process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               cwd=package, env=env, start_new_session=True)
    stdout, stderr, overflow = bytearray(), bytearray(), threading.Event()

    def kill():
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def drain(stream, buffer, limit):
        while True:
            data = stream.read(4096)
            if not data:
                return
            if len(buffer) + len(data) > limit:
                overflow.set()
                kill()
                return
            buffer.extend(data)

    readers = [threading.Thread(target=drain, args=(process.stdout, stdout, MAX_STDOUT), daemon=True),
               threading.Thread(target=drain, args=(process.stderr, stderr, MAX_STDERR), daemon=True)]
    for reader in readers:
        reader.start()

    def send():
        try:
            process.stdin.write(json.dumps(payload["arguments"], allow_nan=False).encode() + b"\n")
            process.stdin.close()
        except (BrokenPipeError, OSError):
            pass

    writer = threading.Thread(target=send, daemon=True)
    writer.start()
    try:
        process.wait(timeout=payload["timeout"])
    finally:
        kill()
        process.wait(timeout=2)
    for reader in readers:
        reader.join(timeout=2)
    writer.join(timeout=2)
    if overflow.is_set() or writer.is_alive() or any(reader.is_alive() for reader in readers):
        raise ValueError("output_limit")
    if process.returncode:
        raise ValueError("script_failed")
    result = json.loads(stdout)
    # Also rejects NaN/infinity, beyond the permissive stdlib parser defaults.
    json.dumps(result, allow_nan=False)
    artifacts, total = [], 0
    names = os.listdir(outfd)
    if len(names) > MAX_FILES:
        raise ValueError("artifact_count")
    for name in sorted(names):
        if name.startswith(".") or len(name) > 128 or any(ord(c) < 32 or c in "/\\:" for c in name):
            raise ValueError("artifact_name")
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=outfd)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_FILE:
                raise ValueError("artifact_type_or_size")
            content = stream.read(MAX_FILE + 1)
        total += len(content)
        if len(content) > MAX_FILE or total > MAX_ARTIFACTS:
            raise ValueError("artifact_size")
        artifacts.append({"name": name, "content": base64.b64encode(content).decode()})
    os.close(outfd)
    print(json.dumps({"result": result, "artifacts": artifacts}, ensure_ascii=True, allow_nan=False))


if __name__ == "__main__":
    try:
        main()
    except BaseException:
        # Do not echo code, input, image environment, paths or arbitrary stderr.
        print('{"error":"script_failed_or_limit_exceeded"}')
        sys.exit(1)
