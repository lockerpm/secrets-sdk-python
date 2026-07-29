"""Bounded, process-tree-safe stdio transport for ``locker sdk``."""

from __future__ import annotations

import ctypes
import math
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any, BinaryIO, Dict, Optional, Protocol, Sequence, cast

from locker.error import BinaryInstallationError, CliRunError

DEFAULT_STDOUT_LIMIT = 20 << 20
DEFAULT_STDERR_LIMIT = 1 << 20
_READ_CHUNK_SIZE = 64 << 10
_TERMINATION_GRACE_SECONDS = 0.25
_PROCESS_REAP_TIMEOUT_SECONDS = 1.0
_IO_DRAIN_TIMEOUT_SECONDS = 1.0
_IO_CLOSE_TIMEOUT_SECONDS = 0.5
_LINUX_PARENT_DEATH_EXIT = 125
_LINUX_PARENT_DEATH_SETUP_EXIT = 126
_LINUX_PARENT_DEATH_WRAPPER = (
    "import ctypes,os,signal,sys\n"
    "expected_parent=int(sys.argv[1])\n"
    f"orphan_exit={_LINUX_PARENT_DEATH_EXIT}\n"
    f"setup_exit={_LINUX_PARENT_DEATH_SETUP_EXIT}\n"
    "if os.getppid()!=expected_parent: os._exit(orphan_exit)\n"
    "libc=ctypes.CDLL(None,use_errno=True)\n"
    "prctl=getattr(libc,'prctl',None)\n"
    "if prctl is None: os._exit(setup_exit)\n"
    "if prctl(1,signal.SIGKILL,0,0,0)!=0: os._exit(setup_exit)\n"
    "if os.getppid()!=expected_parent: os._exit(orphan_exit)\n"
    "os.execv(sys.argv[2],sys.argv[2:])\n"
)

_ENVIRONMENT_ALLOWLIST = {
    "ALL_PROXY",
    "APPDATA",
    "COMSPEC",
    "HOME",
    "HOMEDRIVE",
    "HOMEPATH",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "LANG",
    "LANGUAGE",
    "LC_ALL",
    "LC_CTYPE",
    "LOCALAPPDATA",
    "NO_PROXY",
    "PATH",
    "PATHEXT",
    "SSL_CERT_DIR",
    "SSL_CERT_FILE",
    "SYSTEMDRIVE",
    "SYSTEMROOT",
    "TEMP",
    "TMP",
    "TMPDIR",
    "USERPROFILE",
    "WINDIR",
    "XDG_CACHE_HOME",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
}


@dataclass(frozen=True)
class ProcessResult:
    stdout: bytes
    stderr: bytes
    exit_code: int
    duration_seconds: float


class _WinAPIFunction(Protocol):
    argtypes: list[Any]
    restype: Any

    def __call__(self, *args: Any) -> Any: ...


class _Kernel32(Protocol):
    CreateJobObjectW: _WinAPIFunction
    SetInformationJobObject: _WinAPIFunction
    AssignProcessToJobObject: _WinAPIFunction
    TerminateJobObject: _WinAPIFunction
    CloseHandle: _WinAPIFunction


class _WindowsCtypes(Protocol):
    def WinDLL(self, name: str, *, use_last_error: bool) -> _Kernel32: ...

    def WinError(self, code: int) -> OSError: ...

    def get_last_error(self) -> int: ...


class _BoundedReader(threading.Thread):
    def __init__(self, stream: BinaryIO, limit: int) -> None:
        super().__init__(daemon=True)
        self.stream = stream
        self.limit = limit
        self.buffer = bytearray()
        self.exceeded = threading.Event()
        self.failure: Optional[BaseException] = None

    def run(self) -> None:
        try:
            while True:
                chunk = self.stream.read(_READ_CHUNK_SIZE)
                if not chunk:
                    break
                remaining = self.limit - len(self.buffer)
                if remaining > 0:
                    self.buffer.extend(chunk[:remaining])
                if len(chunk) > remaining:
                    self.exceeded.set()
        except BaseException as read_error:
            self.failure = read_error


