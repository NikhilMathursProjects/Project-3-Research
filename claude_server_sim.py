"""
claude_server_sim.py - simulating one app server in two stages.

Stage 1: Correctness run
    Run the user's real code on a small set of test cases.
    - Check every output against the expected output. If any test fails, stop here.
    - Measure the CPU time and peak RAM of every call, grouped by endpoint.
      These measurements are the endpoint's "cost samples".

Stage 2: Load test
    Simulate thousands of requests on a virtual server (SimPy clock, in ms).
    The user's code is NOT run again. Each request picks one of its endpoint's
    cost samples and uses that much CPU time and RAM on the virtual server.
    The server enforces its limits:
        queue full    -> 503
        RAM full      -> 502
        slower than the SLA (virtual time) -> 504

Infinite loops / very slow code in Stage 1 are caught by the sandbox's own
wall-clock timeout (Piston run_timeout), not by this file.
"""

import inspect
import random
import sys
import time
import tracemalloc
import types

import simpy


class FastAPI:
    """Minimal stand-in for FastAPI: only remembers which function handles which route."""

    def __init__(self):
        self.routes = {}  # "GET /add" -> function

    def get(self, path):
        return self._register("GET", path)

    def post(self, path):
        return self._register("POST", path)

    def _register(self, method, path):
        def decorator(fn):
            self.routes[method + " " + path] = fn
            return fn
        return decorator


def load_user_app(code):
    """Run the user's code and return the `app` it created."""
    fake_fastapi = types.ModuleType("fastapi")
    fake_fastapi.FastAPI = FastAPI
    sys.modules["fastapi"] = fake_fastapi

    namespace = {}
    exec(code, namespace)
    return namespace["app"]


def call_endpoint(fn, args):
    """Call a `def` or `async def` endpoint and return what it returns."""
    result = fn(**args)
    if inspect.iscoroutine(result):
        try:
            result.send(None)
        except StopIteration as finished:
            return finished.value
        raise RuntimeError("async endpoints cannot await anything yet")
    return result


# =============================================================================
# Stage 1: correctness run + measuring cost
# =============================================================================

# Windows' CPU clock only ticks every ~15 ms (too coarse for short calls),
# so on Windows we use wall time instead. On Linux (Piston) we use real CPU time.
cpu_clock = time.perf_counter_ns if sys.platform == "win32" else time.process_time_ns


def measure(fn, args):
    """Run the endpoint twice:
       1st run: get the output and CPU time (tracemalloc off, it slows code down)
       2nd run: get the peak RAM with tracemalloc on
    Running twice is fine while servers are stateless. Once there is a DB
    we will need to undo the first run's writes before the second run."""
    start = cpu_clock()
    output = call_endpoint(fn, args)
    cpu_ms = (cpu_clock() - start) / 1_000_000

    tracemalloc.start()
    call_endpoint(fn, args)
    _, peak_ram_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    return output, cpu_ms, max(1, peak_ram_bytes)


def correctness_run(app, test_cases):
    """Returns (failures, cost_samples). cost_samples: route -> list of measured costs."""
    failures = []
    cost_samples = {route: [] for route in app.routes}

    for number, test in enumerate(test_cases, start=1):
        route, args, expected = test["route"], test["args"], test["expected"]
        label = "test %d (%s)" % (number, route)

        fn = app.routes.get(route)
        if fn is None:
            failures.append("%s: route does not exist" % label)
            continue

        try:
            output, cpu_ms, ram_bytes = measure(fn, args)
        except Exception as error:
            failures.append("%s: raised %s: %s" % (label, type(error).__name__, error))
            continue

        if output != expected:
            failures.append("%s: expected %r, got %r" % (label, expected, output))
            continue

        cost_samples[route].append({"cpu_ms": cpu_ms, "ram_bytes": ram_bytes})

    return failures, cost_samples


# =============================================================================
# Stage 2: load test on a virtual server
# =============================================================================

