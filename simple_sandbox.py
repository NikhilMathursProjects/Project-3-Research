"""
simple_sandbox.py - run a user's code safely in its own process.

What it does, in plain words:
  1. Starts a second Python process, the WORKER, which runs the user's code.
  2. Sends it jobs ("run add(2, 3)") through a pipe, and gets back the answer
     and how long the code took.
  3. While a job runs, the WATCHER (this process) keeps an eye on it. If the job
     takes too long or uses too much RAM, the watcher kills the worker and
     starts a fresh one.

The worker and the watcher each get their own CPU core, so watching does not
slow down the user's code.

The three low-level tricks (talking to Windows/Linux directly) live in
two_core_shared_memory.py. You do not need to read that file: the names below
say what each one does.

Run it:  python simple_sandbox.py
"""

import multiprocessing
import time
from dataclasses import dataclass

from two_core_shared_memory import (
    allowed_cpus,                       # "which CPUs may this process use right now?"
    set_affinity as run_only_on_cpus,   # "only run this process on these CPUs"
    set_hard_memory_cap,                # "never let this process use more than X bytes"
    RamReader,                          # "how much RAM is that other process using?"
)


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

WORKER_CPU = 0       # the user's code runs on this CPU
WATCHER_CPU = 2      # the watcher runs on this one. On this laptop CPU 0 and CPU 1 are two
                     # halves of the SAME physical core (they would slow each other down),
                     # so the watcher uses CPU 2, which is a different physical core.

TIME_LIMIT_SECONDS = 2       # a job may run at most this long
RAM_LIMIT_MB = 200           # a job may use at most this much extra RAM
SAFETY_CAP_MB = 1024         # backup: the operating system itself refuses anything above this
CHECK_EVERY_SECONDS = 0.001  # how often the watcher looks (Windows rounds this up to ~15 ms)

MB = 1024 * 1024


# ---------------------------------------------------------------------------
# Part 1: the worker. This function is the whole life of the worker process.
# ---------------------------------------------------------------------------

def worker(user_code, pipe):
    run_only_on_cpus([WORKER_CPU])
    set_hard_memory_cap(SAFETY_CAP_MB * MB)   # if the user's code asks for more, it gets a MemoryError

    # Load the user's code once. Everything it defines (functions, global variables)
    # is kept in this dictionary, so it survives from one job to the next.
    user_functions = {}
    exec(user_code, user_functions)
    pipe.send("ready")

    while True:
        job = pipe.recv()                      # sleep until the watcher sends a job
        if job == "stop":
            return

        function_name, args = job
        function = user_functions[function_name]

        # Time the user's code. This worker has a CPU core all to itself, so the time
        # on the clock is (almost exactly) the time the code spent running.
        started = time.perf_counter()
        try:
            answer = function(*args)
            status = "ok"
        except (Exception, SystemExit) as error:   # SystemExit = the user called sys.exit()
            answer = f"{type(error).__name__}: {error}"
            status = "error"
        took_ms = (time.perf_counter() - started) * 1000

        pipe.send((status, answer, took_ms))


# ---------------------------------------------------------------------------
# Part 2: the watcher (runs in this main process).
# ---------------------------------------------------------------------------

@dataclass
class Result:
    status: str            # "ok", "error" or "killed"
    answer: object         # what the function returned, or why it failed
    took_ms: float         # how long the user's code ran
    peak_extra_mb: float   # the most extra RAM it used while running


class Sandbox:

    def __init__(self, user_code):
        self.user_code = user_code
        self.cpus_before = allowed_cpus()     # remembered so we can give them back in close()
        run_only_on_cpus([WATCHER_CPU])
        self.start_worker()

    def start_worker(self):
        self.pipe, worker_end_of_pipe = multiprocessing.Pipe()
        self.worker = multiprocessing.Process(
            target=worker,
            args=(self.user_code, worker_end_of_pipe),
            daemon=True,                       # if this program dies, the worker dies with it
        )
        self.worker.start()
        self.pipe.recv()                       # wait for "ready"

        self.ram = RamReader(self.worker.pid)
        self.ram_at_rest = self.ram.read()     # RAM before any job, so we can measure the extra

    def run(self, function_name, *args):
        self.pipe.send((function_name, args))
        started = time.perf_counter()
        peak_extra_mb = 0.0

        while True:
            # Wait a moment for the answer. If it arrives, we wake up immediately.
            answer_arrived = self.pipe.poll(CHECK_EVERY_SECONDS)
            if answer_arrived:
                status, answer, took_ms = self.pipe.recv()
                return Result(status, answer, took_ms, peak_extra_mb)

            # No answer yet: check on the worker.
            extra_mb = (self.ram.read() - self.ram_at_rest) / MB
            peak_extra_mb = max(peak_extra_mb, extra_mb)
            seconds_running = time.perf_counter() - started

            if extra_mb > RAM_LIMIT_MB:
                return self.kill_and_restart(f"used {extra_mb:.0f} MB of RAM (limit {RAM_LIMIT_MB} MB)")
            if seconds_running > TIME_LIMIT_SECONDS:
                return self.kill_and_restart(f"ran for {seconds_running:.1f} s (limit {TIME_LIMIT_SECONDS} s)")
            if not self.worker.is_alive():
                return self.kill_and_restart("the worker process crashed")

    def kill_and_restart(self, reason):
        self.stop_worker(politely=False)
        self.start_worker()                    # fresh worker: the user's global variables start over
        return Result("killed", reason, 0.0, 0.0)

    def stop_worker(self, politely=True):
        if politely and self.worker.is_alive():
            self.pipe.send("stop")
            self.worker.join(timeout=5)        # give it up to 5 seconds to finish
        if self.worker.is_alive():
            self.worker.kill()                 # the operating system ends it right away
            self.worker.join()
        self.pipe.close()
        self.ram.close()

    def close(self):
        self.stop_worker()
        run_only_on_cpus(self.cpus_before)     # this process may use all its CPUs again

    # These two let you write `with Sandbox(code) as sandbox:`, which calls close()
    # automatically at the end, even if something goes wrong.
    def __enter__(self):
        return self

    def __exit__(self, *error_info):
        self.close()


# ---------------------------------------------------------------------------
# Demo
# ---------------------------------------------------------------------------

USER_CODE = '''
visits = 0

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

def eat_memory():
    chunks = []
    while True:
        chunks.append(bytearray(10 * 1024 * 1024))   # 10 MB more each time
        sum(range(10000))

def forever():
    while True:
        pass
'''

if __name__ == "__main__":   # needed on Windows: the worker re-imports this file
    jobs = [
        ("add", 2, 3),
        ("count_visit",),
        ("count_visit",),        # 2: the global variable was kept
        ("primes", 2_000_000),
        ("crash",),
        ("eat_memory",),         # killed: too much RAM
        ("count_visit",),        # 1 again: the restart started over
        ("forever",),            # killed: too slow
        ("add", 10, 20),         # the fresh worker works fine
    ]
    with Sandbox(USER_CODE) as sandbox:
        for function_name, *args in jobs:
            result = sandbox.run(function_name, *args)
            print(f"{function_name}{tuple(args)}")
            print(f"   {result.status:<7} {result.answer!r:<45} "
                  f"took {result.took_ms:8.3f} ms   extra RAM {result.peak_extra_mb:6.1f} MB")
