# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import locale
import os
import select
import selectors
import signal
import subprocess  # ruff: ignore[suspicious-subprocess-import]
import sys
import time
from contextlib import suppress
from pathlib import Path
from shutil import which

from weblate.utils.data import data_dir

DEFAULT_PATH = "/bin:/usr/bin:/usr/local/bin"


def get_runtime_interpreter_dir() -> Path | None:
    """Return the active interpreter directory when it is safely resolvable."""
    executable = sys.executable
    if not executable:
        return None
    executable_path = Path(executable)
    if not executable_path.is_absolute():
        return None
    return executable_path.parent


def build_runtime_path(
    current_path: str,
    *,
    extra_path: str | None = None,
) -> str:
    """Build PATH for subprocesses."""
    return os.pathsep.join(
        build_runtime_path_entries(current_path, extra_path=extra_path)
    )


def build_runtime_path_entries(
    current_path: str,
    *,
    extra_path: str | None = None,
) -> list[str]:
    """Build PATH entries for subprocesses and runtime command resolution."""
    path_entries = current_path.split(os.pathsep) if current_path else []
    interpreter_dir = get_runtime_interpreter_dir()
    additional_paths = [
        extra_path,
        None if interpreter_dir is None else os.fspath(interpreter_dir),
        os.path.join(sys.exec_prefix, "bin"),
    ]
    unique_additional_paths: list[str] = []
    for candidate in additional_paths:
        if not candidate or candidate in unique_additional_paths:
            continue
        unique_additional_paths.append(candidate)
    merged_paths: list[str] = []
    for candidate in path_entries:
        if not candidate or candidate in merged_paths:
            continue
        merged_paths.append(candidate)
    missing_paths = [
        candidate
        for candidate in unique_additional_paths
        if candidate and candidate not in merged_paths
    ]
    return [*missing_paths, *merged_paths]


def get_clean_env(
    extra: dict[str, str] | None = None, extra_path: str | None = None
) -> dict[str, str]:
    """Return cleaned up environment for subprocess execution."""
    environ = {
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "HOME": data_dir("home"),
        "PATH": DEFAULT_PATH,
    }
    if extra is not None:
        environ.update(extra)
    variables = (
        # Keep PATH setup
        "PATH",
        # Keep Python search path
        "PYTHONPATH",
        # Keep linker configuration
        "LD_LIBRARY_PATH",
        "LD_PRELOAD",
        # Needed by Git on Windows
        "SystemRoot",
        # Pass proxy configuration
        "http_proxy",
        "https_proxy",
        "HTTPS_PROXY",
        # Pass custom CA certificate configuration so that subprocesses
        # (for example Git) trust private certificate authorities
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "GIT_SSL_CAINFO",
        "GIT_SSL_CAPATH",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        # below two are needed for openshift3 deployment,
        # where nss_wrapper is used
        # more on the topic on below link:
        # https://docs.openshift.com/enterprise/3.2/creating_images/guidelines.html
        "NSS_WRAPPER_GROUP",
        "NSS_WRAPPER_PASSWD",
    )
    for var in variables:
        if var in os.environ:
            environ[var] = os.environ[var]
    environ["PATH"] = build_runtime_path(environ["PATH"], extra_path=extra_path)
    return environ


def find_runtime_command(command: str, *, extra_path: str | None = None) -> str | None:
    """Find executable using the same PATH used for subprocess execution."""
    return which(
        command,
        path=build_runtime_path(
            os.environ.get("PATH", DEFAULT_PATH), extra_path=extra_path
        ),
    )


class CommandOutputLimitError(subprocess.SubprocessError):
    """The captured output of a command exceeded its byte budget."""

    def __init__(self, limit: int) -> None:
        super().__init__(f"Command output exceeded {limit} bytes")
        self.limit = limit


def kill_process_group(process: subprocess.Popen[bytes]) -> None:
    """
    Kill a command and its session, falling back to its leader if needed.

    A denied group signal can leave descendants running, but must not leave the
    process leader alive while Popen waits for it during cleanup.
    """
    if hasattr(os, "killpg"):
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        else:
            return
    with suppress(ProcessLookupError):
        process.kill()


def _communicate_bounded(
    process: subprocess.Popen[bytes],
    input_data: bytes,
    *,
    timeout: float,
    output_limit: int,
) -> tuple[bytes, bytes | None]:
    """Drain pipes forward-only while bounding cumulative captured bytes."""
    if process.stdin is None or process.stdout is None:
        msg = "Command must be started with pipes"
        raise ValueError(msg)
    deadline = time.monotonic() + timeout
    pending = memoryview(input_data)
    stdout = bytearray()
    stderr = None if process.stderr is None else bytearray()
    output_size = 0

    def remaining() -> float:
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise subprocess.TimeoutExpired(process.args, timeout)
        return seconds

    try:  # ruff: ignore[too-many-statements-in-try-clause]
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ, stdout)
            if process.stderr is not None:
                selector.register(process.stderr, selectors.EVENT_READ, stderr)
            if pending:
                selector.register(process.stdin, selectors.EVENT_WRITE)
            else:
                process.stdin.close()
            while selector.get_map():
                for key, _mask in selector.select(remaining()):
                    if key.fileobj is process.stdin:
                        try:
                            written = os.write(key.fd, pending[: select.PIPE_BUF])
                        except BrokenPipeError:
                            written = len(pending)
                        pending = pending[written:]
                        if not pending:
                            selector.unregister(process.stdin)
                            process.stdin.close()
                        continue
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    output_size += len(chunk)
                    if output_size > output_limit:
                        raise CommandOutputLimitError(output_limit)
                    key.data.extend(chunk)
        process.wait(timeout=max(0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired as error:
        raise subprocess.TimeoutExpired(
            process.args,
            timeout,
            output=bytes(stdout),
            stderr=None if stderr is None else bytes(stderr),
        ) from error
    return bytes(stdout), None if stderr is None else bytes(stderr)


def run_bounded_process_group(
    args: list[str],
    *,
    timeout: float,
    output_limit: int,
    env: dict[str, str] | None = None,
    cwd: str | None = None,
    stdin: str | None = None,
    merge_err: bool = True,
    text: bool = True,
) -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes]:
    """Run a command with bounded output and kill descendants on failure."""
    encoding = locale.getpreferredencoding(False)
    with subprocess.Popen(
        args,
        env=env,
        cwd=cwd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT if merge_err else subprocess.PIPE,
        bufsize=0,
        start_new_session=True,
    ) as process:
        try:
            stdout, stderr = _communicate_bounded(
                process,
                stdin.encode(encoding) if stdin is not None else b"",
                timeout=timeout,
                output_limit=output_limit,
            )
        except BaseException:
            kill_process_group(process)
            raise

    if text:
        return subprocess.CompletedProcess(
            args,
            process.returncode,
            stdout.decode(encoding).replace("\r\n", "\n").replace("\r", "\n"),
            None
            if stderr is None
            else stderr.decode(encoding).replace("\r\n", "\n").replace("\r", "\n"),
        )
    return subprocess.CompletedProcess(args, process.returncode, stdout, stderr)
