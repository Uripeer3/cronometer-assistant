"""Tests for the desktop session-expiry notification."""

import errno
import os
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from cronometer_assistant import _notify


def _click_with_token(argv, *, pass_fds, **kwargs):
    (fd,) = pass_fds
    assert fd > 2 and f"--activation-token-fd={fd}" in argv
    os.write(fd, b"mock-token\n")
    return subprocess.CompletedProcess(argv, 0, "debug output\ndefault\n")


class NotificationTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("bash") and hasattr(os, "openpty"), "requires a Bash tty")
    def test_prompt_waits_for_enter(self):
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                self._check_prompt(cancel)

    def _check_prompt(self, cancel):
        def read_until(expected):
            output = b""
            while expected not in output:
                self.assertTrue(select.select([master], [], [], 3)[0], output)
                output += os.read(master, 1024)
            return output

        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "signed in"
            master, slave = os.openpty()
            self.addCleanup(os.close, master)
            self.addCleanup(os.close, slave)
            Path(tmp, ".bashrc").write_text("""
                init_prompt() {
                    PS1="regular> "
                    if [[ ! -v initialized ]]; then
                        initialized=1
                        PROMPT_COMMAND+=(late_hook)
                    fi
                }
                late_hook() { :; }
                PROMPT_COMMAND=init_prompt
            """)
            history = Path(tmp, ".bash_history")
            history.write_text("echo previous\n")
            command = "echo yes > 'signed in'"
            rcfile = Path(_notify.__file__).with_name("_login.bash")
            with subprocess.Popen(
                ["bash", "--rcfile", str(rcfile), "-i"],
                cwd=tmp,
                env={
                    "HOME": tmp,
                    "TERM": "dumb",
                    "PATH": os.environ["PATH"],
                    "CRONOMETER_LOGIN": command,
                },
                stdin=slave,
                stdout=slave,
                stderr=slave,
            ) as shell:
                try:
                    read_until(b"regular> " + command.encode())
                    self.assertFalse(marker.exists())
                    if cancel:
                        shell.send_signal(signal.SIGINT)
                    else:
                        os.write(master, b"\n")
                    self.assertNotIn(b"command not found", read_until(b"regular> "))
                    os.write(master, b"declare -p PROMPT_COMMAND\n")
                    hooks = read_until(b"regular> ")
                    self.assertIn(b"late_hook", hooks)
                    self.assertNotIn(b"_cronometer_prefill", hooks)
                    os.write(
                        master, b'test -z "${CRONOMETER_LOGIN+x}" && history -w || exit 1\nexit\n'
                    )
                    self.assertEqual(shell.wait(timeout=5), 0)
                    entries = history.read_text().splitlines()
                    self.assertIn("echo previous", entries)
                    if cancel:
                        self.assertFalse(marker.exists())
                        self.assertNotIn(command, entries)
                    else:
                        self.assertEqual(marker.read_text(), "yes\n")
                        self.assertIn(command, entries)
                finally:
                    shell.kill()

    def test_click_opens_ptyxis_with_the_original_command(self):
        command = "login --session '/tmp/a & b/session.json' && systemctl --user restart test"
        with (
            mock.patch.dict(os.environ, {"WAYLAND_DISPLAY": "wayland-0"}),
            mock.patch.object(_notify, "_systemd_user_unit", return_value=None),
            mock.patch.object(_notify.shutil, "which", side_effect=lambda name: "/bin/" + name),
            mock.patch.object(_notify.subprocess, "run") as run,
            mock.patch.object(_notify.os, "execve") as launch,
        ):
            run.side_effect = _click_with_token
            _notify.notify("notify-send", command)
            self.assertIn("--action=default=Open terminal", run.call_args.args[0])
            self.assertEqual(
                run.call_args.args[0][-2:],
                ["Cronometer session expired", "Click to open Terminal and reconnect."],
            )
            launch.assert_called_once()
            self.assertEqual(launch.call_args.args[2]["XDG_ACTIVATION_TOKEN"], "mock-token")
            argv = launch.call_args.args[1]
            self.assertEqual(argv[:3], ["/bin/ptyxis", "--", "/bin/env"])
            self.assertEqual(argv[3], f"CRONOMETER_LOGIN={command}")
            self.assertEqual(argv[4:6], ["/bin/bash", "--rcfile"])
            self.assertTrue(Path(argv[6]).is_file())
            self.assertEqual(argv[7], "-i")

    def test_tunnel_uses_desktop_environment_without_shell_expansion(self):
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(_notify, "_systemd_user_unit", return_value=None),
            mock.patch.object(_notify.shutil, "which", side_effect=lambda name: "/bin/" + name),
        ):
            argv = _notify._terminal_command("login --session '/tmp/$example'")
            self.assertEqual(
                argv[:7],
                [
                    "/bin/systemd-run",
                    "--user",
                    "--collect",
                    "--service-type=exec",
                    "--expand-environment=no",
                    "--",
                    "/bin/ptyxis",
                ],
            )
            self.assertIn("CRONOMETER_LOGIN=login --session '/tmp/$example'", argv)

    def test_dismissal_does_not_open_a_terminal(self):
        with (
            mock.patch.object(_notify, "_terminal_command", return_value=["terminal"]),
            mock.patch.object(_notify.subprocess, "run") as run,
            mock.patch.object(_notify.os, "execve") as launch,
        ):
            run.return_value = subprocess.CompletedProcess([], 0, "")
            _notify.notify("notify-send", "login")
            run.assert_called_once()
            launch.assert_not_called()

    def test_plain_notification_without_terminal_or_action_support(self):
        for terminal in (None, ["terminal"]):
            with (
                self.subTest(terminal=terminal),
                mock.patch.object(_notify, "_terminal_command", return_value=terminal),
                mock.patch.object(_notify.subprocess, "run") as run,
            ):
                run.return_value = subprocess.CompletedProcess([], 1, "")
                _notify.notify("notify-send", "login && restart")
                self.assertEqual(run.call_count, 3 if terminal else 1)
                self.assertEqual(run.call_args.args[0][-1], "login &amp;&amp; restart")

    def test_service_with_display_launches_separate_unit_and_forwards_focus(self):
        with (
            mock.patch.dict(os.environ, {"DISPLAY": ":0"}),
            mock.patch.object(_notify, "_systemd_user_unit", return_value="test.service"),
            mock.patch.object(_notify.shutil, "which", side_effect=lambda name: "/bin/" + name),
            mock.patch.object(_notify.subprocess, "run") as run,
        ):
            run.side_effect = lambda argv, **kw: (
                _click_with_token(argv, **kw) if "pass_fds" in kw else None
            )
            _notify.notify("notify-send", "login")
            self.assertEqual(run.call_args.args[0][0], "/bin/systemd-run")
            self.assertIn("--setenv=XDG_ACTIVATION_TOKEN", run.call_args.args[0])
            self.assertEqual(run.call_args.kwargs["env"]["XDG_ACTIVATION_TOKEN"], "mock-token")
            self.assertTrue(run.call_args.kwargs["check"])

    def test_no_display_requires_systemd_runner(self):
        programs = {name: "/bin/" + name for name in ("bash", "env", "konsole")}
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(_notify, "_systemd_user_unit", return_value=None),
            mock.patch.object(_notify.shutil, "which", side_effect=programs.get),
        ):
            self.assertIsNone(_notify._terminal_command("login"))
            os.environ["DISPLAY"] = ":0"
            self.assertEqual(_notify._terminal_command("login")[:2], ["/bin/konsole", "-e"])
            with mock.patch.object(Path, "is_file", return_value=False):
                self.assertIsNone(_notify._terminal_command("login"))

    def test_failed_launcher_shows_plain_command(self):
        for failure in (OSError(), subprocess.CalledProcessError(1, "systemd-run")):
            with (
                self.subTest(failure=failure),
                mock.patch.object(_notify, "_terminal_command", return_value=["systemd-run"]),
                mock.patch.object(_notify.subprocess, "run") as run,
            ):
                run.side_effect = [subprocess.CompletedProcess([], 0, "default\n"), failure, None]
                _notify.notify("notify-send", "login")
                self.assertEqual(run.call_args.args[0][-1], "login")

    def test_older_notify_send_can_open_terminal_without_focus_token(self):
        with (
            mock.patch.object(_notify, "_terminal_command", return_value=["terminal"]),
            mock.patch.object(_notify.subprocess, "run") as run,
            mock.patch.object(_notify, "_launch") as launch,
        ):
            run.side_effect = [
                subprocess.CompletedProcess([], 1, ""),
                subprocess.CompletedProcess([], 0, "default\n"),
            ]
            _notify.notify("notify-send", "login")
            self.assertFalse(
                any(arg.startswith("--activation-token-fd") for arg in run.call_args.args[0])
            )
            launch.assert_called_once_with(["terminal"], None)

    def test_signal_does_not_trigger_retry_or_fallback(self):
        with (
            mock.patch.object(_notify, "_terminal_command", return_value=["terminal"]),
            mock.patch.object(_notify.subprocess, "run") as run,
        ):
            run.return_value = subprocess.CompletedProcess([], -signal.SIGTERM, "")
            _notify.notify("notify-send", "login")
            run.assert_called_once()

    def test_direct_exec_failure_falls_back_to_plain_command(self):
        with (
            mock.patch.object(_notify, "_terminal_command", return_value=["terminal"]),
            mock.patch.object(_notify.subprocess, "run") as run,
            mock.patch.object(_notify.os, "execve", side_effect=OSError()),
        ):
            run.return_value = subprocess.CompletedProcess([], 0, "default\n")
            _notify.notify("notify-send", "login")
            self.assertEqual(run.call_count, 2)
            self.assertEqual(run.call_args.args[0][-1], "login")

    @unittest.skipUnless(sys.platform == "linux", "Linux abstract Unix socket")
    def test_waiting_lock_is_released_after_notification(self):
        try:
            with socket.socket(socket.AF_UNIX) as probe:
                probe.bind(b"")
        except OSError as exc:
            self.skipTest(str(exc))
        command = f"test-login-{os.getpid()}"
        with mock.patch.object(_notify, "notify") as notify:

            def nested_check(notifier, cmd):
                notify.side_effect = None
                _notify.main(notifier, cmd)

            notify.side_effect = nested_check
            _notify.main("notify-send", command)
            notify.assert_called_once()
            _notify.main("notify-send", command)
            self.assertEqual(notify.call_count, 2)

    def test_socket_unavailable_still_notifies(self):
        with (
            mock.patch.object(_notify.socket, "socket", side_effect=OSError()),
            mock.patch.object(_notify, "notify") as notify,
        ):
            _notify.main("notify-send", "login")
            notify.assert_called_once_with("notify-send", "login")

    def test_duplicate_waiting_notification_is_skipped(self):
        with (
            mock.patch.object(_notify.socket, "socket") as socket,
            mock.patch.object(_notify, "notify") as notify,
        ):
            lock = socket.return_value
            lock.bind.side_effect = [None, OSError(errno.EADDRINUSE, "in use")]
            _notify.main("notify-send", "login")
            _notify.main("notify-send", "login")
            self.assertEqual(lock.bind.call_args_list[0], lock.bind.call_args_list[1])
            notify.assert_called_once_with("notify-send", "login")
