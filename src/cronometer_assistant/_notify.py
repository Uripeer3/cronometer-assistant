"""Handle clicks on a Cronometer login notification independently of the server."""

import errno
import hashlib
import html
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path


def _systemd_user_unit() -> str | None:
    """Return the active systemd user .service unit name, if running inside one."""
    try:
        cgroup = Path("/proc/self/cgroup").read_text(encoding="utf-8")
    except OSError:
        return None
    for line in cgroup.splitlines():
        path = line.rsplit(":", 1)[-1]
        unit = path.rsplit("/", 1)[-1]
        if "user@" in path and unit.endswith(".service") and not unit.startswith("user@"):
            return unit
    return None


def _terminal_command(command: str) -> list[str] | None:
    bash = shutil.which("bash")
    env = shutil.which("env")
    rcfile = Path(__file__).with_name("_login.bash")
    if not bash or not env or not rcfile.is_file():
        return None
    for name, args in (
        ("ptyxis", ["--"]),
        ("gnome-terminal", ["--"]),
        ("kgx", ["--"]),
        ("konsole", ["-e"]),
        ("x-terminal-emulator", ["-e"]),
        ("xterm", ["-e"]),
    ):
        if terminal := shutil.which(name):
            argv = [
                terminal,
                *args,
                env,
                f"CRONOMETER_LOGIN={command}",
                bash,
                "--rcfile",
                str(rcfile),
                "-i",
            ]
            # A service restart kills the whole cgroup. Launch the terminal in its
            # own unit, also restoring the display variables stripped by the tunnel.
            if _systemd_user_unit() or not (os.getenv("WAYLAND_DISPLAY") or os.getenv("DISPLAY")):
                runner = shutil.which("systemd-run")
                if not runner:
                    return None
                return [
                    runner,
                    "--user",
                    "--collect",
                    "--service-type=exec",
                    "--expand-environment=no",
                    "--",
                    *argv,
                ]
            return argv
    return None


def _launch(terminal: list[str], token: str | None) -> None:
    env = os.environ.copy()
    if token:
        env["XDG_ACTIVATION_TOKEN"] = token
    if Path(terminal[0]).name == "systemd-run":
        if token:
            terminal = [terminal[0], "--setenv=XDG_ACTIVATION_TOKEN", *terminal[1:]]
        subprocess.run(terminal, env=env, check=True, timeout=10)
    else:
        os.execve(terminal[0], terminal, env)


def _wait_for_click(
    options: list[str], title: str
) -> tuple[subprocess.CompletedProcess[str], str | None]:
    # "default" handles clicks on the notification body. Keep the optional
    # Wayland token separate from stdout regardless of libnotify's write order.
    action = ["--action=default=Open terminal", title, "Click to open Terminal and reconnect."]
    with tempfile.TemporaryFile() as token:
        fd = token.fileno()
        result = subprocess.run(
            [*options, f"--activation-token-fd={fd}", *action],
            pass_fds=(fd,),
            stdout=subprocess.PIPE,
            text=True,
        )
        if result.returncode == 0:
            token.seek(0)
            return result, os.fsdecode(token.read().strip()) or None
    if result.returncode > 0:
        # Older notify-send may support actions but not activation tokens.
        result = subprocess.run([*options, *action], stdout=subprocess.PIPE, text=True)
    return result, None


def notify(notifier: str, command: str) -> None:
    options = [
        notifier,
        "--app-name=Cronometer Assistant",
        "--hint=string:x-canonical-private-synchronous:cronometer-assistant-auth",
    ]
    title = "Cronometer session expired"
    terminal = _terminal_command(command)
    try:
        if terminal:
            result, token = _wait_for_click(options, title)
            if result.returncode < 0:
                return  # Terminated by a signal. Do not post another notification.
            if result.returncode == 0:
                if "default" in result.stdout.splitlines():
                    _launch(terminal, token)
                return
    except (OSError, subprocess.SubprocessError):
        pass

    # No supported terminal, failed launch, or notify-send without action support.
    try:
        subprocess.run([*options, title, html.escape(command, quote=False)], timeout=5)
    except (OSError, subprocess.SubprocessError):
        pass


def main(notifier: str, command: str) -> None:
    # Hold one Linux abstract socket per user and command while waiting. This
    # also covers parallel CLI checks. The kernel releases it on exit or exec.
    key = hashlib.sha256(os.fsencode(command)).hexdigest()
    try:
        lock = socket.socket(socket.AF_UNIX)
    except OSError:
        # Sandboxes may not allow local sockets. Still try the desktop.
        return notify(notifier, command)
    with lock:
        try:
            lock.bind(f"\0cronometer-assistant-{os.getuid()}-{key}")
        except OSError as error:
            if error.errno == errno.EADDRINUSE:
                return
        notify(notifier, command)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