class Server:
    """A virtual server: `cores` CPU cores, `ram_bytes` of RAM, and a waiting
    line that holds at most `max_queue` requests. Time is in milliseconds."""

    def __init__(self, env, cores, ram_bytes, max_queue):
        self.env = env
        self.cpu = simpy.Resource(env, capacity=cores)
        self.ram = simpy.Container(env, capacity=ram_bytes, init=ram_bytes)
        self.max_queue = max_queue

        # stats
        self.cpu_busy_ms = 0.0
        self.peak_queue = 0
        self.peak_ram_used = 0

    def handle(self, cost):
        """Process one request. Returns (status, latency_ms)."""
        arrived = self.env.now

        # 1. Queue limit: too many requests already waiting for a core
        if len(self.cpu.queue) >= self.max_queue:
            return 503, 0.0

        # 2. RAM limit: not enough free RAM for this request
        if self.ram.level < cost["ram_bytes"]:
            return 502, 0.0
        yield self.ram.get(cost["ram_bytes"])
        self.peak_ram_used = max(self.peak_ram_used, self.ram.capacity - self.ram.level)

        # 3. Wait for a free core, then use it for the measured CPU time
        with self.cpu.request() as core:
            self.peak_queue = max(self.peak_queue, len(self.cpu.queue))
            yield core
            yield self.env.timeout(cost["cpu_ms"])
        self.cpu_busy_ms += cost["cpu_ms"]

        # 4. Done: free the RAM
        yield self.ram.put(cost["ram_bytes"])
        return 200, self.env.now - arrived


def load_test(cost_samples, server_config, traffic, sla_ms, seed=0):
    """traffic = {"phases": [(seconds, requests_per_second), ...],
                  "mix":    {route: weight, ...}}"""
    rng = random.Random(seed)
    env = simpy.Environment()
    server = Server(env, **server_config)
    results = []  # (route, status, latency_ms)

    def one_request(route):
        cost = rng.choice(cost_samples[route])  # one of the measured calls for this route
        status, latency_ms = yield from server.handle(cost)
        if status == 200 and latency_ms > sla_ms:
            status = 504
        results.append((route, status, latency_ms))

    def send_traffic():
        routes = list(traffic["mix"])
        weights = list(traffic["mix"].values())
        for seconds, rps in traffic["phases"]:
            phase_end = env.now + seconds * 1000
            while True:
                # Poisson arrivals: random gaps between requests, averaging 1/rps
                yield env.timeout(rng.expovariate(rps) * 1000)
                if env.now >= phase_end:
                    break
                env.process(one_request(rng.choices(routes, weights)[0]))

    env.process(send_traffic())
    env.run()
    return server, results, env.now


# =============================================================================
# Printing
# =============================================================================

def percentile(sorted_values, p):
    if not sorted_values:
        return 0.0
    return sorted_values[min(len(sorted_values) - 1, int(len(sorted_values) * p / 100))]


def print_cost_samples(cost_samples):
    print("  %-14s %7s   %-24s %-24s" % ("route", "samples", "cpu ms (min/avg/max)", "ram KB (min/avg/max)"))
    for route, samples in cost_samples.items():
        if not samples:
            print("  %-14s %7d" % (route, 0))
            continue
        cpu = [s["cpu_ms"] for s in samples]
        ram = [s["ram_bytes"] / 1024 for s in samples]
        print("  %-14s %7d   %-24s %-24s" % (
            route, len(samples),
            "%.3f / %.3f / %.3f" % (min(cpu), sum(cpu) / len(cpu), max(cpu)),
            "%.1f / %.1f / %.1f" % (min(ram), sum(ram) / len(ram), max(ram))))


def print_load_report(server, server_config, results, duration_ms):
    print("  %-14s %7s %6s %5s %5s %5s   %-26s" % ("route", "sent", "200", "502", "503", "504", "latency ms of 200s (p50/p95/p99)"))
    for route in sorted({r[0] for r in results}):
        rows = [r for r in results if r[0] == route]
        count = lambda status: sum(1 for r in rows if r[1] == status)
        ok = sorted(r[2] for r in rows if r[1] == 200)
        print("  %-14s %7d %6d %5d %5d %5d   %.2f / %.2f / %.2f" % (
            route, len(rows), count(200), count(502), count(503), count(504),
            percentile(ok, 50), percentile(ok, 95), percentile(ok, 99)))

    cpu_util = server.cpu_busy_ms / (server_config["cores"] * duration_ms)
    ram_util = server.peak_ram_used / server_config["ram_bytes"]
    print("  server: CPU used %.0f%% | peak RAM %.0f%% | longest queue %d / %d" % (
        100 * cpu_util, 100 * ram_util, server.peak_queue, server_config["max_queue"]))


