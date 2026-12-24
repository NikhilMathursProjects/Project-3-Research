"""
two_core_shared_memory.py - two processes on two separate PHYSICAL cores,
talking through a block of shared memory.

    EXECUTOR process: runs the user's code, one job at a time, and times it
                      with a precise per-thread CPU clock (cpu_timed decorator).
    MONITOR process:  this main process. Sends jobs, and while a job runs checks
                      shared memory + RAM every 1 ms (or nonstop in "spin" mode).
                      Kills the executor if a job uses too much RAM or runs too long.

Changes from the first version (backed up outside the project):
  1. Cores are picked so the two processes are on different PHYSICAL cores
     (not two hyper-threads of one core, which slowed the user code ~2x).
  2. Results are noticed instantly (the monitor waits on the pipe, it is woken
     by the result) and limits are checked every 1 ms instead of every 15.6 ms.
     Jobs and results go through a Pipe (no background thread), and the shared
     numbers are read safely (seqlock).
  3. CPU time is measured per thread with a precise clock, so short calls are
     no longer 0 ms on Windows.
  4. Safety: an OS memory cap on the executor (even if the monitor misses a
     spike), original core + timer settings restored on exit, the executor is a
     daemon (it dies with the monitor), crashes / sys.exit() in user code are
     detected and the executor restarted.

Run it:  python two_core_shared_memory.py
Only the standard library is used (ctypes for the Windows-specific parts).
"""

import ctypes
import functools
import multiprocessing as mp
import os
import sys
import time
from multiprocessing import shared_memory

WINDOWS = sys.platform == "win32"
LINUX = sys.platform.startswith("linux")

if WINDOWS:
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    kernel32.GetCurrentThread.restype = ctypes.c_void_p
    kernel32.SetProcessAffinityMask.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
    kernel32.GetProcessAffinityMask.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t),
                                                ctypes.POINTER(ctypes.c_size_t)]
    kernel32.QueryThreadCycleTime.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulonglong)]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.K32GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CreateJobObjectW.restype = ctypes.c_void_p
    kernel32.SetInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]


# =============================================================================
# 1. Which cores to use
# =============================================================================

def allowed_cpus():
    """The logical CPUs this process is allowed to use (respects container limits)."""
    if LINUX:
        return sorted(os.sched_getaffinity(0))
    if WINDOWS:
        process_mask, system_mask = ctypes.c_size_t(), ctypes.c_size_t()
        kernel32.GetProcessAffinityMask(kernel32.GetCurrentProcess(),
                                        ctypes.byref(process_mask), ctypes.byref(system_mask))
        return [cpu for cpu in range(64) if process_mask.value >> cpu & 1]
    return list(range(os.cpu_count() or 1))


