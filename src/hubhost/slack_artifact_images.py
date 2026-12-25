"""Image descriptions through a configured image command; failures stay retryable."""

from __future__ import annotations

import os
import subprocess
import tempfile
from collections.abc import Callable, Mapping
from importlib.resources import files
from pathlib import Path

from hubhost.extractor import REASON_IMAGE_MODEL, REASON_IMAGE_TOO_SMALL
from hubhost.image_extract import MIN_IMAGE_BYTES, ImageResult, parse_record
from hubhost.process import CommandResult, run_process
from hubhost.slack_artifact_settings import SlackArtifactSettings

IMAGE_TIMEOUT = 120
# The Hermes chat refuses a larger attachment.
MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024
ImageCall = Callable[[Path, str], CommandResult]
CHILD_ENV_NAMES = ("HOME", "USER", "LOGNAME", "PATH", "TMPDIR", "LANG", "SHELL")


def extract_image(
    data: bytes, suffix: str, config: SlackArtifactSettings, call: ImageCall | None = None
) -> ImageResult:
    if len(data) < MIN_IMAGE_BYTES:
        return ImageResult(reason=REASON_IMAGE_TOO_SMALL)
    try:
        return _extract_image(data, suffix, config, call)
    except Exception as exc:
        # Fail closed on the response, while leaving the occurrence retryable.
        return ImageResult(reason=REASON_IMAGE_MODEL, detail=f"{type(exc).__name__}: {exc}")


def _extract_image(data: bytes, suffix: str, config: SlackArtifactSettings, call: ImageCall | None) -> ImageResult:
    if suffix not in {".png", ".jpg", ".gif", ".webp", ".heic"}:
        raise ValueError("unsupported image suffix")
    prompt = files("hubcore").joinpath("prompts/slack-image-extract.md").read_text(encoding="utf-8")
    with tempfile.TemporaryDirectory(prefix="image-extract-") as directory:
        run_dir = Path(directory)
        image = run_dir / ("image" + suffix)
        image.touch(mode=0o600)
        image.write_bytes(data)
        if suffix == ".heic" or (config.sips and len(data) > MAX_ATTACHMENT_BYTES):
            # JPEG, because a full-size phone photo as PNG passes the attachment limit.
            if config.sips is None:
                raise ValueError("HEIC conversion requires [slack_artifacts] sips")
            derivative = run_dir / "converted.jpg"
            subprocess.run(
                [str(config.sips), "-s", "format", "jpeg", str(image), "--out", str(derivative)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
                check=True,
            )
            derivative.chmod(0o600)
            image = derivative
        reply = call(image, prompt) if call is not None else _call_image(config, run_dir, image, prompt)
        if reply.timed_out or reply.exit_code != 0:
            cause = (
                f"image call timed out after {IMAGE_TIMEOUT}s"
                if reply.timed_out
                else f"image call exited {reply.exit_code}"
            )
            # The ledger keeps 200 characters and the cause is the end of stderr, after key banners.
            return ImageResult(reason=REASON_IMAGE_MODEL, detail=f"{cause}: {reply.stderr.strip()[-150:]}".strip())
        return ImageResult(record=parse_record(reply.stdout))


def image_child_env(environ: Mapping[str, str], home: Path | None) -> dict[str, str]:
    """Give the image process only shell settings and its configured Hermes home."""
    env = {name: environ[name] for name in CHILD_ENV_NAMES if name in environ}
    env.update({name: value for name, value in environ.items() if name.startswith("LC_")})
    if home is not None:
        env.update(HERMES_HOME=str(home), HERMES_CODEX_EVENT_STALE_TIMEOUT_SECONDS="300")
    return env


def _call_image(config: SlackArtifactSettings, run_dir: Path, image: Path, prompt: str) -> CommandResult:
    if not config.image_command:
        raise ValueError("image capture requires [slack_artifacts] image_command")
    command = [arg.replace("{image}", str(image)) for arg in config.image_command]
    return run_process(command, run_dir, prompt, image_child_env(os.environ, config.image_home), IMAGE_TIMEOUT)
