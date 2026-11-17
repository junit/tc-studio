"""Build the official, pinned time example on an existing TC Studio image.

Only the two hash-locked public wheels are downloaded on the build host.
The image build and the actual stdio runtime do not need network access.
This does not install packages into the host's Python environment.
"""

import argparse
import hashlib
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile
from urllib.parse import urlsplit
from urllib.request import urlopen


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-image", required=True, help="Existing local TC Studio image; resolved to its image ID")
    parser.add_argument("--tag", default="tc-studio-mcp-time:2026.11.11")
    args = parser.parse_args()
    image = subprocess.check_output(
        ["docker", "image", "inspect", args.base_image, "--format", "{{.Id}}"], text=True,
    ).strip()
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        parser.error("The local base image could not be resolved to an immutable image ID")
    # BuildKit parses a bare sha256:<id> in FROM as a registry image name.
    # Keep the local image under a content-addressed tag instead.
    fixed_base = "tc-studio-mcp-example-base:sha256-" + image.removeprefix("sha256:")
    subprocess.run(["docker", "image", "tag", image, fixed_base], check=True)
    source = Path(__file__).resolve().parent
    with tempfile.TemporaryDirectory(prefix="tc-studio-mcp-time-") as directory:
        context = Path(directory)
        wheels = context / "wheels"
        wheels.mkdir()
        for name in ("Dockerfile", "requirements.lock"):
            shutil.copyfile(source / name, context / name)
        offline_requirements = []
        for line in (source / "requirements.lock").read_text().splitlines():
            if not line.strip() or line.startswith("#"):
                continue
            name, separator, url, digest = shlex.split(line)
            parsed = urlsplit(url)
            if (separator != "@" or parsed.scheme != "https" or parsed.netloc != "files.pythonhosted.org"
                    or parsed.query or parsed.fragment or not parsed.path.endswith(".whl")
                    or not re.fullmatch(r"--hash=sha256:[0-9a-f]{64}", digest)):
                raise ValueError("Invalid pinned wheel entry")
            with urlopen(url, timeout=30) as response:
                body = response.read(2 * 1024 * 1024 + 1)
            if len(body) > 2 * 1024 * 1024 or hashlib.sha256(body).hexdigest() != digest.removeprefix("--hash=sha256:"):
                raise ValueError("Downloaded wheel does not match the locked SHA-256")
            filename = Path(parsed.path).name
            (wheels / filename).write_bytes(body)
            offline_requirements.append(f"{name} @ file:///opt/mcp-time-wheels/{filename} {digest}")
        # A direct HTTPS requirement would still fetch despite --find-links.
        # Use only the already verified local wheel files during image build.
        (context / "requirements.lock").write_text("\n".join(offline_requirements) + "\n")
        subprocess.run([
            "docker", "build", "--network=none", "--pull=false", "--build-arg", f"BASE_IMAGE={fixed_base}",
            "--tag", args.tag, str(context),
        ], check=True, timeout=300)
    if subprocess.check_output(["docker", "image", "inspect", fixed_base, "--format", "{{.Id}}"], text=True).strip() != image:
        raise ValueError("The prepared base tag changed during the build")
    fixed = subprocess.check_output(["docker", "image", "inspect", args.tag, "--format", "{{.Id}}"], text=True).strip()
    print(f"Prepared {args.tag}: {fixed}; base: {image}")


if __name__ == "__main__":
    main()
