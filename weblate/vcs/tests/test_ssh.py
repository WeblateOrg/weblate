# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import os
import shutil
import subprocess  # ruff: ignore[suspicious-subprocess-import]
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from time import time
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest import skipUnless
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.test.utils import override_settings

from weblate.trans.tests.utils import get_test_file
from weblate.utils.apps import check_data_writable
from weblate.utils.unittest import tempdir_setting
from weblate.vcs.ssh import (
    SSH_KEYSCAN_TIMEOUT,
    SSH_WRAPPER,
    STALE_WRAPPER_SECONDS,
    SSHWrapper,
    add_host_key,
    cleanup_legacy_wrapper_dirs,
    cleanup_stale_wrapper_dirs,
    extract_url_host_port,
    get_host_key_entries,
    get_host_keys,
    has_host_key,
    is_known_hosts_name,
    remove_host_key,
    resolve_ssh_destination,
    ssh_file,
    ssh_wrapper_path,
)
from weblate.vcs.validation import repository_validation_deadline

if TYPE_CHECKING:
    from unittest.mock import Mock


TEST_HOSTS = get_test_file("known_hosts")


class SSHTest(TestCase):
    """Test for customized admin interface."""

    def test_keyscan_timeout_does_not_store_a_key(self) -> None:
        with (
            patch(
                "weblate.vcs.ssh.subprocess.run",
                side_effect=subprocess.TimeoutExpired(["ssh-keyscan"], 30),
            ) as run,
            patch("weblate.vcs.ssh.store_host_key_scan_result") as store,
            patch("weblate.vcs.ssh.messages.error") as error_message,
        ):
            add_host_key(None, "ssh.example", 2222)

        self.assertEqual(run.call_args.kwargs["timeout"], SSH_KEYSCAN_TIMEOUT)
        store.assert_not_called()
        self.assertIn("timed out", error_message.call_args.args[1])

    def test_keyscan_uses_remaining_validation_time(self) -> None:
        for elapsed, expected_timeout in ((58, 2), (61, None)):
            with (
                self.subTest(elapsed=elapsed),
                patch("weblate.vcs.validation.monotonic", side_effect=[0, elapsed]),
                patch(
                    "weblate.vcs.ssh.subprocess.run",
                    side_effect=subprocess.TimeoutExpired(["ssh-keyscan"], 2),
                ) as run,
                patch("weblate.vcs.ssh.messages.error"),
                repository_validation_deadline(),
            ):
                add_host_key(None, "ssh.example", 2222)

            if expected_timeout is None:
                run.assert_not_called()
            else:
                self.assertEqual(run.call_args.kwargs["timeout"], expected_timeout)

    @tempdir_setting("DATA_DIR")
    def test_parse(self) -> None:
        self.assertEqual(check_data_writable(app_configs=None, databases=None), [])
        shutil.copy(TEST_HOSTS, os.path.join(settings.DATA_DIR, "ssh"))
        hosts = get_host_keys()
        self.assertEqual(len(hosts), 50)

    @skipUnless(shutil.which("ssh-keygen"), "ssh-keygen is required")
    @tempdir_setting("DATA_DIR")
    def test_existing_host_key_is_found_by_openssh(self) -> None:
        known_hosts = ssh_file("known_hosts")
        known_hosts.parent.mkdir(parents=True, exist_ok=True)
        line = Path(TEST_HOSTS).read_text(encoding="utf-8").splitlines()[0]
        known_hosts.write_text(
            line.replace("malo.debian.org", "[malo.debian.org]:2222", 1) + "\n"
        )

        self.assertTrue(has_host_key("malo.debian.org", 2222))
        self.assertFalse(has_host_key("malo.debian.org", 22))
        self.assertFalse(has_host_key("unknown.example", 2222))

    @tempdir_setting("DATA_DIR")
    def test_host_key_lookup_error_fails_closed(self) -> None:
        known_hosts = ssh_file("known_hosts")
        known_hosts.parent.mkdir(parents=True, exist_ok=True)
        known_hosts.write_text("invalid\n")
        with (
            patch("weblate.vcs.ssh.find_command", return_value="ssh-keygen"),
            patch("weblate.vcs.ssh.subprocess.run", side_effect=OSError("missing")),
        ):
            self.assertTrue(has_host_key("example.org", None))

    @tempdir_setting("DATA_DIR")
    def test_remove_host_key(self) -> None:
        known_hosts = ssh_file("known_hosts")
        known_hosts.parent.mkdir(parents=True, exist_ok=True)
        known_hosts.write_text(
            "\n".join(Path(TEST_HOSTS).read_text(encoding="utf-8").splitlines()[:2])
            + "\n",
            encoding="utf-8",
        )

        host_keys = get_host_key_entries()
        self.assertEqual(len(host_keys), 2)

        self.assertTrue(remove_host_key(None, host_keys[0]["id"]))

        remaining = get_host_key_entries()
        self.assertEqual(len(remaining), 1)
        self.assertNotEqual(remaining[0]["id"], host_keys[0]["id"])

    @tempdir_setting("CACHE_DIR")
    @tempdir_setting("DATA_DIR")
    def test_create_ssh_wrapper(self) -> None:
        self.assertEqual(check_data_writable(app_configs=None, databases=None), [])
        wrapper = SSHWrapper()
        filename = wrapper.filename
        wrapper.create()
        data = filename.read_text()
        self.assertEqual(filename.parent.parent, ssh_wrapper_path())
        self.assertTrue(filename.is_relative_to(Path(settings.CACHE_DIR)))
        self.assertIn(ssh_file("known_hosts").as_posix(), data)
        self.assertIn(ssh_file("id_rsa").as_posix(), data)
        self.assertIn(settings.DATA_DIR, data)
        self.assertTrue(os.access(filename, os.X_OK))
        # Second run should not touch the file
        timestamp = os.stat(filename).st_mtime
        wrapper.create()
        self.assertEqual(timestamp, os.stat(filename).st_mtime)

    @tempdir_setting("CACHE_DIR")
    @tempdir_setting("DATA_DIR")
    def test_create_ssh_wrapper_repairs_modified_file(self) -> None:
        wrapper = SSHWrapper()
        wrapper.create()
        filename = wrapper.filename
        expected = filename.read_bytes()
        filename.write_bytes(b"#!/bin/sh\nexit 1\n")

        wrapper.create()

        self.assertEqual(filename.read_bytes(), expected)
        self.assertTrue(os.access(filename, os.X_OK))

    @tempdir_setting("CACHE_DIR")
    @tempdir_setting("DATA_DIR")
    def test_ssh_wrapper_warning_configuration(self) -> None:
        if shutil.which("ssh") is None:
            self.skipTest("OpenSSH is not installed")

        wrapper = SSHWrapper()
        wrapper.create()
        result = subprocess.run(
            [wrapper.filename.as_posix(), "-G", "-T", "--", "git.example"],
            check=True,
            text=True,
            capture_output=True,
        )
        configuration = dict(line.split(" ", 1) for line in result.stdout.splitlines())

        self.assertEqual(configuration["hostname"], "git.example")
        self.assertEqual(configuration["ignoreunknown"], "WarnWeakCrypto")
        # Clients predating OpenSSH 10.1 ignore the unsupported option.
        if "warnweakcrypto" in configuration:
            # OpenSSH normalizes the no-pq-kex alias to no in its configuration dump.
            self.assertEqual(configuration["warnweakcrypto"], "no")

    @tempdir_setting("CACHE_DIR")
    @tempdir_setting("DATA_DIR")
    def test_create_ssh_wrapper_concurrently(self) -> None:
        wrapper = SSHWrapper()
        filename = wrapper.filename
        expected_content = wrapper.get_content("/usr/bin/ssh")
        worker_count = 4
        barrier = Barrier(worker_count)
        original_replace = os.replace
        replacements: list[tuple[str, bool, bool]] = []

        def synchronized_replace(source: str, destination: Path) -> None:
            replacements.append(
                (
                    Path(source).read_text(encoding="utf-8"),
                    os.access(source, os.X_OK),
                    destination.exists(),
                )
            )
            barrier.wait(timeout=10)
            original_replace(source, destination)

        def find_ssh(command: str) -> str | None:
            if command == "ssh":
                return "/usr/bin/ssh"
            return None

        with (
            patch("weblate.vcs.ssh.find_command", side_effect=find_ssh),
            patch("weblate.vcs.ssh.os.replace", side_effect=synchronized_replace),
            ThreadPoolExecutor(max_workers=worker_count) as executor,
        ):
            list(executor.map(lambda _index: wrapper.create(), range(worker_count)))

        self.assertEqual(
            replacements,
            [(expected_content, True, False)] * worker_count,
        )
        self.assertEqual(filename.read_text(encoding="utf-8"), expected_content)
        self.assertTrue(os.access(filename, os.X_OK))
        self.assertEqual(list(wrapper.path.iterdir()), [filename])

    @tempdir_setting("CACHE_DIR")
    @tempdir_setting("DATA_DIR")
    def test_create_ssh_wrapper_cleans_up_write_failure(self) -> None:
        wrapper = SSHWrapper()
        wrapper.path.mkdir(parents=True)
        with tempfile.NamedTemporaryFile(dir=wrapper.path) as temporary_handle:
            temporary = Path(temporary_handle.name)
            handle = MagicMock(name=temporary.as_posix())
            handle.name = temporary.as_posix()
            handle.write.side_effect = OSError
            context = MagicMock()
            context.__enter__.return_value = handle
            context.__exit__.side_effect = temporary_handle.__exit__

            with (
                patch("weblate.vcs.ssh.find_command", return_value="/usr/bin/ssh"),
                patch(
                    "weblate.vcs.ssh.tempfile.NamedTemporaryFile",
                    return_value=context,
                ),
                self.assertRaises(OSError),
            ):
                wrapper.create()

            self.assertFalse(temporary.exists())

    @tempdir_setting("CACHE_DIR")
    @tempdir_setting("DATA_DIR")
    @override_settings(SSH_EXTRA_ARGS="-oKexAlgorithms=+diffie-hellman-group1-sha1")
    def test_ssh_args(self) -> None:
        wrapper = SSHWrapper()
        filename = wrapper.filename
        wrapper.create()
        data = filename.read_text()
        self.assertIn(settings.SSH_EXTRA_ARGS, data)
        self.assertTrue(os.access(filename, os.X_OK))
        # Second run should not touch the file
        timestamp = os.stat(filename).st_mtime
        wrapper.create()
        self.assertEqual(timestamp, os.stat(filename).st_mtime)

    def test_resolve_effective_destination(self) -> None:
        result = SimpleNamespace(stdout="hostname effective.example\nport 2222\n")
        with (
            patch.object(SSH_WRAPPER, "create"),
            patch("weblate.vcs.ssh.subprocess.run", return_value=result) as run,
        ):
            destination = resolve_ssh_destination("alias.example", "git", None)

        self.assertEqual(destination, ("effective.example", 2222))
        self.assertEqual(
            run.call_args.args[0],
            [SSH_WRAPPER.filename.as_posix(), "-G", "--", "git@alias.example"],
        )

    def test_resolve_effective_destination_with_explicit_port(self) -> None:
        result = SimpleNamespace(stdout="hostname git.example\nport 2022\n")
        with (
            patch.object(SSH_WRAPPER, "create"),
            patch("weblate.vcs.ssh.subprocess.run", return_value=result) as run,
        ):
            destination = resolve_ssh_destination("git.example", None, 2022)

        self.assertEqual(destination, ("git.example", 2022))
        self.assertEqual(
            run.call_args.args[0],
            [
                SSH_WRAPPER.filename.as_posix(),
                "-G",
                "-p",
                "2022",
                "--",
                "git.example",
            ],
        )

    def test_resolve_effective_destination_uses_validation_deadline(self) -> None:
        with (
            patch.object(SSH_WRAPPER, "create"),
            patch("weblate.vcs.validation.monotonic", side_effect=[0, 58, 59]),
            patch(
                "weblate.vcs.ssh.subprocess.run",
                side_effect=subprocess.TimeoutExpired(["ssh", "-G"], 2),
            ) as run,
            repository_validation_deadline(),
            self.assertRaises(ValidationError) as raised,
        ):
            resolve_ssh_destination("git.example", None, None)

        self.assertEqual(run.call_args.kwargs["timeout"], 1)
        self.assertEqual(raised.exception.code, "ssh_destination_unresolved")

    def test_resolve_effective_destination_failure_with_detail(self) -> None:
        process_error = subprocess.CalledProcessError(
            255,
            ["ssh", "-G"],
            stderr="Invalid SSH configuration",
        )
        with (
            patch.object(SSH_WRAPPER, "create"),
            patch("weblate.vcs.ssh.subprocess.run", side_effect=process_error),
            self.assertRaises(ValidationError) as raised,
        ):
            resolve_ssh_destination("git.example", "git", None)

        self.assertEqual(raised.exception.code, "ssh_destination_unresolved_with_error")
        self.assertEqual(
            raised.exception.params, {"error": "Invalid SSH configuration"}
        )
        self.assertEqual(
            raised.exception.messages,
            [
                "Could not determine the effective SSH destination: Invalid SSH configuration"
            ],
        )

    def test_resolve_effective_destination_failure_without_detail(self) -> None:
        with (
            patch.object(SSH_WRAPPER, "create"),
            patch(
                "weblate.vcs.ssh.subprocess.run",
                return_value=SimpleNamespace(stdout=""),
            ),
            self.assertRaises(ValidationError) as raised,
        ):
            resolve_ssh_destination("git.example", "git", None)

        self.assertEqual(raised.exception.code, "ssh_destination_unresolved")
        self.assertEqual(
            raised.exception.messages,
            ["Could not determine the effective SSH destination."],
        )

    def test_allow_admin_ssh_proxy_routing(self) -> None:
        result = SimpleNamespace(
            stdout=(
                "hostname git.example\n"
                "port 22\n"
                "proxycommand nc internal.example 22\n"
                "proxyjump bastion.example\n"
            )
        )
        with (
            patch.object(SSH_WRAPPER, "create"),
            patch("weblate.vcs.ssh.subprocess.run", return_value=result),
        ):
            destination = resolve_ssh_destination("git.example", "git", None)

        self.assertEqual(destination, ("git.example", 22))

    @tempdir_setting("DATA_DIR")
    def test_cleanup_legacy_wrappers(self) -> None:
        legacy_wrapper_dir = ssh_file("bin-legacy-dir")
        legacy_wrapper_file = ssh_file("bin-legacy-file")
        persistent_file = ssh_file("known_hosts")

        legacy_wrapper_dir.mkdir(parents=True)
        legacy_wrapper_file.write_text("#!/bin/sh\n")
        persistent_file.write_text("example ssh-ed25519 AAAA\n")

        cleanup_legacy_wrapper_dirs()

        self.assertFalse(legacy_wrapper_dir.exists())
        self.assertFalse(legacy_wrapper_file.exists())
        self.assertTrue(persistent_file.exists())

    @tempdir_setting("CACHE_DIR")
    @tempdir_setting("DATA_DIR")
    def test_cleanup_stale_cached_wrappers(self) -> None:
        wrapper = SSHWrapper()
        wrapper.create()

        stale_wrapper_dir = ssh_wrapper_path("bin-stale")
        active_wrapper_dir = ssh_wrapper_path("bin-active")
        recent_wrapper_dir = ssh_wrapper_path("bin-recent")
        stale_wrapper_dir.mkdir(parents=True)
        active_wrapper_dir.mkdir(parents=True)
        recent_wrapper_dir.mkdir(parents=True)
        stale_wrapper_file = stale_wrapper_dir / "ssh"
        active_wrapper_file = active_wrapper_dir / "ssh"
        stale_wrapper_file.write_text("#!/bin/sh\n")
        active_wrapper_file.write_text("#!/bin/sh\n")

        expired_atime = time() - STALE_WRAPPER_SECONDS - 1
        os.utime(wrapper.path, (expired_atime, expired_atime))
        os.utime(stale_wrapper_dir, (expired_atime, expired_atime))
        os.utime(stale_wrapper_file, (expired_atime, expired_atime))
        os.utime(active_wrapper_dir, (expired_atime, expired_atime))

        cleanup_stale_wrapper_dirs()

        self.assertTrue(wrapper.path.exists())
        self.assertFalse(stale_wrapper_dir.exists())
        self.assertTrue(active_wrapper_dir.exists())
        self.assertTrue(recent_wrapper_dir.exists())

    def test_extract_url_host_port(self) -> None:
        self.assertEqual((None, None), extract_url_host_port(""))
        self.assertEqual((None, None), extract_url_host_port("http://"))
        self.assertEqual((None, None), extract_url_host_port("http:// invalid/url"))
        self.assertEqual((None, None), extract_url_host_port("ssh://["))
        self.assertEqual((None, None), extract_url_host_port("git@[::1:repo"))
        self.assertEqual((None, None), extract_url_host_port("netlo[cbGF0ZSLmiBzZWV"))
        self.assertEqual(
            ("github.com", None), extract_url_host_port("git@github.com:repo")
        )
        self.assertEqual(
            ("github.com", 1234), extract_url_host_port("git://github.com:1234/repo")
        )

    @tempdir_setting("DATA_DIR")
    def test_add_host_key_rejects_special_hostnames(self) -> None:
        for host in (
            "evil.example\u2028*",
            "evil.example\u0085other.example",
            "evil.example,other.example",
            "evil.example*",
            "[::1]",
        ):
            with (
                self.subTest(host=host),
                patch("weblate.vcs.ssh.subprocess.run") as run,
            ):
                self.assertFalse(is_known_hosts_name(host))
                add_host_key(None, host, 22)
                run.assert_not_called()
                self.assertFalse(ssh_file("known_hosts").exists())
        with patch("weblate.vcs.ssh.subprocess.run") as run:
            add_host_key(None, "safe.example", 22, host_key_alias="safe\u2028*")
            run.assert_not_called()
            self.assertFalse(ssh_file("known_hosts").exists())

    def test_known_hosts_literal_names(self) -> None:
        for host in ("example.com", "münchen.example", "::1", "-f", "[::1]:2222"):
            with self.subTest(host=host):
                self.assertTrue(is_known_hosts_name(host))

    @patch("weblate.vcs.ssh.subprocess.run")
    def test_add_host_key_separates_hostname_from_options(
        self, mocked_run: Mock
    ) -> None:
        mocked_run.return_value.stdout = ""
        mocked_run.return_value.stderr = ""

        add_host_key(None, "-f", 22)

        self.assertEqual(
            mocked_run.call_args.args[0], ["ssh-keyscan", "-p", "22", "--", "-f"]
        )
