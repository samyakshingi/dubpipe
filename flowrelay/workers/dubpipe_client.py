"""Pure async subprocess client wrapping DubPipe's machine-readable CLI contract."""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from flowrelay.config.settings import REPO_ROOT, settings

EXIT_PAUSED_NO_KEYS = 75

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"AIza[0-9A-Za-z_\-]{10,}"), "<REDACTED_KEY>"),
    (re.compile(r"AQ\.[0-9A-Za-z_\-]{10,}"), "<REDACTED_KEY>"),
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=\-]+", re.IGNORECASE), r"\1<REDACTED>"),
    (
        re.compile(
            r"((?:x-goog-api-key|api[_-]?key|access[_-]?token|bot[_-]?token|secret)"
            r"\s*[:=]\s*['\"]?)[^\s'\",}]+",
            re.IGNORECASE,
        ),
        r"\1<REDACTED>",
    ),
    (re.compile(r"(https://api\.telegram\.org/bot)[^/\s]+", re.IGNORECASE), r"\1<REDACTED>"),
)


def redact_secrets(text: str) -> str:
    """Scrub API key and bearer token patterns before logging or persisting stderr."""
    out = text
    for pattern, repl in _SECRET_PATTERNS:
        out = pattern.sub(repl, out)
    return out


@dataclass(frozen=True)
class DubPipeCommandResult:
    """Structured outcome from one DubPipe CLI subprocess invocation."""

    returncode: int
    status: Literal["ok", "paused_no_keys", "error"]
    stdout: str
    stderr_tail: str
    parsed_json: dict[str, Any] | None
    elapsed_sec: float