def run_submission(title, user_code, test_cases, server_config, traffic, sla_ms):
    print("\n" + "=" * 90)
    print(title)
    print("=" * 90)
    app = load_user_app(user_code)

    print("\nStage 1: correctness run (%d test cases)" % len(test_cases))
    failures, cost_samples = correctness_run(app, test_cases)
    if failures:
        print("  FAILED - stopping before the load test:")
        for failure in failures:
            print("   -", failure)
        return
    print("  all tests passed. Measured cost per route:")
    print_cost_samples(cost_samples)

    print("\nStage 2: load test | server: %d cores, %.0f MB RAM, queue %d | SLA %d ms" % (
        server_config["cores"], server_config["ram_bytes"] / 1024**2,
        server_config["max_queue"], sla_ms))
    started = time.perf_counter()
    server, results, duration_ms = load_test(cost_samples, server_config, traffic, sla_ms)
    print("  traffic phases (seconds, rps): %s -> %d requests, simulated in %.2fs real time" % (
        traffic["phases"], len(results), time.perf_counter() - started))
    print_load_report(server, server_config, results, duration_ms)


# =============================================================================
# Demo
# =============================================================================

USER_CODE = '''
from fastapi import FastAPI

app = FastAPI()

@app.get("/add")
def add(a: int, b: int):
    return a + b

@app.post("/total")
async def total(numbers: list):
    return sum(numbers)

@app.get("/primes")
def primes(limit: int):
    is_prime = [True] * (limit + 1)
    found = []
    for n in range(2, limit + 1):
        if is_prime[n]:
            found.append(n)
            for multiple in range(n * n, limit + 1, n):
                is_prime[multiple] = False
    return len(found)
'''

BUGGY_USER_CODE = USER_CODE.replace("return a + b", "return a - b")


def reference_prime_count(limit):
    return sum(1 for n in range(2, limit + 1) if all(n % d for d in range(2, int(n ** 0.5) + 1)))


def make_test_cases():
    """Varied inputs on purpose: small and large payloads give different costs,
    and the load test samples from all of them."""
    rng = random.Random(42)
    tests = []
    for _ in range(10):
        a, b = rng.randint(-1000, 1000), rng.randint(-1000, 1000)
        tests.append({"route": "GET /add", "args": {"a": a, "b": b}, "expected": a + b})
    for size in (0, 10, 100, 1_000, 10_000, 50_000):
        numbers = [rng.randint(0, 100) for _ in range(size)]
        tests.append({"route": "POST /total", "args": {"numbers": numbers}, "expected": sum(numbers)})
    for limit in (10, 1_000, 50_000, 100_000, 200_000):
        tests.append({"route": "GET /primes", "args": {"limit": limit},
                      "expected": reference_prime_count(limit)})
    return tests


MB = 1024 ** 2
TRAFFIC_MIX = {"GET /add": 50, "POST /total": 30, "GET /primes": 20}
SERVER = {"cores": 2, "ram_bytes": 512 * MB, "max_queue": 100}
SMALL_RAM_SERVER = {"cores": 2, "ram_bytes": 8 * MB, "max_queue": 100}
NORMAL = {"phases": [(5, 500)], "mix": TRAFFIC_MIX}
SPIKE = {"phases": [(3, 500), (2, 4000), (3, 500)], "mix": TRAFFIC_MIX}

if __name__ == "__main__":
    tests = make_test_cases()

    run_submission("1) Buggy code: stops at the correctness run",
                   BUGGY_USER_CODE, tests, SERVER, NORMAL, sla_ms=20)

    run_submission("2) Normal traffic on a 2-core server",
                   USER_CODE, tests, SERVER, NORMAL, sla_ms=20)

    run_submission("3) Traffic spike: queue fills up (503), waiting too long breaks the SLA (504)",
                   USER_CODE, tests, SERVER, SPIKE, sla_ms=20)

    run_submission("4) Same spike, server with only 8 MB RAM (502)",
                   USER_CODE, tests, SMALL_RAM_SERVER, SPIKE, sla_ms=20)
