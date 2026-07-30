import io
import os
import signal
import sys
import threading
import time

import pytest

import locker.process_runner as process_runner
from locker.error import CliRunError


class BlockingStream:
    def __init__(self):
        self.ready = threading.Event()
        self.stream = io.BytesIO()

    def set_value(self, value):
        self.stream = io.BytesIO(value)
        self.ready.set()

    def read(self, size=-1):
        self.ready.wait(timeout=2)
        return self.stream.read(size)

    def close(self):
        self.ready.set()
        self.stream.close()


class RequestSink:
    def __init__(self, process):
        self.process = process
        self.value = bytearray()

    def write(self, value):
        self.value.extend(value)
        return len(value)

    def flush(self):
        return None

    def close(self):
        self.process.finish(bytes(self.value))


class FakeProcess:
    pid = 4242

    def __init__(self, response=b'{"ok":true}', diagnostics=b"diagnostic"):
        self.response = response
        self.diagnostics = diagnostics
        self.stdout = BlockingStream()
        self.stderr = BlockingStream()
        self.stdin = RequestSink(self)
        self.exit_code = None
        self.request = None

    def finish(self, request):
        self.request = request
        self.stdout.set_value(self.response)
        self.stderr.set_value(self.diagnostics)
        self.exit_code = 0

    def poll(self):
        return self.exit_code

    def wait(self, timeout=None):
        return self.exit_code

    def kill(self):
        self.exit_code = -9
        self.stdout.set_value(b"")
        self.stderr.set_value(b"")


def _read_pid_file(path):
    try:
        value = path.read_text(encoding="ascii").strip()
        process_id = int(value)
    except (OSError, UnicodeError, ValueError):
        return None
    return process_id if process_id > 0 else None


def test_runner_uses_only_sdk_argv_and_separate_bounded_streams(monkeypatch):
    fake_process = FakeProcess(response=b'{"response":true}')
    captured = {}

    def fake_popen(command, **kwargs):
        captured["command"] = command
        captured["kwargs"] = kwargs
        return fake_process

    monkeypatch.setattr(process_runner.subprocess, "Popen", fake_popen)
    runner = process_runner.ProcessRunner()

    result = runner.run(
        "locker-test",
        b'{"secret_access_key":"stdin-only"}',  # locker:allow-secret -- stdin transport fixture
        timeout=2,
    )

    assert captured["command"] == process_runner._sdk_command("locker-test")
    assert "stdin-only" not in repr(captured)
    assert fake_process.request == b'{"secret_access_key":"stdin-only"}'  # locker:allow-secret
    assert result.stdout == b'{"response":true}'
    assert result.stderr == b"diagnostic"


def test_runner_strips_sdk_credentials_and_legacy_aliases(monkeypatch):
    fake_process = FakeProcess()
    captured = {}

    def fake_popen(command, **kwargs):
        captured["environment"] = kwargs["env"]
        return fake_process

    monkeypatch.setattr(process_runner.subprocess, "Popen", fake_popen)
    monkeypatch.setenv("LOCKER_ACCESS_KEY_ID", "canonical-access")
    monkeypatch.setenv("LOCKER_SECRET_ACCESS_KEY", "canonical-secret")
    monkeypatch.setenv("ACCESS_KEY_ID", "legacy-access")
    monkeypatch.setenv("SECRET_ACCESS_KEY", "legacy-secret")
    monkeypatch.setenv("LOCKER_ACCESS_KEY_SECRET", "older-secret")
    monkeypatch.setenv("ACCESS_KEY_SECRET", "oldest-secret")
    monkeypatch.setenv("LOCKER_CLI_PATH", "credential-free-but-sdk-owned")

    process_runner.ProcessRunner().run("locker-test", b"{}", timeout=2)

    environment = captured["environment"]
    assert "LOCKER_ACCESS_KEY_ID" not in environment
    assert "LOCKER_SECRET_ACCESS_KEY" not in environment
    assert "ACCESS_KEY_ID" not in environment
    assert "SECRET_ACCESS_KEY" not in environment
    assert "LOCKER_ACCESS_KEY_SECRET" not in environment
    assert "ACCESS_KEY_SECRET" not in environment
    assert "LOCKER_CLI_PATH" not in environment
    assert "LC_SECRET_TOKEN" not in process_runner.sanitized_environment(
        {"LC_SECRET_TOKEN": "must-not-pass"}
    )


def test_runner_rejects_oversized_stdout(monkeypatch):
    fake_process = FakeProcess(response=b"x" * 9, diagnostics=b"")
    monkeypatch.setattr(
        process_runner.subprocess,
        "Popen",
        lambda command, **kwargs: fake_process,
    )
    runner = process_runner.ProcessRunner(stdout_limit=16)

    with pytest.raises(CliRunError, match="size limit"):
        runner.run("locker-test", b"{}", timeout=2, stdout_limit=8)


