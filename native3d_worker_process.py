"""Own a worker and its children for the lifetime of one Native3D operation."""
import os
import signal
import subprocess
import time


if os.name == 'nt':
    import ctypes as C
    from ctypes import wintypes as W

    class BasicLimits(C.Structure):
        _fields_ = [
            ('PerProcessUserTimeLimit', C.c_int64), ('PerJobUserTimeLimit', C.c_int64),
            ('LimitFlags', W.DWORD), ('MinimumWorkingSetSize', C.c_size_t),
            ('MaximumWorkingSetSize', C.c_size_t), ('ActiveProcessLimit', W.DWORD),
            ('Affinity', C.c_size_t), ('PriorityClass', W.DWORD), ('SchedulingClass', W.DWORD),
        ]

    class ExtendedLimits(C.Structure):
        _fields_ = [
            ('BasicLimitInformation', BasicLimits), ('IoInfo', C.c_uint64 * 6),
            ('ProcessMemoryLimit', C.c_size_t), ('JobMemoryLimit', C.c_size_t),
            ('PeakProcessMemoryUsed', C.c_size_t), ('PeakJobMemoryUsed', C.c_size_t),
        ]

    class BasicAccounting(C.Structure):
        _fields_ = [
            ('TotalUserTime', C.c_int64), ('TotalKernelTime', C.c_int64),
            ('ThisPeriodTotalUserTime', C.c_int64), ('ThisPeriodTotalKernelTime', C.c_int64),
            ('TotalPageFaultCount', W.DWORD), ('TotalProcesses', W.DWORD),
            ('ActiveProcesses', W.DWORD), ('TotalTerminatedProcesses', W.DWORD),
        ]

    kernel = C.WinDLL('kernel32', use_last_error=True)
    signatures = {
        'CreateJobObjectW': (W.HANDLE, (C.c_void_p, W.LPCWSTR)),
        'SetInformationJobObject': (W.BOOL, (W.HANDLE, C.c_int, C.c_void_p, W.DWORD)),
        'QueryInformationJobObject': (W.BOOL, (W.HANDLE, C.c_int, C.c_void_p, W.DWORD, C.c_void_p)),
        'AssignProcessToJobObject': (W.BOOL, (W.HANDLE, W.HANDLE)),
        'TerminateJobObject': (W.BOOL, (W.HANDLE, W.UINT)),
        'CloseHandle': (W.BOOL, (W.HANDLE,)),
        'OpenThread': (W.HANDLE, (W.DWORD, W.BOOL, W.DWORD)),
        'ResumeThread': (W.DWORD, (W.HANDLE,)),
    }
    for name, (result, args) in signatures.items():
        function = getattr(kernel, name)
        function.restype, function.argtypes = result, args

    CREATE_SUSPENDED = 0x4
    THREAD_SUSPEND_RESUME = 0x2
    KILL_ON_JOB_CLOSE = 0x2000
    JOB_BASIC_ACCOUNTING = 1
    JOB_EXTENDED_LIMITS = 9

    def checked(value):
        if not value:
            raise C.WinError(C.get_last_error())
        return value

    def launch_windows(command, options):
        import psutil

        job = checked(kernel.CreateJobObjectW(None, None))
        limits = ExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = KILL_ON_JOB_CLOSE
        process = None
        try:
            checked(kernel.SetInformationJobObject(job, JOB_EXTENDED_LIMITS, C.byref(limits), C.sizeof(limits)))
            options['creationflags'] = options.get('creationflags', 0) | CREATE_SUSPENDED
            process = subprocess.Popen(command, **options)
            # CPython's Popen closes its initial thread handle. The suspended
            # child has executed no code, so it still has only its initial thread.
            thread, = psutil.Process(process.pid).threads()
            handle = checked(kernel.OpenThread(THREAD_SUSPEND_RESUME, False, thread.id))
            try:
                checked(kernel.AssignProcessToJobObject(job, int(process._handle)))
                if kernel.ResumeThread(handle) == 0xffffffff:
                    raise C.WinError(C.get_last_error())
            finally:
                kernel.CloseHandle(handle)
            return process, job
        except BaseException:
            kernel.CloseHandle(job)
            if process is not None:
                try:
                    process.kill()
                    process.wait()
                finally:
                    if process.stdout is not None:
                        process.stdout.close()
            raise


class OwnedProcess:
    def __init__(self, command, **options):
        self.job = None
        if os.name == 'nt':
            self.process, self.job = launch_windows(command, options)
        else:
            self.process = subprocess.Popen(command, start_new_session=True, **options)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def terminate(self):
        if os.name == 'nt':
            if self.job is not None:
                checked(kernel.TerminateJobObject(self.job, 1))
        else:
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def close(self):
        if os.name == 'nt' and self.job is None:
            return
        try:
            self.terminate()
            self.process.wait(timeout=5)
            if os.name == 'nt':
                accounting = BasicAccounting()
                until = time.monotonic() + 5
                while True:
                    checked(kernel.QueryInformationJobObject(self.job, JOB_BASIC_ACCOUNTING,
                                                              C.byref(accounting), C.sizeof(accounting), None))
                    if not accounting.ActiveProcesses:
                        break
                    if time.monotonic() >= until:
                        raise TimeoutError('Native3D job still has active child processes')
                    time.sleep(.025)
        finally:
            if os.name == 'nt':
                kernel.CloseHandle(self.job)
                self.job = None
            if self.process.stdout is not None:
                self.process.stdout.close()