class DubPipeClient:
    """Async subprocess wrapper around `.venv\\Scripts\\dubpipe.exe` (no shell=True)."""

    def __init__(
        self,
        executable: list[str] | None = None,
        *,
        cwd: Path | None = None,
        timeout_sec: int | None = None,
    ) -> None:
        self.executable = list(executable) if executable else [str(settings.DUBPIPE_EXE)]
        self.cwd = (cwd or REPO_ROOT).resolve()
        self.timeout_sec = (
            int(timeout_sec) if timeout_sec is not None else settings.DUBPIPE_SUBPROCESS_TIMEOUT_SEC
        )

    async def _exec(self, args: list[str], *, expect_json: bool = False) -> DubPipeCommandResult:
        t0 = time.monotonic()
        cmd = [*self.executable, *args]
        child_env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(self.cwd),
            env=child_env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(),
                timeout=float(self.timeout_sec),
            )
        except TimeoutError:
            proc.kill()
            await proc.wait()
            elapsed = round(time.monotonic() - t0, 3)
            return DubPipeCommandResult(
                returncode=-1,
                status="error",
                stdout="",
                stderr_tail=f"DubPipe subprocess timed out after {self.timeout_sec}s",
                parsed_json=None,
                elapsed_sec=elapsed,
            )

        elapsed = round(time.monotonic() - t0, 3)
        stdout = stdout_b.decode("utf-8", errors="replace")
        stderr_raw = stderr_b.decode("utf-8", errors="replace")
        rc = int(proc.returncode if proc.returncode is not None else 1)
        if not stderr_raw.strip() and rc != 0 and rc != EXIT_PAUSED_NO_KEYS and stdout.strip():
            # DubPipe CLI prints Rich/Typer `Error:` diagnostics to stdout on exit != 0.
            stderr_tail = redact_secrets(stdout[-2000:])
        else:
            stderr_tail = redact_secrets(stderr_raw[-2000:])

        status: Literal["ok", "paused_no_keys", "error"]
        if rc == 0:
            status = "ok"
        elif rc == EXIT_PAUSED_NO_KEYS:
            status = "paused_no_keys"
        else:
            status = "error"

        parsed: dict[str, Any] | None = None
        if expect_json and stdout.strip():
            try:
                loaded = json.loads(stdout.strip())
                if isinstance(loaded, dict):
                    parsed = loaded
            except json.JSONDecodeError:
                parsed = None

        return DubPipeCommandResult(
            returncode=rc,
            status=status,
            stdout=stdout,
            stderr_tail=stderr_tail,
            parsed_json=parsed,
            elapsed_sec=elapsed,
        )

    async def run_dub(
        self,
        input_video: Path,
        dubpipe_job_id: str,
        config_path: Path,
        target_lang: str,
        style: str,
        voice: str | None = None,
    ) -> DubPipeCommandResult:
        """Invoke `dubpipe run` with `--confirm-consent` and optional pinned `--voice`."""
        args = [
            "run",
            str(input_video),
            "--job-id",
            dubpipe_job_id,
            "--config",
            str(config_path),
            "--target-lang",
            target_lang,
            "--style",
            style,
            "--confirm-consent",
        ]
        if voice and voice.strip() and voice.strip().lower() != "auto":
            args.extend(["--voice", voice.strip()])
        return await self._exec(args, expect_json=False)

    async def resume_dub(
        self,
        dubpipe_job_id: str,
        config_path: Path,
        voice: str | None = None,
        force_stage: str | None = None,
    ) -> DubPipeCommandResult:
        """Invoke `dubpipe resume` cleanly with `--confirm-consent`."""
        args = [
            "resume",
            dubpipe_job_id,
            "--config",
            str(config_path),
            "--confirm-consent",
        ]
        if voice and voice.strip() and voice.strip().lower() != "auto":
            args.extend(["--voice", voice.strip()])
        if force_stage and force_stage.strip():
            args.extend(["--force-stage", force_stage.strip()])
        return await self._exec(args, expect_json=False)

    async def inspect_job(
        self,
        dubpipe_job_id: str,
        config_path: Path | None = None,
    ) -> DubPipeCommandResult:
        """Invoke `dubpipe inspect <job_id> --json`."""
        args = ["inspect", dubpipe_job_id]
        if config_path is not None:
            args.extend(["--config", str(config_path)])
        args.append("--json")
        return await self._exec(args, expect_json=True)

    async def generate_caption(
        self,
        dubpipe_job_id: str,
        brand_tone: str | None,
        config_path: Path,
    ) -> DubPipeCommandResult:
        """Invoke `dubpipe caption <job_id> --json` through DubPipe's shared key rotator."""
        args = ["caption", dubpipe_job_id, "--config", str(config_path)]
        if brand_tone and brand_tone.strip():
            args.extend(["--brand-tone", brand_tone.strip()])
        args.append("--json")
        return await self._exec(args, expect_json=True)

    async def apply_feedback(
        self,
        dubpipe_job_id: str,
        note: str,
        config_path: Path,
    ) -> DubPipeCommandResult:
        """Invoke `dubpipe apply-feedback <job_id> --note <note> --json`."""
        args = [
            "apply-feedback",
            dubpipe_job_id,
            "--note",
            note,
            "--config",
            str(config_path),
            "--json",
        ]
        return await self._exec(args, expect_json=True)

    async def keys_status(
        self,
        *,
        log_limit: int = 15,
        config_path: Path | None = None,
    ) -> DubPipeCommandResult:
        """Invoke `dubpipe keys status --logs <n>` (read-only view; syncs env fingerprints)."""
        args = ["keys", "status", "--logs", str(max(0, int(log_limit)))]
        if config_path is not None:
            args.extend(["--config", str(config_path)])
        return await self._exec(args, expect_json=False)

    async def reset_keys(
        self,
        alias_or_id: str,
        *,
        model: str | None = None,
        config_path: Path | None = None,
    ) -> DubPipeCommandResult:
        """Invoke `dubpipe keys reset <alias_or_id> [--model <model>]` (list args only)."""
        target = alias_or_id.strip()
        if not target:
            raise ValueError("alias_or_id must not be empty.")
        args = ["keys", "reset", target]
        if model and model.strip():
            args.extend(["--model", model.strip()])
        if config_path is not None:
            args.extend(["--config", str(config_path)])
        return await self._exec(args, expect_json=False)
