from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass
from typing import Any, Sequence


class KernelCliError(RuntimeError):
    """A kernel-cli command failed or returned malformed data."""


@dataclass(frozen=True)
class CommandResult:
    argv: tuple[str, ...]
    stdout: str
    stderr: str


class KernelCli:
    """Small, mockable adapter around the installed kernel-cli binary."""

    def __init__(self, binary: str = "kernel-cli", timeout: float = 15.0) -> None:
        resolved = shutil.which(binary)
        if resolved is None:
            raise KernelCliError(f"kernel-cli binary not found: {binary}")
        self.binary = resolved
        self.timeout = timeout

    def run(self, *args: object, timeout: float | None = None) -> CommandResult:
        argv = (self.binary, *(str(arg) for arg in args))
        try:
            completed = subprocess.run(
                argv,
                check=False,
                capture_output=True,
                text=True,
                timeout=timeout or self.timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise KernelCliError(f"Timed out: {' '.join(argv)}") from exc
        if completed.returncode != 0:
            detail = completed.stderr.strip() or completed.stdout.strip() or f"exit {completed.returncode}"
            raise KernelCliError(f"kernel-cli failed: {' '.join(argv)}\n{detail}")
        return CommandResult(argv, completed.stdout, completed.stderr)

    def json(self, *args: object, timeout: float | None = None) -> Any:
        result = self.run("--json", *args, timeout=timeout)
        try:
            return json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise KernelCliError(f"Invalid JSON from {' '.join(result.argv)}: {exc}") from exc


class FakeKernelCli:
    """Deterministic command adapter used by unit tests."""

    def __init__(self, responses: Sequence[tuple[tuple[str, ...], Any]]) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, ...]] = []

    def _next(self, args: tuple[str, ...]) -> Any:
        self.calls.append(args)
        if not self.responses:
            raise AssertionError(f"Unexpected kernel-cli call: {args}")
        expected, value = self.responses.pop(0)
        if expected != args:
            raise AssertionError(f"Expected kernel-cli call {expected}, got {args}")
        if isinstance(value, Exception):
            raise value
        return value

    def run(self, *args: object, timeout: float | None = None) -> CommandResult:
        key = tuple(str(arg) for arg in args)
        value = self._next(key)
        return CommandResult(("kernel-cli", *key), str(value or ""), "")

    def json(self, *args: object, timeout: float | None = None) -> Any:
        key = ("--json", *(str(arg) for arg in args))
        return self._next(key)