def test_runner_rejects_invalid_limits_and_timeouts():
    with pytest.raises(ValueError, match="output limits"):
        process_runner.ProcessRunner(stdout_limit=True)
    runner = process_runner.ProcessRunner()
    for timeout in (True, float("inf"), float("nan"), 0):
        with pytest.raises(ValueError, match="timeout"):
            runner.run("locker-test", b"{}", timeout=timeout)
    with pytest.raises(ValueError, match="must not exceed"):
        process_runner.ProcessRunner(stdout_limit=process_runner.DEFAULT_STDOUT_LIMIT + 1)
    with pytest.raises(ValueError, match="must not exceed"):
        runner.run(
            "locker-test",
            b"{}",
            timeout=1,
            stdout_limit=process_runner.DEFAULT_STDOUT_LIMIT + 1,
        )


def test_linux_runner_uses_parent_death_wrapper_without_preexec(monkeypatch):
    monkeypatch.setattr(process_runner.sys, "platform", "linux")
    monkeypatch.setattr(process_runner.os, "getpid", lambda: 12345)

    command = process_runner._sdk_command("/opt/locker/bin/locker")

    assert len(command) == 7
    assert command[:3] == [os.path.realpath(sys.executable), "-I", "-c"]
    assert command[-3:] == ["12345", "/opt/locker/bin/locker", "sdk"]
    assert "prctl(1,signal.SIGKILL" in command[3]


@pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="Linux PR_SET_PDEATHSIG behavior",
)
def test_linux_runner_kills_cli_when_python_parent_dies(tmp_path):
    fixture = tmp_path / "sdk"
    pid_path = tmp_path / "locker.pid"
    fixture.write_text(
        """
import os
from pathlib import Path
import sys
import time

pid_path = Path(sys.stdin.buffer.read().decode("utf-8"))
pid_path.write_text(str(os.getpid()), encoding="ascii")
while True:
    time.sleep(1)
""".lstrip(),
        encoding="utf-8",
    )
    repository_root = os.path.dirname(os.path.dirname(process_runner.__file__))
    environment = dict(os.environ)
    existing_python_path = environment.get("PYTHONPATH")
    environment["PYTHONPATH"] = (
        repository_root
        if not existing_python_path
        else os.pathsep.join((repository_root, existing_python_path))
    )
    parent_code = (
        "import os,sys\n"
        "from locker.process_runner import ProcessRunner\n"
        "os.chdir(sys.argv[1])\n"
        "ProcessRunner().run(sys.executable,os.fsencode(sys.argv[2]),timeout=30)\n"
    )
    parent = process_runner.subprocess.Popen(
        [sys.executable, "-c", parent_code, str(tmp_path), str(pid_path)],
        stdin=process_runner.subprocess.DEVNULL,
        stdout=process_runner.subprocess.DEVNULL,
        stderr=process_runner.subprocess.PIPE,
        env=environment,
        start_new_session=True,
    )
    locker_pid = None
    try:
        ready_deadline = time.monotonic() + 5
        while locker_pid is None and time.monotonic() < ready_deadline:
            locker_pid = _read_pid_file(pid_path)
            if locker_pid is not None:
                break
            if parent.poll() is not None:
                diagnostics = parent.stderr.read().decode("utf-8", errors="replace")
                pytest.fail(f"process-runner parent exited before fixture startup: {diagnostics}")
            time.sleep(0.02)
        assert locker_pid is not None
        assert _process_exists(locker_pid)

        parent.kill()
        parent.wait(timeout=5)
        exit_deadline = time.monotonic() + 5
        while _process_exists(locker_pid) and time.monotonic() < exit_deadline:
            time.sleep(0.02)
        assert not _process_exists(locker_pid)
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait(timeout=5)
        if locker_pid is not None and _process_exists(locker_pid):
            os.kill(locker_pid, signal.SIGKILL)