def physical_cores():
    """Groups of logical CPUs that share one physical core, e.g. [[0, 1], [2, 3], ...]."""
    allowed = set(allowed_cpus())
    groups = []

    if LINUX:
        seen = set()
        for cpu in sorted(allowed):
            path = f"/sys/devices/system/cpu/cpu{cpu}/topology/thread_siblings_list"
            try:
                with open(path) as f:
                    text = f.read().strip()            # e.g. "0,6" or "0-1"
            except OSError:
                text = str(cpu)
            siblings = set()
            for part in text.split(","):
                if "-" in part:
                    a, b = part.split("-")
                    siblings.update(range(int(a), int(b) + 1))
                else:
                    siblings.add(int(part))
            key = tuple(sorted(siblings))
            if key not in seen:
                seen.add(key)
                groups.append(sorted(siblings & allowed))

    elif WINDOWS:
        class SLPI(ctypes.Structure):                  # SYSTEM_LOGICAL_PROCESSOR_INFORMATION
            _fields_ = [("ProcessorMask", ctypes.c_size_t),
                        ("Relationship", ctypes.c_int),
                        ("_union", ctypes.c_ulonglong * 2)]
        length = wintypes.DWORD(0)
        kernel32.GetLogicalProcessorInformation(None, ctypes.byref(length))
        buffer = (SLPI * (length.value // ctypes.sizeof(SLPI)))()
        if kernel32.GetLogicalProcessorInformation(buffer, ctypes.byref(length)):
            for item in buffer:
                if item.Relationship == 0:             # 0 = one physical processor core
                    groups.append([c for c in range(64) if item.ProcessorMask >> c & 1 and c in allowed])

    if not groups:                                     # unknown: treat every CPU as its own core
        groups = [[cpu] for cpu in sorted(allowed)]
    return [g for g in groups if g]


def pick_cores():
    """Returns (executor_cpu, monitor_cpu, monitor_has_own_physical_core)."""
    cores = physical_cores()
    if len(cores) >= 2:
        return cores[0][0], cores[1][0], True          # first CPU of two different physical cores
    only = cores[0]
    if len(only) >= 2:
        return only[0], only[1], False                 # hyper-threads of the same core
    return only[0], only[0], False                     # just one CPU


def set_affinity(cpus):
    """Run this process only on the given logical CPUs. Lasts until the process ends."""
    if LINUX:
        os.sched_setaffinity(0, set(cpus))
    elif WINDOWS:
        mask = 0
        for cpu in cpus:
            mask |= 1 << cpu
        kernel32.SetProcessAffinityMask(kernel32.GetCurrentProcess(), mask)


# =============================================================================
# 2. Precise CPU time of the current thread, and the cpu_timed decorator
# =============================================================================

if LINUX:
    def thread_cpu_ns():
        return time.thread_time_ns()     # precise on Linux (clock_gettime, ~100 ns)

elif WINDOWS:
    # Windows' thread_time only ticks every 15.6 ms. QueryThreadCycleTime counts the
    # exact CPU cycles this thread has run; we convert cycles to ns once at startup.
    _this_thread = kernel32.GetCurrentThread()
    _cycles = ctypes.c_ulonglong()
    _cycles_ref = ctypes.byref(_cycles)

    def _thread_cycles():
        kernel32.QueryThreadCycleTime(_this_thread, _cycles_ref)
        return _cycles.value

    def _measure_ns_per_cycle():
        """Busy-loop for 50 ms: the thread runs the whole time, so cycles/ns = clock rate."""
        c0, t0 = _thread_cycles(), time.perf_counter_ns()
        while time.perf_counter_ns() - t0 < 50_000_000:
            pass
        return (time.perf_counter_ns() - t0) / (_thread_cycles() - c0)

    _ns_per_cycle = None

    def thread_cpu_ns():
        global _ns_per_cycle
        if _ns_per_cycle is None:
            _ns_per_cycle = _measure_ns_per_cycle()
        return int(_thread_cycles() * _ns_per_cycle)

else:
    def thread_cpu_ns():
        return time.thread_time_ns()


def cpu_timed(fn):
    """Decorator: measures the CPU time of one call, from the moment `fn` is called
    until it returns (or raises). The result is stored in wrapper.last_cpu_ns.
    Only two clock reads are added, so the overhead is around a microsecond."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        start = thread_cpu_ns()
        try:
            return fn(*args, **kwargs)
        finally:
            wrapper.last_cpu_ns = thread_cpu_ns() - start
    wrapper.last_cpu_ns = 0
    return wrapper


# =============================================================================
# 3. Another process's RAM use, from the operating system
# =============================================================================

if WINDOWS:
    class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]


class RamReader:
    """Reads one process's RAM use. Keeps the OS handle open so each read is cheap."""

    def __init__(self, pid):
        self.pid = pid
        if WINDOWS:
            self.handle = kernel32.OpenProcess(0x1000 | 0x0010, False, pid)
            self.counters = PROCESS_MEMORY_COUNTERS()
            self.counters.cb = ctypes.sizeof(self.counters)
        elif LINUX:
            self.page_size = os.sysconf("SC_PAGE_SIZE")

    def read(self):
        if WINDOWS:
            kernel32.K32GetProcessMemoryInfo(self.handle, ctypes.byref(self.counters), self.counters.cb)
            return self.counters.WorkingSetSize
        if LINUX:
            try:
                with open(f"/proc/{self.pid}/statm") as f:
                    return int(f.read().split()[1]) * self.page_size
            except OSError:
                return 0
        return 0

    def close(self):
        if WINDOWS and self.handle:
            kernel32.CloseHandle(self.handle)
            self.handle = None


def set_hard_memory_cap(cap_bytes):
    """Safety net from the operating system: this process can never use more than
    cap_bytes. A bigger allocation fails with MemoryError instead of eating the
    machine's RAM, even if the monitor misses it."""
    if LINUX:
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (cap_bytes, cap_bytes))
    elif WINDOWS:
        class BASIC_LIMITS(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
                        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class EXTENDED_LIMITS(ctypes.Structure):
            _fields_ = [("Basic", BASIC_LIMITS), ("IoInfo", ctypes.c_ulonglong * 6),
                        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

        limits = EXTENDED_LIMITS()
        limits.Basic.LimitFlags = 0x100              # JOB_OBJECT_LIMIT_PROCESS_MEMORY
        limits.ProcessMemoryLimit = cap_bytes
        job = kernel32.CreateJobObjectW(None, None)
        ok = (job and kernel32.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
              and kernel32.AssignProcessToJobObject(job, kernel32.GetCurrentProcess()))
        if not ok:
            raise OSError(f"could not set the memory cap (error {ctypes.get_last_error()})")


# =============================================================================
# 4. The shared memory block: a few 8-byte numbers
#
#    slot 0  version      odd while the executor is writing, even when done
#    slot 1  state        0 = idle, 1 = running a job
#    slot 2  job_id       which job is running / ran last
#    slot 3  cpu_ns       CPU time of the last job
#    slot 4  jobs_done    goes up by 1 after every job
#
#    Why the version number: the executor writes several numbers one after the
#    other. Without it, the monitor could read in the middle of an update and see
#    a mix of old and new values. The rule ("seqlock"):
#       writer: version += 1 (now odd) -> write numbers -> version += 1 (even)
#       reader: read version, read numbers, read version again; if the version was
#               odd or changed, an update was happening, so read again.
#    Each number is written as ONE 8-byte value through an int64 view (struct.pack_into
#    zeroes the bytes first, so a reader could catch a 0 in the middle of a write).
# =============================================================================

SLOTS = 5
IDLE, RUNNING = 0, 1


class StatusBlock:
    def __init__(self, shm):
        self.numbers = shm.buf.cast("q")      # the shared bytes, seen as 8-byte integers

    def write(self, state, job_id, cpu_ns, jobs_done):
        n = self.numbers
        n[0] += 1                             # odd: "writing, don't trust me"
        n[1], n[2], n[3], n[4] = state, job_id, cpu_ns, jobs_done
        n[0] += 1                             # even: "done"

    def read(self):
        n = self.numbers
        while True:
            version = n[0]
            values = (n[1], n[2], n[3], n[4])
            if version % 2 == 0 and n[0] == version:
                return values                 # (state, job_id, cpu_ns, jobs_done)

    def release(self):
        self.numbers.release()                # must happen before shm.close()


# =============================================================================
# 5. The executor process
#    Talks to the monitor through a Pipe: send() delivers directly, with no
#    background thread (mp.Queue uses one, which delayed jobs by ~15 ms).
# =============================================================================

def executor_main(shm_name, user_code, conn, cpu, memory_cap):
    set_affinity([cpu])
    set_hard_memory_cap(memory_cap)
    shm = shared_memory.SharedMemory(name=shm_name)
    status = StatusBlock(shm)
    thread_cpu_ns()                                   # do the one-time clock setup now

    user_namespace = {}
    exec(user_code, user_namespace)                   # load the user's code ONCE
    conn.send("ready")

    jobs_done = 0
    try:
        while True:
            job = conn.recv()                         # wait for a job
            if job is None:
                break
            job_id, function_name, args = job

            run = cpu_timed(user_namespace[function_name])   # time only this call
            status.write(RUNNING, job_id, 0, jobs_done)
            try:
                output = run(*args)                          # <- the user's code runs here
                result = "ok"
            except (Exception, SystemExit) as error:        # SystemExit: user called sys.exit()
                output = f"{type(error).__name__}: {error}"
                result = "error"
            jobs_done += 1
            status.write(IDLE, job_id, run.last_cpu_ns, jobs_done)
            conn.send((result, job_id, output, run.last_cpu_ns))
    finally:
        status.release()
        shm.close()


# =============================================================================
# 6. The monitor (this main process)
# =============================================================================

RAM_LIMIT_BYTES = 200 * 1024 * 1024    # a job may grow the executor by at most 200 MB
TIME_LIMIT_S = 2.0                     # a job may run at most 2 seconds
RAM_CHECK_EVERY_NS = 50_000            # spin mode: ask the OS for RAM every 50 microseconds
HARD_MEMORY_CAP = 1024 * 1024 * 1024   # OS safety net: executor can never pass 1 GB in total
                                       # (Linux counts address space, so keep this generous)
STUCK_LIMIT_S = TIME_LIMIT_S + 5       # safety net: give up on any job after this
WAIT_S = 0.001                         # gentle mode: check limits every 1 ms


class Monitor:
    """mode="gentle" (default): waits on the pipe with a 1 ms timeout. A result wakes it
                     instantly; limits are checked every ~1-2 ms. No measurable effect
                     on the user's code.
       mode="spin":  checks nonstop (every ~10-20 microseconds). Needs its own physical
                     core. Measured to slow the user's code by 3% to 28% on a laptop
                     (the CPU lowers its clock when two cores are busy), so only use it
                     when microsecond-level checks matter more than timing accuracy."""

    def __init__(self, user_code, verbose=True, mode="gentle"):
        self.user_code = user_code
        self.verbose = verbose
        self.original_cpus = allowed_cpus()
        self.executor_cpu, self.monitor_cpu, own_core = pick_cores()
        self.spin = mode == "spin" and own_core       # never spin on a shared core
        set_affinity([self.monitor_cpu])
        self.fine_timer = WINDOWS and ctypes.WinDLL("winmm").timeBeginPeriod(1) == 0
        if verbose:
            how = "nonstop checks" if self.spin else f"checks every {WAIT_S * 1000:g} ms"
            shared = "" if own_core else " (shares a physical core with the executor)"
            print(f"executor on CPU {self.executor_cpu}, monitor on CPU {self.monitor_cpu}"
                  f"{shared}, monitor: {how}")
        self.shm = shared_memory.SharedMemory(create=True, size=SLOTS * 8)
        self.status = StatusBlock(self.shm)
        self.status.write(IDLE, 0, 0, 0)
        self.executor = None
        self.start_executor()

    def start_executor(self):
        self.conn, executor_end = mp.Pipe()
        self.executor = mp.Process(target=executor_main, daemon=True,   # dies if we die
                                   args=(self.shm.name, self.user_code, executor_end,
                                         self.executor_cpu, HARD_MEMORY_CAP))
        self.executor.start()
        executor_end.close()                           # only the executor uses that end
        if not self.conn.poll(30) or self.conn.recv() != "ready":
            raise RuntimeError("executor did not start")
        self.ram = RamReader(self.executor.pid)
        self.base_ram = self.ram.read()
        if self.verbose:
            print(f"executor started: pid {self.executor.pid}, "
                  f"RAM at rest {self.base_ram / 1024**2:.1f} MB")

    def run_job(self, job_id, function_name, *args):
        """Returns (status, output, cpu_ns, peak_extra_ram)."""
        self.conn.send((job_id, function_name, args))
        sent_ns = time.perf_counter_ns()
        running_since = None                              # by the MONITOR's own clock
        next_ram_check = 0
        peak_extra_ram = 0

        wait = 0 if self.spin else WAIT_S
        while True:
            if self.conn.poll(wait):                      # result arrived? (wakes instantly if so)
                result, _, output, cpu_ns = self.conn.recv()
                return result, output, cpu_ns, peak_extra_ram

            state, running_id, _, _ = self.status.read()  # ~1 us
            now = time.perf_counter_ns()

            if now >= next_ram_check:
                next_ram_check = now + RAM_CHECK_EVERY_NS
                extra_ram = self.ram.read() - self.base_ram
                peak_extra_ram = max(peak_extra_ram, extra_ram)
                if extra_ram > RAM_LIMIT_BYTES:
                    return self.kill(f"OUT OF MEMORY: used {extra_ram / 1024**2:.0f} MB "
                                     f"> {RAM_LIMIT_BYTES / 1024**2:.0f} MB")
                if not self.executor.is_alive():
                    return self.kill("CRASHED: the executor process exited on its own")

            if state == RUNNING and running_id == job_id:
                if running_since is None:
                    running_since = now                   # first time we see it running
                elif (now - running_since) / 1e9 > TIME_LIMIT_S:
                    return self.kill(f"TIME LIMIT: ran {(now - running_since) / 1e9:.1f} s "
                                     f"> {TIME_LIMIT_S} s")
            if (now - sent_ns) / 1e9 > STUCK_LIMIT_S:
                return self.kill("STUCK: no progress")

    def kill(self, reason):
        self.stop_executor(force=True)
        if self.verbose:
            print(f"  !! executor killed ({reason}), restarting it")
        self.start_executor()     # the user's in-memory state is lost, like a real crash
        return "KILLED", reason, 0, 0

    def stop_executor(self, force=False):
        if self.executor is None:
            return
        if not force and self.executor.is_alive():
            try:
                self.conn.send(None)
            except OSError:
                pass
            self.executor.join(timeout=5)
        if self.executor.is_alive():
            self.executor.kill()
            self.executor.join(timeout=5)
        self.conn.close()
        self.ram.close()
        self.executor = None

    def close(self):
        """Always call this (or use `with Monitor(...)`): stops the executor,
        deletes the shared block and gives the monitor back all its CPUs."""
        try:
            self.stop_executor()
        finally:
            self.status.release()
            self.shm.close()
            self.shm.unlink()
            set_affinity(self.original_cpus)
            if self.fine_timer:
                ctypes.WinDLL("winmm").timeEndPeriod(1)   # give Windows its normal timer back
                self.fine_timer = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


# =============================================================================
# Demo
# =============================================================================

USER_CODE = '''
visits = 0                          # global state: survives between jobs

def add(a, b):
    return a + b

def count_visit():
    global visits
    visits += 1
    return visits

def primes(limit):
    is_prime = [True] * (limit + 1)
    count = 0
    for n in range(2, limit + 1):
        if is_prime[n]:
            count += 1
            for m in range(n * n, limit + 1, n):
                is_prime[m] = False
    return count

def crash():
    return 1 / 0

def quit_python():
    import sys
    sys.exit("bye")

def eat_memory():
    chunks = []
    while True:
        chunks.append(bytearray(10 * 1024 * 1024))   # +10 MB at a time
        sum(range(10000))

def forever():
    while True:
        pass
'''


if __name__ == "__main__":
    jobs = [
        ("add", 2, 3),
        ("count_visit",),
        ("count_visit",),          # global state kept: returns 2
        ("primes", 2_000_000),
        ("crash",),
        ("quit_python",),          # sys.exit() is caught, executor keeps running
        ("eat_memory",),           # killed by the RAM limit
        ("count_visit",),          # returns 1 again: the restart lost the state
        ("forever",),              # killed by the time limit
        ("add", 10, 20),           # the new executor works normally
    ]
    with Monitor(USER_CODE) as monitor:
        for job_id, (function_name, *args) in enumerate(jobs, start=1):
            status, output, cpu_ns, peak = monitor.run_job(job_id, function_name, *args)
            print(f"job {job_id}: {function_name}{tuple(args)}")
            print(f"  {status:<7} output={output!r:<38} cpu={cpu_ns / 1e6:9.3f} ms  "
                  f"peak extra RAM={peak / 1024**2:6.1f} MB")