class _InputWriter(threading.Thread):
    def __init__(self, stream: BinaryIO, data: bytes) -> None:
        super().__init__(daemon=True)
        self.stream = stream
        self.data = data
        self.failure: Optional[BaseException] = None

    def run(self) -> None:
        try:
            self.stream.write(self.data)
            self.stream.flush()
        except (BrokenPipeError, OSError) as write_error:
            self.failure = write_error
        finally:
            try:
                self.stream.close()
            except OSError:
                pass


class _WindowsJob:
    _KILL_ON_JOB_CLOSE = 0x00002000
    _EXTENDED_LIMIT_INFORMATION = 9

    def __init__(self, process: subprocess.Popen) -> None:
        if sys.platform != "win32":
            raise OSError("Windows Job Objects are unavailable on this platform")

        from ctypes import wintypes

        windows_ctypes = cast(_WindowsCtypes, ctypes)

        class _IoCounters(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_ulonglong),
                ("WriteOperationCount", ctypes.c_ulonglong),
                ("OtherOperationCount", ctypes.c_ulonglong),
                ("ReadTransferCount", ctypes.c_ulonglong),
                ("WriteTransferCount", ctypes.c_ulonglong),
                ("OtherTransferCount", ctypes.c_ulonglong),
            ]

        class _BasicLimitInformation(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_longlong),
                ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class _ExtendedLimitInformation(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _BasicLimitInformation),
                ("IoInfo", _IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        kernel32 = windows_ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.AssignProcessToJobObject.argtypes = [
            wintypes.HANDLE,
            wintypes.HANDLE,
        ]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel32.TerminateJobObject.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        handle = kernel32.CreateJobObjectW(None, None)
        if not handle:
            raise windows_ctypes.WinError(windows_ctypes.get_last_error())
        information = _ExtendedLimitInformation()
        information.BasicLimitInformation.LimitFlags = self._KILL_ON_JOB_CLOSE
        if not kernel32.SetInformationJobObject(
            handle,
            self._EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(information),
            ctypes.sizeof(information),
        ):
            error = windows_ctypes.get_last_error()
            kernel32.CloseHandle(handle)
            raise windows_ctypes.WinError(error)

        process_handle = getattr(process, "_handle", None)
        if process_handle is None or not kernel32.AssignProcessToJobObject(
            handle,
            wintypes.HANDLE(int(process_handle)),
        ):
            error = windows_ctypes.get_last_error()
            kernel32.CloseHandle(handle)
            raise windows_ctypes.WinError(error)

        self._kernel32: _Kernel32 = kernel32
        self._handle: Any = handle

    def terminate(self) -> None:
        if self._handle:
            self._kernel32.TerminateJobObject(self._handle, 1)

    def close(self) -> None:
        if self._handle:
            self._kernel32.CloseHandle(self._handle)
            self._handle = None


class _ProcessTree:
    def __init__(self, process: subprocess.Popen) -> None:
        self.process_group_id = process.pid if os.name != "nt" else None
        self.windows_job = (
            _WindowsJob(process)
            if os.name == "nt" and getattr(process, "_handle", None) is not None
            else None
        )

    def terminate(self, process: subprocess.Popen) -> None:
        if self.windows_job is not None:
            self.windows_job.terminate()
        elif self.process_group_id is not None:
            self._terminate_posix_group(self.process_group_id)

        try:
            process.kill()
        except OSError:
            pass
        try:
            process.wait(timeout=_PROCESS_REAP_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            pass

    def close(self) -> None:
        if self.windows_job is not None:
            self.windows_job.close()

    @staticmethod
    def _terminate_posix_group(process_group_id: int) -> None:
        if sys.platform == "win32":
            raise OSError("POSIX process groups are unavailable on Windows")

        try:
            os.killpg(process_group_id, signal.SIGTERM)
        except ProcessLookupError:
            return

        grace_deadline = time.monotonic() + _TERMINATION_GRACE_SECONDS
        while time.monotonic() < grace_deadline:
            try:
                os.killpg(process_group_id, 0)
            except ProcessLookupError:
                return
            time.sleep(0.01)

        try:
            os.killpg(
                process_group_id,
                signal.SIGKILL,
            )
        except ProcessLookupError:
            pass


def sanitized_environment(
    source: Optional[Dict[str, str]] = None,
) -> Dict[str, str]:
    """Return only OS/runtime variables required by the standalone Go CLI."""

    values = os.environ if source is None else source
    result = {}
    for name, value in values.items():
        upper_name = name.upper()
        if upper_name in _ENVIRONMENT_ALLOWLIST:
            result[name] = value
    return result


def _sdk_command(binary_path: str) -> Sequence[str]:
    direct_command: Sequence[str] = [binary_path, "sdk"]
    if not sys.platform.startswith("linux"):
        return direct_command

    # ``preexec_fn`` is unsafe in a multithreaded Python host. Start a clean,
    # isolated interpreter instead; it installs PR_SET_PDEATHSIG, closes the
    # fork/exec race by checking the expected parent both before and after
    # prctl(), then replaces itself with the exact absolute Locker executable.
    python_executable = os.path.realpath(sys.executable)
    if not os.path.isabs(python_executable) or not os.path.isfile(python_executable):
        raise BinaryInstallationError(
            "Python executable is unavailable for Linux Locker CLI process isolation"
        )
    return [
        python_executable,
        "-I",
        "-c",
        _LINUX_PARENT_DEATH_WRAPPER,
        str(os.getpid()),
        binary_path,
        "sdk",
    ]


def _raise_if_cancelled(cancel_event: Any) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise CliRunError(
            "Locker SDK request was cancelled",
            should_retry=False,
            kind="cancelled",
        )


class ProcessRunner:
    def __init__(
        self,
        *,
        stdout_limit: int = DEFAULT_STDOUT_LIMIT,
        stderr_limit: int = DEFAULT_STDERR_LIMIT,
    ) -> None:
        if any(
            not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0
            for limit in (stdout_limit, stderr_limit)
        ):
            raise ValueError("process output limits must be positive")
        if stdout_limit > DEFAULT_STDOUT_LIMIT:
            raise ValueError(f"stdout_limit must not exceed {DEFAULT_STDOUT_LIMIT} bytes")
        self.stdout_limit = stdout_limit
        self.stderr_limit = stderr_limit

    def run(
        self,
        binary_path: str,
        request: bytes,
        timeout: float,
        *,
        stdout_limit: Optional[int] = None,
        cancel_event: Any = None,
    ) -> ProcessResult:
        if (
            not isinstance(timeout, (int, float))
            or isinstance(timeout, bool)
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ValueError("timeout must be positive")
        if stdout_limit is not None and (
            not isinstance(stdout_limit, int) or isinstance(stdout_limit, bool) or stdout_limit <= 0
        ):
            raise ValueError("stdout_limit must be a positive integer")
        if stdout_limit is not None and stdout_limit > DEFAULT_STDOUT_LIMIT:
            raise ValueError(f"stdout_limit must not exceed {DEFAULT_STDOUT_LIMIT} bytes")
        if cancel_event is not None and not callable(getattr(cancel_event, "is_set", None)):
            raise ValueError("cancel_event must provide is_set()")
        _raise_if_cancelled(cancel_event)
        selected_stdout_limit = min(
            DEFAULT_STDOUT_LIMIT,
            self.stdout_limit,
            self.stdout_limit if stdout_limit is None else stdout_limit,
        )
        command = _sdk_command(binary_path)
        creation_flags = 0
        popen_options: Dict[str, Any] = {}
        if os.name == "nt":
            creation_flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            creation_flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0)
        else:
            popen_options["start_new_session"] = True

        started = time.monotonic()
        try:
            # This is the final cooperative cancellation gate before any
            # executable is created. Binary resolution and request encoding can
            # both take measurable time, so checking only at the public client
            # boundary is insufficient.
            _raise_if_cancelled(cancel_event)
            process = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                shell=False,
                close_fds=True,
                env=sanitized_environment(),
                creationflags=creation_flags,
                bufsize=0,
                **popen_options,
            )
        except FileNotFoundError as spawn_error:
            raise BinaryInstallationError("Locker CLI binary could not be started") from spawn_error
        except OSError as spawn_error:
            raise CliRunError("Locker CLI protocol process could not be started") from spawn_error

        try:
            process_tree = _ProcessTree(process)
        except OSError as isolation_error:
            try:
                process.kill()
                process.wait(timeout=_PROCESS_REAP_TIMEOUT_SECONDS)
            except (OSError, subprocess.SubprocessError):
                pass
            raise CliRunError(
                "Locker CLI protocol process isolation could not be initialized"
            ) from isolation_error

        assert process.stdin is not None
        assert process.stdout is not None
        assert process.stderr is not None
        stdout_reader = _BoundedReader(
            cast(BinaryIO, process.stdout),
            selected_stdout_limit,
        )
        stderr_reader = _BoundedReader(
            cast(BinaryIO, process.stderr),
            self.stderr_limit,
        )
        input_writer = _InputWriter(cast(BinaryIO, process.stdin), request)
        stdout_reader.start()
        stderr_reader.start()
        input_writer.start()

        deadline = started + timeout
        io_complete = False
        try:
            exit_code = self._wait_bounded(
                process,
                stdout_reader,
                stderr_reader,
                deadline,
                cancel_event,
            )
            process_tree.terminate(process)
        except BaseException:
            process_tree.terminate(process)
            raise
        finally:
            io_complete = self._join_io_threads(
                process,
                input_writer,
                stdout_reader,
                stderr_reader,
            )
            process_tree.close()

        duration = time.monotonic() - started
        if not io_complete:
            raise CliRunError("Unable to drain Locker CLI protocol streams")
        if stdout_reader.exceeded.is_set():
            raise CliRunError("Locker CLI protocol response exceeds the size limit")
        if stderr_reader.exceeded.is_set():
            raise CliRunError("Locker CLI diagnostics exceed the size limit")
        if stdout_reader.failure is not None or stderr_reader.failure is not None:
            raise CliRunError("Unable to read Locker CLI protocol output")
        if input_writer.failure is not None and exit_code == 0:
            raise CliRunError("Unable to send the Locker CLI protocol request")
        return ProcessResult(
            stdout=bytes(stdout_reader.buffer),
            stderr=bytes(stderr_reader.buffer),
            exit_code=exit_code,
            duration_seconds=duration,
        )

    def _wait_bounded(
        self,
        process: subprocess.Popen,
        stdout_reader: _BoundedReader,
        stderr_reader: _BoundedReader,
        deadline: float,
        cancel_event: Any,
    ) -> int:
        while True:
            _raise_if_cancelled(cancel_event)
            if stdout_reader.exceeded.is_set():
                raise CliRunError("Locker CLI protocol response exceeds the size limit")
            if stderr_reader.exceeded.is_set():
                raise CliRunError("Locker CLI diagnostics exceed the size limit")
            exit_code = process.poll()
            if (
                exit_code is not None
                and not stdout_reader.is_alive()
                and not stderr_reader.is_alive()
            ):
                return exit_code
            if time.monotonic() >= deadline:
                raise CliRunError(
                    "Locker CLI protocol request timed out",
                    should_retry=True,
                )
            time.sleep(0.01)

    @staticmethod
    def _join_io_threads(
        process: subprocess.Popen,
        input_writer: _InputWriter,
        stdout_reader: _BoundedReader,
        stderr_reader: _BoundedReader,
    ) -> bool:
        threads = (input_writer, stdout_reader, stderr_reader)
        deadline = time.monotonic() + _IO_DRAIN_TIMEOUT_SECONDS
        for thread in threads:
            thread.join(timeout=max(0.0, deadline - time.monotonic()))

        if any(thread.is_alive() for thread in threads):
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            close_deadline = time.monotonic() + _IO_CLOSE_TIMEOUT_SECONDS
            for thread in threads:
                thread.join(
                    timeout=max(
                        0.0,
                        close_deadline - time.monotonic(),
                    )
                )

        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        return not any(thread.is_alive() for thread in threads)
