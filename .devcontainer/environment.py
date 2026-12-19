# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Host-side devcontainer lifecycle; requires only Python's standard library."""

# These standalone tools intentionally execute development commands from PATH.

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


def project_name(root: Path) -> str:
    return (
        "weblate-test-" + hashlib.sha256(os.fsencode(root.resolve())).hexdigest()[:16]
    )


def default_podman_socket() -> str:
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    return f"unix://{runtime / 'podman/podman.sock'}"


def podman_socket() -> str | None:
    engine = os.environ.get("WEBLATE_CONTAINER_ENGINE")
    if engine == "docker":
        return None
    if engine not in {None, "podman"}:
        msg = "Set WEBLATE_CONTAINER_ENGINE to docker or podman."
        raise ValueError(msg)
    socket = default_podman_socket()
    if engine == "podman" or os.environ.get("DOCKER_HOST") == socket:
        return socket
    return None


def override_path(root: Path, *, podman: bool) -> Path:
    name = "compose.podman.json" if podman else "compose.local.json"
    return root / ".devcontainer" / name


def configuration(root: Path, *, podman: bool = False) -> dict:
    """Preserve Git's absolute worktree paths, escaping Compose interpolation."""
    root = root.resolve()
    common = Path(git(root, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    paths = [root]
    if not common.is_relative_to(root):
        paths.append(common)
    mounts = [
        {
            "type": "bind",
            "source": str(path).replace("$", "$$"),
            "target": str(path).replace("$", "$$"),
            "bind": {"create_host_path": False},
        }
        for path in paths
    ]
    service = {
        "build": {"args": {"USER_ID": os.getuid(), "GROUP_ID": os.getgid()}},
        "user": f"{os.getuid()}:{os.getgid()}",
        "working_dir": str(root).replace("$", "$$"),
        "volumes": mounts,
    }
    if podman:
        # Map the process UID/GID to the owner of the bind-mounted checkout.
        service["userns_mode"] = "keep-id"
    # Podman does not accept uid/gid on tmpfs mounts. Use sticky, writable
    # mounts in the application container, where all workers run as one user.
    tmpfs_options = "mode=1777" if podman else f"uid={os.getuid()},gid={os.getgid()}"
    return {
        "name": project_name(root),
        "services": {
            "developer": service,
            "weblate": {
                **service,
                "environment": {
                    "WEBLATE_SOURCE_DIR": str(root).replace("$", "$$"),
                    # A separate variable avoids shell-style quoting in paths.
                    "GRANIAN_RELOAD": "true",
                    "GRANIAN_RELOAD_PATHS": str(root / "weblate").replace("$", "$$"),
                },
                "tmpfs": [
                    f"{path}:exec,{tmpfs_options}"
                    for path in ("/app/cache", "/tmp", "/run")  # ruff: ignore[hardcoded-temp-file]
                ],
            },
        },
    }


def initialize(root: Path, *, podman: bool = False) -> None:
    expected = project_name(root)
    if os.environ.get("COMPOSE_PROJECT_NAME", expected) != expected:
        msg = "Unset COMPOSE_PROJECT_NAME: each checkout must use its own project."
        raise ValueError(msg)
    # The Dev Container CLI also reads the working directory's .env itself,
    # while Compose loads the project directory's .env. Do not interpret values:
    # quoting and interpolation differ between these two consumers.
    assignment = re.compile(
        r"^[ \t]*(?:export[ \t]+)?COMPOSE_PROJECT_NAME[ \t]*(?:[=:]|$)",
        re.MULTILINE,
    )
    for directory in (root, root / ".devcontainer", Path.cwd()):
        dotenv = directory / ".env"
        if dotenv.is_file() and assignment.search(
            dotenv.read_text(encoding="utf-8-sig")
        ):
            msg = f"Remove COMPOSE_PROJECT_NAME from {dotenv}: each checkout must use its own project."
            raise ValueError(msg)
    content = json.dumps(configuration(root, podman=podman), indent=2) + "\n"
    destination = override_path(root, podman=podman)
    if destination.exists() and destination.read_text() == content:
        return
    # Replace atomically, including when CLI and IDE initialization overlap.
    temporary = destination.with_suffix(f".{os.getpid()}.tmp")
    temporary.write_text(content)
    temporary.replace(destination)


SERVICES = {
    "tests": ["developer", "database", "cache"],
    "app": ["weblate", "app-database", "app-cache", "maildev"],
}


def log_arguments(arguments: list[str], services: list[str]) -> list[str]:
    """Keep option-only log requests scoped while preserving explicit services."""
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    for flags in (
        ("-f", "--follow"),
        ("-t", "--timestamps"),
        ("--no-color",),
        ("--no-log-prefix",),
        ("--dry-run",),
    ):
        parser.add_argument(*flags, action="store_true")
    for flags in (("-n", "--tail"), ("--since",), ("--until",), ("--index",)):
        parser.add_argument(*flags)
    _options, explicit_services = parser.parse_known_args(arguments)
    return arguments if explicit_services else [*arguments, *services]


class Environment:
    """One checkout, one Compose project, two independently managed profiles."""

    def __init__(
        self, root: Path, profile: str, backend: str, *, socket: str | None = None
    ) -> None:
        self.root = root
        self.profile = profile
        self.backend = backend
        self.environment = {**os.environ, "COMPOSE_PROJECT_NAME": project_name(root)}
        # Do not allow host COMPOSE_PROFILES to enable the application implicitly.
        self.environment.pop("COMPOSE_PROFILES", None)
        self.socket = socket
        self.engine = ["docker"]
        if socket is not None:
            self.engine = ["podman", "--url", socket]
            self.environment["DOCKER_HOST"] = socket
            self.environment.pop("DOCKER_CONTEXT", None)
            self.environment["COMPOSE_BAKE"] = "false"
            self.environment.setdefault("PODMAN_COMPOSE_WARNING_LOGS", "false")
        elif (
            self.environment.get("WEBLATE_CONTAINER_ENGINE") == "docker"
            and self.environment.get("DOCKER_HOST") == default_podman_socket()
        ):
            self.environment.pop("DOCKER_HOST")
        self.compose = [
            *self.engine,
            "compose",
            "--project-name",
            project_name(root),
            "-f",
            str(root / ".devcontainer/compose.yaml"),
            "-f",
            str(override_path(root, podman=socket is not None)),
            "--profile",
            "app",
        ]

    @property
    def services(self) -> list[str]:
        return SERVICES[self.profile]

    def call(self, *arguments: str) -> int:
        return subprocess.call(
            [*self.compose, *arguments], cwd=self.root, env=self.environment
        )

    def output(self, *arguments: str) -> str:
        return subprocess.check_output(
            [*self.compose, *arguments], cwd=self.root, env=self.environment, text=True
        ).strip()

    def uses_devcontainer(self) -> bool:
        if self.profile != "tests" or self.backend != "devcontainer":
            return False
        if self.socket is not None:
            msg = "For rootless Podman, pass --backend compose before the command."
            raise ValueError(msg)
        return True

    def execute(self, arguments: list[str]) -> int:
        if self.uses_devcontainer():
            return subprocess.call(
                [
                    "devcontainer",
                    "exec",
                    "--workspace-folder",
                    str(self.root),
                    *arguments,
                ],
                cwd=self.root,
                env=self.environment,
            )
        return self.call("exec", "-T", self.services[0], *arguments)

    def bootstrap(self) -> int:
        return self.execute(["bash", ".devcontainer/bootstrap.sh"])

    def address(self, service: str, port: int) -> str:
        address = self.output("port", service, str(port))
        match = re.fullmatch(r"127\.0\.0\.1:([0-9]+)", address)
        if match is None or not 1 <= int(match[1]) <= 65535:
            msg = f"Missing or invalid loopback port for {service}: {address!r}"
            raise ValueError(msg)
        return address

    def urls(self) -> dict[str, str]:
        return {
            "application": f"http://{self.address('weblate', 8080)}/",
            "mailbox": f"http://{self.address('maildev', 1080)}/",
        }

    def print_urls(self, *, as_json: bool = False) -> None:
        urls = self.urls()
        if as_json:
            print(json.dumps(urls))
        else:
            print(
                f"Weblate: {urls['application']}\nMaildev: {urls['mailbox']}index.html"
            )

    def activate(self) -> int:
        domain = self.address("weblate", 8080)
        # The image exposes uv's managed Python on PATH before venv bootstrap.
        # Pass the domain as data and rename atomically so the entrypoint cannot
        # read a partially written settings value.
        script = (
            "import os,pathlib,sys; os.umask(0o077); "
            "p=pathlib.Path(sys.argv[2] + '.tmp'); "
            "p.write_text(sys.argv[1]); p.replace(sys.argv[2])"
        )
        return self.call(
            "exec",
            "-T",
            "weblate",
            "/usr/bin/env",
            "python3",
            "-c",
            script,
            domain,
            "/run/site-domain",
        )

    def wait(self, *, require_services: bool = False) -> int:
        deadline = time.monotonic() + 1800
        while time.monotonic() < deadline:
            states = self.output("ps", "--all", "--format", "json", *self.services)
            # Compose versions support either a JSON array or JSON lines.
            entries = (
                json.loads(states)
                if states.startswith("[")
                else [json.loads(line) for line in states.splitlines() if line]
            )
            if require_services and not set(self.services) <= {
                entry["Service"] for entry in entries
            }:
                print(
                    "Run ./rundev.sh up to start the missing application services.",
                    file=sys.stderr,
                )
                return 1
            if any(entry.get("State") in {"exited", "dead"} for entry in entries):
                print("Application container exited; inspect logs.", file=sys.stderr)
                return 1
            healthy = {
                entry["Service"]
                for entry in entries
                if entry.get("State") == "running"
                and entry.get("Health", "") in {"", "healthy"}
            }
            if set(self.services) <= healthy:
                return 0
            time.sleep(2)
        print("Application startup timed out; inspect logs.", file=sys.stderr)
        return 1

    def up(self, *, restart: bool = False) -> int:
        if self.uses_devcontainer():
            return subprocess.call(
                ["devcontainer", "up", "--workspace-folder", str(self.root)],
                cwd=self.root,
                env=self.environment,
            )
        options = ["up", "--detach", "--build"]
        if restart:
            options.append("--force-recreate")
        # depends_on waits for PostgreSQL and Valkey health. Do not use --wait:
        # the developer shell intentionally disables the image's HTTP healthcheck.
        status = self.call(*options, *self.services)
        if self.profile == "tests":
            return status or self.bootstrap()
        if status:
            return status
        status = self.activate() or self.wait()
        if not status:
            self.print_urls()
        return status

    def destroy(self, *, all_profiles: bool) -> int:
        if all_profiles:
            return self.call("down", "--volumes")
        config = json.loads(self.output("config", "--format", "json"))
        volumes = {
            config["volumes"][mount["source"]]["name"]
            for service in self.services
            for mount in config["services"][service].get("volumes", [])
            if mount["type"] == "volume"
        }
        status = self.call("rm", "--stop", "--force", *self.services)
        if status:
            return status
        # Only remove existing volumes belonging to this project. A missing
        # volume is normal after partial startup or repeated cleanup.
        existing = subprocess.check_output(
            [
                *self.engine,
                "volume",
                "ls",
                "--quiet",
                "--filter",
                f"label=com.docker.compose.project={project_name(self.root)}",
            ],
            text=True,
            env=self.environment,
        ).splitlines()
        for volume in sorted(volumes.intersection(existing)):
            result = subprocess.call(
                [*self.engine, "volume", "rm", volume], env=self.environment
            )
            status = result or status
        return status

    def application_test(self) -> int:
        self.profile = "app"
        status = self.up()
        if not status:
            status = self.execute(["python", ".devcontainer/application_qa.py"])
        if status:
            self.call("logs", "--no-color", "--tail", "300", *self.services)
        return status

    def verification(self, command: str, arguments: list[str]) -> int:
        if command == "migration-test":
            # The host migration runner uses Environment; defer to avoid a cycle.
            from migration import migration_test  # ruff: ignore[import-outside-top-level]

            return migration_test(self.root, arguments[0], socket=self.socket)
        self.profile = "tests"
        return self.execute(
            ["uv", "run", "--no-sync", "python", ".devcontainer/verify.py", *arguments]
        )

    def doctor(self, arguments: list[str]) -> int:
        if self.socket is not None:
            try:
                subprocess.check_output(
                    [*self.engine, "version", "--format", "{{.Server.Version}}"],
                    env=self.environment,
                    text=True,
                    timeout=10,
                )
            except (OSError, subprocess.SubprocessError) as error:
                msg = "Cannot reach rootless Podman. Install Podman and run systemctl --user start podman.socket."
                raise RuntimeError(msg) from error
            try:
                version = subprocess.check_output(
                    [*self.engine, "compose", "version"],
                    env=self.environment,
                    text=True,
                    timeout=10,
                )
            except (OSError, subprocess.SubprocessError):
                version = ""
            if not version.startswith("Docker Compose version "):
                msg = "Install Docker Compose v2 and run with PODMAN_COMPOSE_PROVIDER=/path/to/docker-compose."
                raise RuntimeError(msg)
        if arguments == ["--browser"]:
            self.profile = "tests"
        return (
            self.execute(
                [
                    "uv",
                    "run",
                    "--no-sync",
                    "python",
                    ".devcontainer/doctor.py",
                    *arguments,
                ]
            )
            if self.profile == "tests"
            else self.wait(require_services=True) or self.execute(["weblate", "check"])
        )


def dispatch(
    env: Environment, command: str, arguments: list[str], *, all_profiles: bool
) -> int:
    services = (
        [service for group in SERVICES.values() for service in group]
        if all_profiles
        else env.services
    )
    if command in {"up", "start", "restart"}:
        return env.up(restart=command == "restart")
    if command == "test":
        env.profile = "tests"
        return env.up() or env.execute(
            ["uv", "run", "--no-sync", "pytest", "-n", "auto", *arguments]
        )
    if command == "application-test":
        return env.application_test()
    if command in {"verify", "migration-test"}:
        return env.verification(command, arguments)
    if command == "browser-test":
        env.profile = "tests"
        return (
            env.up()
            or env.execute(
                [
                    "uv",
                    "run",
                    "--no-sync",
                    "python",
                    ".devcontainer/doctor.py",
                    "--browser",
                ]
            )
            or env.execute(
                [
                    "yarn",
                    "--cwd",
                    "client",
                    "install",
                    "--frozen-lockfile",
                    "--non-interactive",
                    "--ignore-scripts",
                ]
            )
            or env.execute(
                [
                    "env",
                    "CI_SELENIUM=1",
                    "uv",
                    "run",
                    "--no-sync",
                    "pytest",
                    "-ra",
                    *arguments,
                ]
            )
        )
    if command == "bootstrap":
        return env.up() if env.profile == "app" else env.bootstrap()
    if command in {"build", "stop"}:
        return env.call(command, *services)
    if command == "destroy":
        return env.destroy(all_profiles=all_profiles)
    if command == "logs":
        return env.call("logs", *log_arguments(arguments, services))
    if command == "urls":
        env.print_urls(as_json=arguments == ["--json"])
        return 0
    if command == "wait":
        return env.wait()
    if command == "doctor":
        return env.doctor(arguments)
    if command == "compilemessages":
        return env.execute(
            [
                "env",
                "WEBLATE_ADD_APPS=weblate.billing,weblate.legal",
                "weblate",
                "compilemessages",
                *arguments,
            ]
        )
    if command == "check":
        return env.execute(["weblate", "check", *arguments])
    if command == "exec":
        return env.execute(arguments)
    # Explicit Compose escape hatch; project-wide commands affect both profiles.
    return env.call(*arguments)


def command_arguments(
    parser: argparse.ArgumentParser, command: str, arguments: list[str]
) -> list[str]:
    if command == "destroy":
        if arguments != ["--yes"]:
            parser.error(
                "destroy requires --yes and removes the selected environment's volumes"
            )
    elif command in {"exec", "compose"}:
        if not arguments:
            parser.error("a command is required after --")
    elif command == "urls":
        if arguments not in ([], ["--json"]):
            parser.error("urls only accepts --json")
    elif command == "doctor":
        if arguments not in ([], ["--browser"]):
            parser.error("doctor only accepts --browser")
    elif command == "browser-test":
        browser_parser = argparse.ArgumentParser(prog="browser-test")
        browser_parser.add_argument("--target", action="append")
        browser_args, pytest_args = browser_parser.parse_known_args(arguments)
        arguments = [
            *(browser_args.target or ["weblate/trans/tests/test_selenium.py"]),
            *pytest_args,
        ]
    elif command == "verify":
        verify_parser = argparse.ArgumentParser(prog="verify")
        verify_parser.add_argument(
            "--check", choices=["lint", "types", "docs", "frontend"], action="append"
        )
        verify_parser.parse_args(arguments)
    elif command == "migration-test":
        if len(arguments) != 1 or not re.fullmatch(
            r"[0-9]+(?:\.[0-9]+)+", arguments[0]
        ):
            parser.error(
                "migration-test requires one release version, for example 5.10"
            )
    elif command not in {"logs", "check", "compilemessages", "test"} and arguments:
        parser.error("unexpected arguments")
    return arguments


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rundev", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--backend", choices=["devcontainer", "compose"])
    parser.add_argument("--profile", choices=["tests", "app"])
    parser.add_argument(
        "--all", action="store_true", help="Manage both profiles (stop, logs, destroy)"
    )
    parser.add_argument("command", nargs="?", default="up")
    parser.add_argument("arguments", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    arguments = args.arguments
    if arguments[:1] == ["--"]:
        arguments = arguments[1:]
    commands = {
        "initialize",
        "up",
        "start",
        "restart",
        "test",
        "browser-test",
        "application-test",
        "verify",
        "migration-test",
        "bootstrap",
        "build",
        "stop",
        "destroy",
        "logs",
        "urls",
        "wait",
        "doctor",
        "check",
        "compilemessages",
        "exec",
        "compose",
    }
    if args.command not in commands:
        if not args.rundev:
            parser.error("unknown command")
        arguments = [args.command, *arguments]
        args.command = "compose"
    if args.all and args.command not in {"stop", "logs", "destroy"}:
        parser.error("--all only applies to stop, logs, and destroy")
    arguments = command_arguments(parser, args.command, arguments)
    root = Path(__file__).resolve().parent.parent
    if args.command == "initialize":
        initialize(root)
        return 0
    profile = args.profile or ("app" if args.rundev else "tests")
    backend = args.backend or ("compose" if args.rundev else "devcontainer")
    socket = podman_socket()
    initialize(root, podman=socket is not None)
    env = Environment(root, profile, backend, socket=socket)
    return dispatch(env, args.command, arguments, all_profiles=args.all)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f"Development environment failed: {error}", file=sys.stderr)
        sys.exit(
            error.returncode if isinstance(error, subprocess.CalledProcessError) else 1
        )
