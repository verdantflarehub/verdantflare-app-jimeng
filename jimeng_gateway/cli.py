"""Allowlisted official dreamina-canvas CLI runner with isolated PVC state and bounded output."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
from typing import Any
from urllib.parse import urlsplit

CLI_VERSION = "1.6.0"
MAX_OUTPUT_BYTES = 4 * 1024 * 1024

ALLOWED_PREFIXES = frozenset(
    {
        ("auth", "login"),
        ("auth", "wait"),
        ("auth", "status"),
        ("auth", "account"),
        ("auth", "refresh"),
        ("auth", "logout"),
        ("canvas", "create"),
        ("canvas", "current"),
        ("resource", "upload"),
        ("resource", "get"),
        ("resource", "download"),
        ("node", "create"),
        ("node", "promote"),
        ("operation", "status"),
        ("operation", "wait"),
        ("model", "ls"),
        ("version",),
    }
)


class ProviderError(RuntimeError):
    def __init__(self, code: str, *, reason: str | None = None, exit_code: int | None = None):
        self.code = code
        self.reason = reason
        self.exit_code = exit_code
        super().__init__(code)


def validate_proxy_url(proxy: str | None) -> str | None:
    if proxy is None or proxy == "":
        return None
    if not isinstance(proxy, str) or any(c.isspace() or ord(c) < 32 for c in proxy):
        raise ValueError("invalid_proxy_url")
    parsed = urlsplit(proxy)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
        or parsed.port is None
        or not 1 <= parsed.port <= 65535
    ):
        raise ValueError("invalid_proxy_url")
    return proxy


class DreaminaCLI:
    def __init__(
        self,
        executable: Path,
        state_root: Path,
        *,
        profile: str = "default",
        proxy_resolver=None,
    ):
        self.executable = Path(executable)
        self.state_root = Path(state_root)
        self.profile = profile
        self.proxy_resolver = proxy_resolver

    def _allowed(self, args: list[str]) -> bool:
        if not args:
            return False
        if (args[0],) in ALLOWED_PREFIXES:
            return True
        if len(args) >= 2 and (args[0], args[1]) in ALLOWED_PREFIXES:
            return True
        return False

    def environment(self) -> dict[str, str]:
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.upper().endswith("_PROXY") and not k.startswith("DREAMINA_")
        }
        proxy = validate_proxy_url(self.proxy_resolver()) if self.proxy_resolver else None
        if proxy:
            for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
                env[key] = proxy
        home_dir = self.state_root / "home"
        cli_state_dir = self.state_root / "cli_state"
        home_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        cli_state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        env.update(
            HOME=str(home_dir),
            USERPROFILE=str(home_dir),
            XDG_CONFIG_HOME=str(home_dir / ".config"),
            XDG_DATA_HOME=str(home_dir / ".local" / "share"),
            DREAMINA_CANVAS_STATE_DIR=str(cli_state_dir),
            NO_PROXY="localhost,127.0.0.1,::1",
            no_proxy="localhost,127.0.0.1,::1",
        )
        return env

    def run_json(self, args: list[str], *, timeout: int = 90) -> dict[str, Any]:
        if not self._allowed(args):
            raise ProviderError("command_denied")
        self.state_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        cmd = [
            str(self.executable),
            *args,
            "--profile",
            self.profile,
            "--region",
            "cn",
            "--non-interactive",
            "--format",
            "json",
        ]
        with tempfile.TemporaryFile(dir=self.state_root) as out, tempfile.TemporaryFile(dir=self.state_root) as err:
            try:
                proc = subprocess.Popen(
                    cmd,
                    env=self.environment(),
                    stdout=out,
                    stderr=err,
                    stdin=subprocess.DEVNULL,
                    shell=False,
                )
            except OSError:
                raise ProviderError("cli_unavailable") from None
            deadline = time.monotonic() + timeout
            try:
                while proc.poll() is None:
                    if time.monotonic() >= deadline:
                        raise ProviderError("provider_timeout")
                    if os.fstat(out.fileno()).st_size + os.fstat(err.fileno()).st_size > MAX_OUTPUT_BYTES:
                        raise ProviderError("provider_output_exceeded")
                    time.sleep(0.05)
            finally:
                if proc.poll() is None:
                    proc.kill()
                proc.wait()
            if os.fstat(out.fileno()).st_size + os.fstat(err.fileno()).st_size > MAX_OUTPUT_BYTES:
                raise ProviderError("provider_output_exceeded")
            out.seek(0)
            raw_out = out.read(MAX_OUTPUT_BYTES).decode("utf-8", errors="replace").strip()
            payload: dict[str, Any] | None = None
            if raw_out:
                try:
                    parsed = json.loads(raw_out)
                    if isinstance(parsed, dict):
                        payload = parsed
                except json.JSONDecodeError:
                    payload = None
            if payload is not None and payload.get("ok") is True and proc.returncode == 0:
                return payload
            if payload is not None and isinstance(payload.get("error"), dict):
                err_obj = payload["error"]
                code_num = err_obj.get("code")
                reason = str(err_obj.get("reason") or "")
                msg = str(err_obj.get("message") or "").lower()
                if code_num == 3 or "authentication is required" in msg:
                    raise ProviderError("authorization_required", reason=reason or None, exit_code=proc.returncode)
                if proc.returncode == 10 or "credit" in msg or "budget" in msg:
                    raise ProviderError("quota_exhausted", reason=reason or None, exit_code=proc.returncode)
                if "expired" in msg and "sample" in msg:
                    raise ProviderError("sample_expired", reason=reason or None, exit_code=proc.returncode)
                if code_num in (40011, 40012, 40014) or proc.returncode == 20:
                    raise ProviderError("acceptance_unknown", reason=reason or f"code_{code_num}", exit_code=proc.returncode)
                raise ProviderError("provider_rejected", reason=reason or f"code_{code_num}", exit_code=proc.returncode)
            raise ProviderError("provider_failed", exit_code=proc.returncode)
