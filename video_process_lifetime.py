"""Windows ownership for a single FFmpeg process and its descendants."""
import os


def attach_process(process):
    if os.name != "nt":
        return None

    import ctypes as ct
    from ctypes import wintypes as wt

    class BasicLimits(ct.Structure):
        _fields_ = [
            ("per_process_time", ct.c_longlong), ("per_job_time", ct.c_longlong),
            ("flags", wt.DWORD), ("min_working_set", ct.c_size_t), ("max_working_set", ct.c_size_t),
            ("active_process_limit", wt.DWORD), ("affinity", ct.c_size_t),
            ("priority", wt.DWORD), ("scheduling", wt.DWORD),
        ]

    class ExtendedLimits(ct.Structure):
        _fields_ = [("basic", BasicLimits), ("io_counters", ct.c_ulonglong * 6),
                    ("memory_limits", ct.c_size_t * 4)]

    dll = ct.WinDLL("kernel32", use_last_error=True)
    dll.CreateJobObjectW.argtypes = (ct.c_void_p, wt.LPCWSTR)
    dll.CreateJobObjectW.restype = wt.HANDLE
    dll.SetInformationJobObject.argtypes = (wt.HANDLE, ct.c_int, ct.c_void_p, wt.DWORD)
    dll.SetInformationJobObject.restype = wt.BOOL
    dll.AssignProcessToJobObject.argtypes = (wt.HANDLE, wt.HANDLE)
    dll.AssignProcessToJobObject.restype = wt.BOOL
    dll.CloseHandle.argtypes = (wt.HANDLE,)
    dll.CloseHandle.restype = wt.BOOL
    job = dll.CreateJobObjectW(None, None)
    if not job:
        raise ct.WinError(ct.get_last_error())
    limits = ExtendedLimits()
    limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if (not dll.SetInformationJobObject(job, 9, ct.byref(limits), ct.sizeof(limits))
            or not dll.AssignProcessToJobObject(job, int(process._handle))):
        error = ct.WinError(ct.get_last_error())
        dll.CloseHandle(job)
        raise error
    return lambda: dll.CloseHandle(job)
