"""
pause_example.py - how to pause a user's normal Python function at every DB call.

Run it:  python pause_example.py
"""

import time
import greenlet
import simpy


# Windows' CPU clock is too coarse, so use wall time there (same as server_sim.py)
import sys
cpu_clock = time.perf_counter if sys.platform == "win32" else time.process_time


def log(env, who, message):
    print(f"[t = {env.now:8.3f} ms]  {who:<5} {message}")


# =============================================================================
# 1. The real database. Only the simulator touches it, never user code.
# =============================================================================

class SimDB:
    def __init__(self, env, name):
        self.env = env
        self.name = name
        self.store = {}          # the real data  

    def handle(self, who, op, key, value=None):
        """A SimPy process: takes time, then touches the dict at that simulated moment."""
        duration_ms = 4 if op == "get" else 2      # simple fixed times for now
        yield self.env.timeout(duration_ms)

        if op == "get":
            result = self.store.get(key, -1)
            log(self.env, who, f"DB {self.name}: READ  {key} -> {result}")
        else:
            self.store[key] = value
            result = "ok"
            log(self.env, who, f"DB {self.name}: WRITE {key} = {value}")
        return result


# =============================================================================
# 2. What the user gets: a "remote control" for the DB, not the DB itself.
#    Calling a method does NOT touch the data. It freezes the user's function
#    and hands the request to the simulator.
# =============================================================================

class DBClient:
    def __init__(self, db_name):
        self.db_name = db_name   # only a name: the user cannot reach db.store

    def get_data(self, key):
        return self._ask("get", key)    

    def set_data(self, key, value):
        return self._ask("set", key, value)

    def _ask(self, op, key, value=None):
        me = greenlet.getcurrent()              # the user's function that called us
        # Jump back to the simulator, carrying the request.
        # The user's function freezes ON THIS LINE.
        answer = me.parent.switch((self.db_name, op, key, value))
        # We only get here when the simulator jumps back in with the answer.
        return answer


class Ctx:
    """Built from the wires on the canvas: one DBClient per connected DB."""

    def __init__(self, connected_db_names):
        self.call = {name: DBClient(name) for name in connected_db_names}


# =============================================================================
# 3. Running the user's function piece by piece.
# =============================================================================

class Task:
    def __init__(self, fn, *args):
        # The function is prepared inside a greenlet, but not started yet.
        # (the first switch() passes in None, which we ignore)
        self.g = greenlet.greenlet(lambda _first_value: fn(*args))

    def run_until_pause(self, value_for_user):
        """Runs the user's code from where it stopped up to the next DB call (or the end).
        Returns (finished, result, cpu_ms)."""
        start = cpu_clock()
        message = self.g.switch(value_for_user)   # user code runs now...
        cpu_ms = (cpu_clock() - start) * 1000      # ...and has paused or finished
        finished = self.g.dead                      # dead = the function returned
        return finished, message, cpu_ms


# =============================================================================
# 4. The server: the loop from the explanation.
# =============================================================================

class Server:
    def __init__(self, env, dbs, user_fn):
        self.env = env
        self.dbs = dbs                       # name -> SimDB
        self.user_fn = user_fn
        self.cpu = simpy.Resource(env, capacity=2)   # 2 cores

    def process_request(self, who, *args):
        ctx = Ctx(self.dbs.keys())
        task = Task(self.user_fn, ctx, *args)
        value_for_user = None

        while True:
            # A. Get a core, run one piece of user code, charge its CPU time
            with self.cpu.request() as core:
                yield core
                finished, message, cpu_ms = task.run_until_pause(value_for_user)
                log(self.env, who, f"ran a piece of user code: {cpu_ms:.3f} ms of CPU")
                yield self.env.timeout(cpu_ms)

            # B. Finished? Then `message` is what the function returned
            if finished:
                log(self.env, who, f"DONE -> {message!r}")
                return message

            # C. Paused at a DB call: core is released while we wait for the DB
            db_name, op, key, value = message
            log(self.env, who, f"paused at {db_name}.{op}({key}{', ' + str(value) if op == 'set' else ''})")
            value_for_user = yield self.env.process(
                self.dbs[db_name].handle(who, op, key, value))
            # loop: the next piece starts on the line right after the DB call


# =============================================================================
# 5. The user's code: normal Python, no yield, no async.
# =============================================================================

def buy(ctx, item_id, work):
    db = ctx.call["db1"]                  # storing the client in a variable is fine

    total = 0
    for i in range(work):                 # some compute before the DB call
        total += i

    stock = db.get_data(item_id)          # PAUSE 1: frozen here until the DB answers

    if stock > 0:                         # processing the fetched data (next piece)
        db.set_data(item_id, stock - 1)   # PAUSE 2
        return f"bought, {stock - 1} left"
    return "sold out"


# =============================================================================
# Demo: your example. req1 arrives first but computes a lot,
# req2 arrives later, computes little, and gets to the DB first.
# =============================================================================

def main():
    env = simpy.Environment()
    db1 = SimDB(env, "db1")
    db1.store[1] = 1                      # only 1 item in stock
    server = Server(env, {"db1": db1}, buy)

    def arrive(who, at_ms, work):
        yield env.timeout(at_ms)
        log(env, who, "arrived")
        yield env.process(server.process_request(who, 1, work))

    env.process(arrive("req1", at_ms=0, work=1_000_000))   # heavy compute
    env.process(arrive("req2", at_ms=2, work=1_000))       # light compute
    env.run()
    print("\nfinal stock:", db1.store[1])


if __name__ == "__main__":
    main()
