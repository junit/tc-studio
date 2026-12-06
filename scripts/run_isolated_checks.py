"""Run checks on a source-only copy without the developer's BOT/configuration data."""

from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile


def main() -> int:
    repo = Path(__file__).resolve().parents[1]
    tracked = subprocess.check_output(["git", "ls-files", "-z"], cwd=repo).decode().split("\0")
    untracked = subprocess.check_output(["git", "ls-files", "--others", "--exclude-standard", "-z"], cwd=repo).decode().split("\0")
    compiled = [str(path.relative_to(repo)) for path in (repo / "static" / "assets").glob("*")
                if path.is_file() and path.suffix in {".js", ".css"}]
    allowed_dirs = {"core", "apis", "tests", "scripts", "web", "docs", "static", "storage", "LICENSES", "examples"}
    allowed_root = {"app.py", "pyproject.toml", "uv.lock", "requirements.txt", "requirements-dev.txt",
                    "Dockerfile", "compose.yaml", ".dockerignore", "LICENSE", "THIRD_PARTY_NOTICES.md", "network.example.toml"}
    with tempfile.TemporaryDirectory(prefix="tc-studio-checks-") as directory:
        target = Path(directory).resolve()
        for name in {*tracked, *untracked, *compiled}:
            parts = Path(name).parts
            if not parts or parts[0] not in allowed_dirs and name not in allowed_root:
                continue
            if parts[0] in {"static", "storage"} and name not in tracked and name not in compiled:
                continue
            source = repo / name
            if not source.is_file() or source.is_symlink() or any(part in {"node_modules", "dist", "data", "uploads", "__pycache__"} for part in parts):
                continue
            if source.suffix in {".db", ".sqlite", ".sqlite3"} or source.name in {"config.json", ".env"}:
                continue
            destination = target / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
        environment = {key: value for key, value in os.environ.items() if key in {
            "PATH", "HOME", "TMPDIR", "SYSTEMROOT", "VIRTUAL_ENV", "LANG", "LC_ALL", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE",
            "TC_STUDIO_TEST_MCP_IMAGE",
            "TC_STUDIO_TEST_SKILL_IMAGE",
        }}
        scratch = target / ".check-tmp"
        scratch.mkdir()
        environment.update(
            PYTHONPATH=str(target),
            TMPDIR=str(scratch),
            TC_STUDIO_APP_ENV="development",
            TC_STUDIO_AUTH_ENABLED="false",
            PYTHONDONTWRITEBYTECODE="1",
        )
        command = sys.argv[1:] or ["pytest", "-q"]
        if command[0] == "pytest":
            command = [sys.executable, "-m", *command]
        return subprocess.call(command, cwd=target, env=environment)


if __name__ == "__main__":
    raise SystemExit(main())
