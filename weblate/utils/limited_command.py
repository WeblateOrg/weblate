# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Apply file and memory limits before replacing this process with a command."""

from __future__ import annotations

import os
import resource
import signal
import sys

COMMAND_NOT_FOUND = 127
COMMAND_NOT_EXECUTABLE = 126
MEMORY_LIMIT = 1024 * 1024 * 1024
MSGMERGE_TIMEOUT = 300


def limited_command(command: list[str], output_limit: int) -> list[str]:
    """Return a command that enforces resource limits without preexec_fn."""
    return [sys.executable, "-I", __file__, str(output_limit), *command]


def main() -> None:
    """Set limits and execute the requested command in the same process."""
    output_limit = int(sys.argv[1])
    command = sys.argv[2:]
    file_soft, file_hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    if file_hard != resource.RLIM_INFINITY:
        output_limit = min(output_limit, file_hard)
    if file_soft != resource.RLIM_INFINITY:
        output_limit = min(output_limit, file_soft)
    resource.setrlimit(resource.RLIMIT_FSIZE, (output_limit, output_limit))
    if sys.platform != "darwin":
        memory_soft, memory_hard = resource.getrlimit(resource.RLIMIT_AS)
        memory_limit = MEMORY_LIMIT
        if memory_hard != resource.RLIM_INFINITY:
            memory_limit = min(memory_limit, memory_hard)
        if memory_soft != resource.RLIM_INFINITY:
            memory_limit = min(memory_limit, memory_soft)
        resource.setrlimit(resource.RLIMIT_AS, (memory_limit, memory_limit))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    signal.signal(signal.SIGXFSZ, signal.SIG_DFL)
    try:
        os.execvp(command[0], command)  # ruff: ignore[start-process-with-no-shell]
    except FileNotFoundError:
        sys.exit(COMMAND_NOT_FOUND)
    except PermissionError:
        sys.exit(COMMAND_NOT_EXECUTABLE)


if __name__ == "__main__":
    main()