def test_inflight_cancellation_kills_cli_process(tmp_path, monkeypatch):
    fixture = tmp_path / "sdk"
    pid_path = tmp_path / "locker.pid"
    fixture.write_text(
        """
import os
from pathlib import Path
import sys
import time

pid_path = Path(sys.stdin.buffer.read().decode("utf-8"))
pid_path.write_text(str(os.getpid()), encoding="ascii")
while True:
    time.sleep(1)
""".lstrip(),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    cancel_event = threading.Event()
    failures = []

    def invoke():
        try:
            process_runner.ProcessRunner().run(
                sys.executable,
                os.fsencode(pid_path),
                timeout=30,
                cancel_event=cancel_event,
            )
        except BaseException as run_error:
            failures.append(run_error)

    worker = threading.Thread(target=invoke)
    worker.start()
    locker_pid = None
    try:
        ready_deadline = time.monotonic() + 5
        while locker_pid is None and time.monotonic() < ready_deadline:
            locker_pid = _read_pid_file(pid_path)
            if locker_pid is not None:
                break
            if not worker.is_alive():
                pytest.fail(f"runner exited before fixture startup: {failures!r}")
            time.sleep(0.02)
        assert locker_pid is not None
        assert _process_exists(locker_pid)

        cancel_event.set()
        worker.join(timeout=5)
        assert not worker.is_alive()
        assert len(failures) == 1
        assert isinstance(failures[0], CliRunError)
        assert failures[0].kind == "cancelled"

        exit_deadline = time.monotonic() + 5
        while _process_exists(locker_pid) and time.monotonic() < exit_deadline:
            time.sleep(0.02)
        assert not _process_exists(locker_pid)
    finally:
        cancel_event.set()
        worker.join(timeout=5)
        if locker_pid is not None and _process_exists(locker_pid):
            os.kill(locker_pid, signal.SIGKILL)


def test_runner_kills_descendant_after_direct_parent_exits(tmp_path, monkeypatch):
    fixture = tmp_path / "sdk"
    pid_path = tmp_path / "descendant.pid"
    fixture.write_text(
        """
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

if len(sys.argv) == 2 and sys.argv[1] == "child":
    if os.name != "nt":
        signal.signal(signal.SIGTERM, lambda *_: None)
    while True:
        time.sleep(1)

if len(sys.argv) != 1:
    raise SystemExit(90)

pid_path = Path(sys.stdin.buffer.read().decode("utf-8"))
if os.name == "nt":
    import msvcrt

    for stream in (sys.stdout, sys.stderr):
        os.set_handle_inheritable(msvcrt.get_osfhandle(stream.fileno()), True)
child = subprocess.Popen(
    [sys.executable, __file__, "child"],
    stdin=subprocess.DEVNULL,
    stdout=sys.stdout,
    stderr=sys.stderr,
    close_fds=False,
)
pid_path.write_text(str(child.pid), encoding="ascii")
os._exit(0)
""".lstrip(),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    with pytest.raises(CliRunError, match="timed out"):
        process_runner.ProcessRunner().run(
            sys.executable,
            os.fsencode(pid_path),
            timeout=0.4,
        )

    descendant_pid = None
    ready_deadline = time.monotonic() + 1
    while descendant_pid is None and time.monotonic() < ready_deadline:
        descendant_pid = _read_pid_file(pid_path)
        if descendant_pid is None:
            time.sleep(0.02)
    assert descendant_pid is not None
    deadline = time.monotonic() + 3
    while _process_exists(descendant_pid) and time.monotonic() < deadline:
        time.sleep(0.02)
    try:
        assert not _process_exists(descendant_pid)
    finally:
        if _process_exists(descendant_pid):
            if os.name == "nt":
                _terminate_windows_process(descendant_pid)
            else:
                os.kill(descendant_pid, signal.SIGKILL)


def _terminate_windows_process(process_id):
    import ctypes

    process_terminate = 0x0001
    handle = ctypes.windll.kernel32.OpenProcess(  # type: ignore[attr-defined]
        process_terminate,
        False,
        process_id,
    )
    if not handle:
        return
    try:
        ctypes.windll.kernel32.TerminateProcess(  # type: ignore[attr-defined]
            handle,
            1,
        )
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)  # type: ignore[attr-defined]


def _process_exists(process_id):
    if os.name != "nt":
        try:
            os.kill(process_id, 0)
        except ProcessLookupError:
            return False
        if sys.platform.startswith("linux"):
            try:
                state = os.path.join("/proc", str(process_id), "stat")
                with open(state, encoding="ascii") as status_file:
                    status = status_file.read()
                if status.rsplit(")", 1)[1].strip().startswith(("Z", "X", "x")):
                    return False
            except FileNotFoundError:
                # The process exited between kill(pid, 0) and the /proc read.
                return False
            except (OSError, IndexError):
                pass
        return True

    import ctypes
    from ctypes import wintypes

    process_query_limited_information = 0x1000
    still_active = 259
    handle = ctypes.windll.kernel32.OpenProcess(  # type: ignore[attr-defined]
        process_query_limited_information,
        False,
        process_id,
    )
    if not handle:
        return False
    try:
        exit_code = wintypes.DWORD()
        if not ctypes.windll.kernel32.GetExitCodeProcess(  # type: ignore[attr-defined]
            handle,
            ctypes.byref(exit_code),
        ):
            return False
        return exit_code.value == still_active
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)  # type: ignore[attr-defined]
