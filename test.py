# """Stage 1 reference, version 7 (user code can run unchanged, using greenlets): one file, canvas dict -> user code -> correctness test -> load test (URL shortener).
# Run: pip install simpy, then python sysdesign_stage1_reference.py
# """
# import ast, random, hashlib, bisect, signal, time, traceback, types, uuid
# import math, collections, heapq, itertools, functools, string, json, re, typing, dataclasses
# from collections import OrderedDict
# import simpy
# import greenlet

# PAUSE_MODE = "rewrite"      # how user code waits for a database/cache/server call:
#                             # "rewrite":  the AST step adds `yield from` in front of each call
#                             # "greenlet": user code runs unchanged in its own greenlet and is switched out while it waits

# # ---------------------------------------------------------------- 1. CONSTANTS
# # All times are whole microseconds. 1 ms = 1000.
# NET_HOP = 250               # one-way hop between two nodes in the same zone
# LB_DELAY = 20               # load balancer forwarding
# APP_CPU_PER_REQUEST = 200   # parsing, framework, serialising the response
# DISK_READ = 1000            # one random page read on a network SSD
# LOG_FLUSH = 300             # one flush of the write-ahead log to disk (shared by all commits waiting for it)
# CACHE_CPU_PER_OP = 10
# # Cost of the user's own code, measured on CPython 3.12 (the server is assumed to run Python)
# STEP_CPU = 0.02             # one statement executed
# SCAN_CPU = 0.004            # one element checked by `x in some_list`, min, max, sum
# SORT_CPU = 0.004            # one unit of n*log2(n) in sorted()
# CHAR_SEARCH_CPU = 0.0002    # one character searched by `"ab" in text`, find, replace, split, ...
# CHAR_COPY_CPU = 0.00002     # one character copied by +, slicing, f-strings, join, lower, ...
# MAX_STEPS = 1_000_000
# CPU_MODE = "measure"        # "count": charge from the table above (repeatable)
#                             # "measure": time the user's code with the CPU clock, like LeetCode (varies run to run)
#                             # "fixed": user code costs only APP_CPU_PER_REQUEST (used by the correctness test)
# MEASURE_LIMIT_S = 0.05      # measure mode: CPU seconds allowed between two helper calls


# class TimeLimit(Exception):
#     pass


# def _on_time_limit(signum, frame):
#     raise TimeLimit("time limit exceeded: over 50 ms of CPU without a helper call")


# signal.signal(signal.SIGVTALRM, _on_time_limit)


# def _start_clock():
#     if CPU_MODE == "measure":
#         signal.setitimer(signal.ITIMER_VIRTUAL, MEASURE_LIMIT_S)
#     return time.thread_time_ns()


# def _stop_clock():
#     if CPU_MODE == "measure":
#         signal.setitimer(signal.ITIMER_VIRTUAL, 0)       # statements allowed between two helper calls (the "time limit exceeded" check)

# # One profile per database engine. Times are CPU microseconds; the rest is structure.
# ENGINES = {
#     "postgres": {
#         "cpu_read": 70, "cpu_write": 80,   # measured with pgbench, one client, data in memory
#         "read_pages": 1,                   # B-tree: index stays in memory, the row's page may be on disk
#         "write_pages": 1,                  # the page being changed must be in memory first
#         "commit": "flush",                 # a write waits for the log to reach disk
#         "conditional_trips": 0,            # insert-if-absent is native (unique index)
#     },
#     "mongodb": {
#         "cpu_read": 70, "cpu_write": 80,   # not measured: assumed equal to postgres
#         "read_pages": 1, "write_pages": 1, # also a B-tree
#         "commit": "flush",                 # journaled writes; set "commit": "async" on the node for j:false
#         "conditional_trips": 0,
#     },
#     "cassandra": {
#         "cpu_read": 150, "cpu_write": 60,  # not measured: rough guesses
#         "read_pages": 2,                   # LSM: a read may have to look in more than one file
#         "write_pages": 0,                  # LSM: writes append, nothing is read first
#         "commit": "async",                 # periodic commit log sync: acknowledged before the flush
#         "conditional_trips": 3,            # insert-if-absent runs a consensus round: extra round trips
#     },
# }
# CLIENT_TIMEOUT = 1_000_000  # 1 s

# TIERS = {
#     "small":  {"cores": 2,  "ram_gb": 4,  "iops": 3000},
#     "medium": {"cores": 4,  "ram_gb": 8,  "iops": 15000},
#     "large":  {"cores": 16, "ram_gb": 32, "iops": 60000},
# }
# THREADS_PER_CORE = 25
# ROWS_PER_GB = 1_000_000     # rows that fit in 1 GB of database or cache memory
# PRICE_PER_HOUR = {
#     "app_server":    {"small": 0.04, "medium": 0.10, "large": 0.32},
#     "database":      {"small": 0.08, "medium": 0.20, "large": 0.64},
#     "cache":         {"small": 0.03, "medium": 0.075, "large": 0.24},
#     "load_balancer": 0.02,
# }

# METER = [0.0]   # CPU microseconds used by user code since the last flush
# SIM = None      # the simulation currently running (one at a time)


# MAX_CALL_DEPTH = 8          # server-to-server calls deeper than this return 508 (stops loops)


# def _rooted_at_self(f):
#     """True for self.x, self.x.y, ... : calls that leave the user's code through the door."""
#     while isinstance(f, ast.Attribute):
#         f = f.value
#     return isinstance(f, ast.Name) and f.id == "self"


# class Unavailable(Exception):
#     pass


# # ---------------------------------------------------------------- 2. RESOURCES
# class Pool:
#     """A limited resource: cores, disk slots, threads."""

#     def __init__(self, env, name, capacity):
#         self.env, self.name, self.capacity = env, name, capacity
#         self.res = simpy.Resource(env, capacity)
#         self.busy = 0
#         self.max_queue = 0

#     def use(self, duration):
#         self.max_queue = max(self.max_queue, len(self.res.queue))
#         with self.res.request() as slot:
#             yield slot
#             yield self.env.timeout(duration)
#         self.busy += duration


# # ---------------------------------------------------------------- 3. COMPONENTS
# class GroupCommit:
#     """Many commits share one log flush. A commit that arrives during a flush waits for the next one."""

#     def __init__(self, env, disk):
#         self.env, self.disk = env, disk
#         self.next_batch = None
#         self.running = False
#         self.commits = self.flushes = 0

#     def wait(self):
#         if self.next_batch is None:
#             self.next_batch = self.env.event()
#         batch = self.next_batch
#         self.commits += 1
#         if not self.running:
#             self.running = True
#             self.env.process(self._loop())
#         yield batch

#     def _loop(self):
#         while self.next_batch is not None:
#             batch, self.next_batch = self.next_batch, None
#             yield from self.disk.use(LOG_FLUSH)
#             self.flushes += 1
#             batch.succeed()
#         self.running = False


# class Database:
#     def __init__(self, sim, name, cfg):
#         tier = TIERS[cfg["tier"]]
#         self.sim, self.env, self.name = sim, sim.env, name
#         self.engine = ENGINES[cfg.get("engine", "postgres")]
#         self.commit = cfg.get("commit", self.engine["commit"])
#         self.cpu = sim.pool(name + ".cpu", tier["cores"])
#         self.disk = sim.pool(name + ".disk", tier["iops"] // 1000)
#         self.log = GroupCommit(self.env, self.disk)
#         # Real memory: which rows are currently in RAM, least recently used first.
#         # Scaled like the cache: 4 GB holds 4M of the 20M pretend rows, so 20% of the real rows here.
#         self.memory = OrderedDict()
#         self.memory_rows = max(1, int(tier["ram_gb"] * ROWS_PER_GB / sim.scale))
#         self.disk_reads = 0
#         self.tables = {}
#         self.down = False

#     def _in_memory(self, table, key):
#         """True if the row is in RAM. Marks it as recently used, and loads it if it exists on disk."""
#         k = (table, key)
#         if k in self.memory:
#             self.memory.move_to_end(k)
#             return True
#         if key not in self._t(table):          # missing rows: the index (kept in RAM) already says so
#             return True
#         self.memory[k] = True                  # it is about to be read from disk
#         while len(self.memory) > self.memory_rows:
#             self.memory.popitem(last=False)
#         return False

#     def _remember(self, table, key):
#         k = (table, key)
#         self.memory[k] = True
#         self.memory.move_to_end(k)
#         while len(self.memory) > self.memory_rows:
#             self.memory.popitem(last=False)

#     def _op(self, apply, table, key, write=False, conditional=False):
#         e = self.engine
#         yield self.env.timeout(NET_HOP)
#         if self.down:
#             raise Unavailable(self.name)
#         if conditional:
#             yield self.env.timeout(2 * NET_HOP * e["conditional_trips"])
#         yield from self.cpu.use(e["cpu_write"] if write else e["cpu_read"])
#         needs_row = (e["write_pages"] > 0) if write else True
#         if needs_row and not self._in_memory(table, key):
#             for _ in range(e["read_pages"]):
#                 self.disk_reads += 1
#                 yield from self.disk.use(DISK_READ)
#         if write and self.commit == "flush":
#             yield from self.log.wait()
#         result = apply()            # the data changes at one instant: atomic
#         if write and key in self._t(table):
#             self._remember(table, key)
#         yield self.env.timeout(NET_HOP)
#         return result

#     def _t(self, table):
#         return self.tables.setdefault(table, {})

#     def get(self, table, key):
#         return (yield from self._op(lambda: self._t(table).get(key), table, key))

#     def insert(self, table, key, value):
#         def apply():
#             t = self._t(table)
#             if key in t:
#                 return False
#             t[key] = value
#             return True
#         return (yield from self._op(apply, table, key, write=True, conditional=True))

#     def put(self, table, key, value):
#         def apply():
#             self._t(table)[key] = value
#             return True
#         return (yield from self._op(apply, table, key, write=True))

#     def delete(self, table, key):
#         return (yield from self._op(lambda: self._t(table).pop(key, None) is not None, table, key, write=True))

#     def incr(self, table, key, by=1):
#         def apply():
#             t = self._t(table)
#             t[key] = t.get(key, 0) + by
#             return t[key]
#         return (yield from self._op(apply, table, key, write=True))


# class Cache:
#     def __init__(self, sim, name, cfg):
#         tier = TIERS[cfg["tier"]]
#         self.sim, self.env, self.name = sim, sim.env, name
#         self.cpu = sim.pool(name + ".cpu", 1)       # single-threaded, like Redis
#         self.max_items = max(1, int(tier["ram_gb"] * ROWS_PER_GB / sim.scale))
#         self.data = OrderedDict()
#         self.hits = self.misses = 0
#         self.down = False

#     def _op(self, apply):
#         yield self.env.timeout(NET_HOP)
#         if self.down:
#             raise Unavailable(self.name)
#         yield from self.cpu.use(CACHE_CPU_PER_OP)
#         result = apply()
#         yield self.env.timeout(NET_HOP)
#         return result

#     def get(self, key):
#         def apply():
#             if key in self.data:
#                 self.data.move_to_end(key)
#                 self.hits += 1
#                 return self.data[key]
#             self.misses += 1
#             return None
#         return (yield from self._op(apply))

#     def set(self, key, value):
#         def apply():
#             self.data[key] = value
#             self.data.move_to_end(key)
#             while len(self.data) > self.max_items:
#                 self.data.popitem(last=False)   # evict least recently used
#             return True
#         return (yield from self._op(apply))

#     def delete(self, key):
#         return (yield from self._op(lambda: self.data.pop(key, None) is not None))


# class DatabaseHandle:
#     METHODS = ("get", "insert", "put", "delete", "incr")

#     def __init__(self, ctx, target):
#         self._ctx, self._target = ctx, target

#     def get(self, table, key):           return (yield from self._ctx._call_node(self._target, "get", table, key))
#     def insert(self, table, key, value): return (yield from self._ctx._call_node(self._target, "insert", table, key, value))
#     def put(self, table, key, value):    return (yield from self._ctx._call_node(self._target, "put", table, key, value))
#     def delete(self, table, key):        return (yield from self._ctx._call_node(self._target, "delete", table, key))
#     def incr(self, table, key, by=1):    return (yield from self._ctx._call_node(self._target, "incr", table, key, by))


# class CacheHandle:
#     METHODS = ("get", "set", "delete")

#     def __init__(self, ctx, target):
#         self._ctx, self._target = ctx, target

#     def get(self, key):        return (yield from self._ctx._call_node(self._target, "get", key))
#     def set(self, key, value): return (yield from self._ctx._call_node(self._target, "set", key, value))
#     def delete(self, key):     return (yield from self._ctx._call_node(self._target, "delete", key))


# class ServiceHandle:
#     """Another app server, or a load balancer in front of app servers: call one of its request types."""
#     METHODS = ("call",)

#     def __init__(self, ctx, target):
#         self._ctx, self._target = ctx, target

#     def call(self, request_type, payload=None):
#         return (yield from self._ctx._call_service(self._target, request_type, payload or {}))


# def _wait(simulated_work):
#     """Called from inside user code (greenlet mode): hand the work to the simulator and sleep until it is done."""
#     return greenlet.getcurrent().parent.switch(simulated_work)


# def _run_in_greenlet(fn, me, payload):
#     """Run one handler as a plain function. Each time it waits, run that work in simulated time, then resume it."""
#     g = greenlet.greenlet(fn)
#     msg = g.switch(me, payload)            # runs until the first database/cache/server call, or the end
#     while not g.dead:
#         try:
#             value = yield from msg         # the waited-for work, in simulated time (other requests run meanwhile)
#         except BaseException as e:
#             msg = g.throw(e)               # e.g. Unavailable: raised inside the user's code, where it can be caught
#         else:
#             msg = g.switch(value)          # resume the user's code with the result
#     return msg                             # the handler's return value


# class BlockingHandle:
#     def __init__(self, handle):
#         self._handle = handle

#     def __getattr__(self, name):
#         method = getattr(self._handle, name)
#         return lambda *a, **k: _wait(method(*a, **k))


# class UserSelf:
#     """`self` inside user code in greenlet mode: same names as Ctx, but every call simply returns its result."""
#     def __init__(self, ctx):
#         self._ctx = ctx

#     def __getattr__(self, name):
#         target = getattr(self._ctx, name)
#         if isinstance(target, (DatabaseHandle, CacheHandle, ServiceHandle)):
#             return BlockingHandle(target)
#         if callable(target):
#             return lambda *a, **k: _wait(target(*a, **k))
#         return target


# HANDLES = {"database": DatabaseHandle, "cache": CacheHandle,
#            "app_server": ServiceHandle, "load_balancer": ServiceHandle}


# class Ctx:
#     """This is `self` inside user code. One per request."""

#     def __init__(self, inst, rid=0, depth=0):
#         self._inst = inst
#         self._rid, self._depth = rid, depth
#         for target in inst.sim.wires.get(inst.node, []):     # self.db, self.cache, self.auth ...
#             kind = inst.sim.design["nodes"][target]["kind"]
#             if kind in HANDLES:
#                 setattr(self, target, HANDLES[kind](self, target))
#         self._cpu = APP_CPU_PER_REQUEST
#         self._code_us = 0.0                         # measured time of the user's own code, all pieces
#         self._mark = _start_clock()

#     def _burn(self):
#         _stop_clock()
#         if CPU_MODE == "measure":
#             METER[0] = (time.thread_time_ns() - self._mark) / 1000
#         elif CPU_MODE == "fixed":
#             METER[0] = 0.0
#         self._code_us += METER[0]
#         cpu = self._cpu + METER[0]
#         METER[0] = 0.0
#         STEPS[0] = 0
#         self._cpu = 0
#         if cpu >= 1:
#             start = self._inst.env.now
#             yield from self._inst.cpu.use(round(cpu))
#             self._inst.sim.record(self._rid, self._inst.name, self._inst.name, "code", start, self._inst.env.now)

#     def _call_node(self, target, method, *args):
#         """The door for a database or cache: stop the clock, let the component spend simulated time, restart."""
#         yield from self._burn()
#         start = self._inst.env.now
#         result = yield from getattr(self._inst.sim.nodes[target], method)(*args)
#         self._inst.sim.record(self._rid, self._inst.node, target, method, start, self._inst.env.now)
#         self._mark = _start_clock()
#         return result

#     def _call_service(self, target, request_type, payload):
#         """The door for another server: its handler runs on its own threads and cores, then its response comes back."""
#         yield from self._burn()
#         if self._depth + 1 > MAX_CALL_DEPTH:
#             resp = {"status": 508, "body": {"error": f"call chain deeper than {MAX_CALL_DEPTH}: is there a loop?"}}
#         else:
#             try:
#                 payload = json.loads(json.dumps(payload))     # crosses the network: only plain data survives
#                 resp = yield from self._inst.sim.send(self._inst.node, target, request_type, payload,
#                                                       self._rid, self._depth + 1)
#                 resp = json.loads(json.dumps(resp))
#             except TypeError as e:
#                 resp = {"status": 500, "body": {"error": f"payload is not plain data: {e}"}}
#         self._mark = _start_clock()
#         return resp

#     def _call(self, kind, method, *args):
#         yield from self._burn()
#         result = yield from getattr(self._inst.dep(kind), method)(*args)
#         self._mark = _start_clock()                 # user code resumes now
#         return result

#     def db_get(self, table, key):           return (yield from self._call("database", "get", table, key))
#     def db_insert(self, table, key, value): return (yield from self._call("database", "insert", table, key, value))
#     def db_put(self, table, key, value):    return (yield from self._call("database", "put", table, key, value))
#     def db_delete(self, table, key):        return (yield from self._call("database", "delete", table, key))
#     def db_incr(self, table, key, by=1):    return (yield from self._call("database", "incr", table, key, by))
#     def cache_get(self, key):               return (yield from self._call("cache", "get", key))
#     def cache_set(self, key, value):        return (yield from self._call("cache", "set", key, value))
#     def cache_delete(self, key):            return (yield from self._call("cache", "delete", key))


# class AppInstance:
#     def __init__(self, sim, node, name, cfg):
#         tier = TIERS[cfg["tier"]]
#         self.sim, self.env, self.node, self.name = sim, sim.env, node, name
#         self.cpu = sim.pool(name + ".cpu", tier["cores"])
#         self.threads = sim.pool(name + ".threads", tier["cores"] * THREADS_PER_CORE)

#     def dep(self, kind):
#         for target in self.sim.wires.get(self.node, []):
#             if self.sim.design["nodes"][target]["kind"] == kind:
#                 return self.sim.nodes[target]
#         raise RuntimeError(f"{self.node} is not wired to a {kind}")

#     def handle(self, rtype, payload, rid=0, depth=0):
#         fn = self.sim.handlers[self.node].get("handle_" + rtype)
#         if fn is None:
#             return {"status": 501, "body": {"error": f"no handler for {rtype}"}}
#         t = self.threads
#         t.max_queue = max(t.max_queue, len(t.res.queue))
#         with t.res.request() as slot:
#             yield slot
#             start = self.env.now
#             METER[0] = 0.0
#             ctx = Ctx(self, rid, depth)
#             STEPS[0] = 0
#             try:
#                 if PAUSE_MODE == "greenlet":
#                     resp = yield from _run_in_greenlet(fn, UserSelf(ctx), dict(payload))
#                 else:
#                     resp = yield from fn(ctx, dict(payload))
#             except Unavailable as e:
#                 resp = {"status": 503, "body": {"error": f"{e} unavailable"}}
#             except Exception as e:
#                 line = [f.lineno for f in traceback.extract_tb(e.__traceback__) if f.filename == self.node]
#                 resp = {"status": 500, "body": {"error": f"{type(e).__name__}: {e}", "line": line[-1] if line else None}}
#             yield from ctx._burn()
#             t.busy += self.env.now - start
#             self.sim.code_log.append((rtype, ctx._code_us))
#         if not (isinstance(resp, dict) and "status" in resp):
#             resp = {"status": 500, "body": {"error": "handler did not return response(...)"}}
#         return resp


# class AppServer:
#     def __init__(self, sim, name, cfg):
#         self.instances = [AppInstance(sim, name, f"{name}[{i}]", cfg) for i in range(cfg.get("instances", 1))]
#         self.next = 0

#     def handle(self, rtype, payload, rid=0, depth=0):
#         inst = self.instances[self.next % len(self.instances)]
#         self.next += 1
#         return (yield from inst.handle(rtype, payload, rid, depth))


# class LoadBalancer:
#     def __init__(self, sim, name, cfg):
#         self.sim, self.env, self.name = sim, sim.env, name
#         self.next = 0

#     def handle(self, rtype, payload, rid=0, depth=0):
#         targets = self.sim.wires[self.name]
#         target = targets[self.next % len(targets)]
#         self.next += 1
#         yield self.env.timeout(LB_DELAY)
#         return (yield from self.sim.send(self.name, target, rtype, payload, rid, depth))


# KINDS = {"load_balancer": LoadBalancer, "app_server": AppServer, "database": Database, "cache": Cache}


# # ---------------------------------------------------------------- 4. USER CODE
# ALLOWED_NODES = (
#     ast.Module, ast.FunctionDef, ast.arguments, ast.arg, ast.Return, ast.Assign, ast.AugAssign, ast.AnnAssign,
#     ast.If, ast.For, ast.While, ast.Break, ast.Continue, ast.Pass, ast.Expr, ast.Try, ast.ExceptHandler,
#     ast.Call, ast.keyword, ast.Name, ast.Attribute, ast.Constant, ast.Dict, ast.List, ast.Tuple, ast.Set,
#     ast.Subscript, ast.Slice, ast.BinOp, ast.BoolOp, ast.UnaryOp, ast.Compare, ast.IfExp, ast.Starred,
#     ast.JoinedStr, ast.FormattedValue, ast.expr_context, ast.operator, ast.boolop, ast.unaryop, ast.cmpop,
#     ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp, ast.comprehension, ast.Lambda,
#     ast.Import, ast.ImportFrom, ast.alias,
# )

# # Modules user code may import. Pure computation only: no files, network, processes or real clock.
# ALLOWED_MODULES = {"math", "collections", "heapq", "bisect", "itertools", "functools", "string",
#                    "json", "re", "typing", "dataclasses"}

# # Attributes that lead out of the sandbox even without underscores (frames, code objects, format tricks).
# BLOCKED_ATTRS = {"format", "format_map", "mro", "gi_frame", "gi_code", "gi_yieldfrom", "cr_frame", "ag_frame",
#                  "f_back", "f_globals", "f_locals", "f_builtins", "f_code", "tb_frame", "tb_next", "co_code"}

# HELPERS = {n for n in dir(Ctx) if not n.startswith("_")}


# def check_user_code(tree, name, wired=None):
#     wired = wired or {}
#     def fail(node, msg):
#         raise SyntaxError(f"{name} line {getattr(node, 'lineno', '?')}: {msg}")
#     for top in tree.body:
#         if not isinstance(top, (ast.FunctionDef, ast.Assign, ast.AnnAssign, ast.Import, ast.ImportFrom)):
#             fail(top, "only imports, def and simple assignments are allowed at the top level")
#     for node in ast.walk(tree):
#         if not isinstance(node, ALLOWED_NODES):
#             fail(node, f"{type(node).__name__} is not allowed")
#         if isinstance(node, (ast.Import, ast.ImportFrom)):
#             mods = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""]
#             for m in mods:
#                 if m.split(".")[0] not in ALLOWED_MODULES | set(SIM_MODULES):
#                     fail(node, f"module '{m}' is not available. Allowed: "
#                                + ", ".join(sorted(ALLOWED_MODULES | set(SIM_MODULES))))
#         if isinstance(node, ast.Name) and node.id.startswith("_"):
#             fail(node, "names starting with _ are not allowed")
#         if isinstance(node, ast.Attribute):
#             on_self = isinstance(node.value, ast.Name) and node.value.id == "self"
#             if on_self and node.attr not in HELPERS and node.attr not in wired:
#                 fail(node, f"self.{node.attr} does not exist. This server is wired to: "
#                            + (", ".join(sorted(wired)) or "nothing yet"))
#             on_handle = (isinstance(node.value, ast.Attribute) and isinstance(node.value.value, ast.Name)
#                          and node.value.value.id == "self" and node.value.attr in wired)
#             if on_handle:
#                 kind = wired[node.value.attr]
#                 allowed = HANDLES[kind].METHODS if kind in HANDLES else ()
#                 if node.attr not in allowed:
#                     fail(node, f"self.{node.value.attr} ({kind}) has no '{node.attr}'. Available: "
#                                + ", ".join(allowed))
#             if node.attr.startswith("_") or node.attr in BLOCKED_ATTRS:
#                 fail(node, f".{node.attr} is not available")
#         if PAUSE_MODE == "rewrite" and isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp, ast.Lambda)):
#             for inner in ast.walk(node):
#                 if isinstance(inner, ast.Call) and _rooted_at_self(inner.func):
#                     fail(inner, "database and cache calls cannot go inside a comprehension or lambda; "
#                                 "use a normal for loop")
#         if isinstance(node, ast.Try) and (node.finalbody or node.orelse):
#             fail(node, "only try/except is allowed")
#         if isinstance(node, ast.ExceptHandler):
#             if not (isinstance(node.type, ast.Name) and node.type.id == "Unavailable"):
#                 fail(node, "only `except Unavailable:` is allowed")


# def _name(n):
#     return ast.Name(id=n, ctx=ast.Load())


# def _call(fn, *args):
#     return ast.Call(func=_name(fn), args=list(args), keywords=[])


# class Rewriter(ast.NodeTransformer):
#     """Rewrite user code so that it (1) can pause on helper calls and (2) pays for the work it does."""

#     def __init__(self, user_funcs, meter=True, pause=True):
#         self.pause = pause
#         self.user_funcs = user_funcs
#         self.meter = meter

#     def visit_FunctionDef(self, node):
#         self.generic_visit(node)
#         if self.pause:
#             node.body.insert(0, ast.parse("if False:\n    yield").body[0])
#         return node

#     def visit_Call(self, node):
#         self.generic_visit(node)
#         f = node.func
#         helper = _rooted_at_self(f) and isinstance(f, ast.Attribute)
#         user = isinstance(f, ast.Name) and f.id in self.user_funcs
#         if (helper or user) and self.pause:
#             return ast.copy_location(ast.YieldFrom(value=node), node)
#         if helper or user:
#             return node
#         if isinstance(f, ast.Attribute) and self.meter:        # text.lower(), parts.append(x), ...
#             new = ast.Call(func=_name("__method"), args=[f.value, ast.Constant(f.attr)] + node.args,
#                            keywords=node.keywords)
#             return ast.copy_location(new, node)
#         return node

#     def visit_Compare(self, node):                             # x in y  ->  __contains(y, x)
#         self.generic_visit(node)
#         if self.meter and len(node.ops) == 1 and isinstance(node.ops[0], (ast.In, ast.NotIn)):
#             new = _call("__contains", node.comparators[0], node.left)
#             if isinstance(node.ops[0], ast.NotIn):
#                 new = ast.UnaryOp(op=ast.Not(), operand=new)
#             return ast.copy_location(new, node)
#         return node

#     def _sized(self, node):                                    # pay for the size of what was built
#         self.generic_visit(node)
#         if not self.meter:
#             return node
#         return ast.copy_location(_call("__sized", node), node)

#     def visit_BinOp(self, node):
#         return self._sized(node)

#     def visit_JoinedStr(self, node):
#         if not self.meter:
#             return node
#         return ast.copy_location(_call("__sized", node), node)

#     def visit_Subscript(self, node):
#         if isinstance(node.slice, ast.Slice) and isinstance(node.ctx, ast.Load):
#             return self._sized(node)
#         self.generic_visit(node)
#         return node


# def add_statement_steps(tree):
#     """Put a __step() call before every statement inside a function: one step per statement executed."""
#     for node in ast.walk(tree):
#         if isinstance(node, ast.Module):
#             continue
#         for field in ("body", "orelse", "finalbody"):
#             stmts = getattr(node, field, None)
#             if isinstance(stmts, list) and stmts and isinstance(stmts[0], ast.stmt):
#                 new = []
#                 for st in stmts:
#                     new.append(ast.copy_location(ast.Expr(_call("__step")), st))
#                     new.append(st)
#                 setattr(node, field, new)


# STEPS = [0]


# def _step():
#     METER[0] += STEP_CPU
#     STEPS[0] += 1
#     if STEPS[0] > MAX_STEPS:
#         raise RuntimeError("time limit exceeded: over 1,000,000 statements without a helper call")


# def _contains(container, item):
#     if isinstance(container, str):
#         METER[0] += CHAR_SEARCH_CPU * len(container)
#     elif isinstance(container, (list, tuple)):
#         METER[0] += SCAN_CPU * len(container)              # a list is searched element by element
#     return item in container                               # dict and set lookups cost nothing extra


# def _sized(value):
#     if isinstance(value, (str, list, tuple)):
#         METER[0] += CHAR_COPY_CPU * len(value) if isinstance(value, str) else SCAN_CPU * len(value)
#     return value


# def _method(obj, name, *args, **kwargs):
#     result = getattr(obj, name)(*args, **kwargs)
#     if isinstance(obj, str):
#         searched = len(obj) if name in ("find", "replace", "split", "startswith", "endswith") else 0
#         METER[0] += CHAR_SEARCH_CPU * searched
#         if name == "join":
#             METER[0] += CHAR_COPY_CPU * len(result) + SCAN_CPU * len(args[0])
#         elif isinstance(result, str):
#             METER[0] += CHAR_COPY_CPU * len(result)
#     elif name in ("keys", "values", "items"):
#         result = list(result)
#         METER[0] += SCAN_CPU * len(result)
#     return result


# def _sorted(items, **kwargs):
#     items = list(items)
#     n = len(items)
#     METER[0] += SORT_CPU * n * max(1, n.bit_length())
#     return sorted(items, **kwargs)


# def _linear(fn):
#     def wrapped(*args):
#         if len(args) == 1 and isinstance(args[0], (list, tuple, str)):
#             METER[0] += SCAN_CPU * len(args[0])
#         return fn(*args)
#     return wrapped


# _B62 = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"


# def _base62(n):
#     METER[0] += 0.6
#     n, out = int(n), ""
#     if n == 0:
#         return "0"
#     while n > 0:
#         n, r = divmod(n, 62)
#         out = _B62[r] + out
#     return out


# def _md5(s):
#     METER[0] += 0.5 + 0.0015 * len(s)
#     return hashlib.md5(s.encode()).hexdigest()


# def _sha256(s):
#     METER[0] += 0.5 + 0.0026 * len(s)
#     return hashlib.sha256(s.encode()).hexdigest()


# def _range(*args):
#     return range(*args)          # long loops are stopped by the time limit instead


# def _random_int(lo, hi):
#     METER[0] += 0.1
#     return SIM.rng("user").randint(lo, hi)


# def _random_string(n):
#     METER[0] += 0.1 * n
#     return "".join(SIM.rng("user").choice(_B62) for _ in range(n))


# def _user_rng():
#     return SIM.rng("user")


# # These replace the real modules: same names, but seeded randomness and simulated time,
# # so the same design gives the same result on every run.
# SIM_MODULES = {
#     "random": types.SimpleNamespace(
#         random=lambda: _user_rng().random(), randint=lambda a, b: _user_rng().randint(a, b),
#         choice=lambda seq: _user_rng().choice(seq), shuffle=lambda seq: _user_rng().shuffle(seq),
#         sample=lambda pop, k: _user_rng().sample(pop, k), uniform=lambda a, b: _user_rng().uniform(a, b)),
#     "time": types.SimpleNamespace(time=lambda: SIM.env.now / 1_000_000),
#     "uuid": types.SimpleNamespace(uuid4=lambda: uuid.UUID(int=_user_rng().getrandbits(128), version=4)),
#     "hashlib": types.SimpleNamespace(md5=hashlib.md5, sha1=hashlib.sha1, sha256=hashlib.sha256),
# }


# def _safe_import(name, globals=None, locals=None, fromlist=(), level=0):
#     root = name.split(".")[0]
#     if root in SIM_MODULES:
#         return SIM_MODULES[root]
#     if root in ALLOWED_MODULES and level == 0:
#         return __import__(name, globals, locals, fromlist, level)
#     raise ImportError(f"module '{name}' is not available")


# SAFE_BUILTINS = {
#     "__import__": _safe_import,
#     "list": list, "dict": dict, "set": set, "tuple": tuple, "enumerate": enumerate, "zip": zip,
#     "reversed": reversed, "any": any, "all": all, "round": round, "isinstance": isinstance,
#     "ValueError": ValueError, "KeyError": KeyError,
#     "len": len, "str": str, "int": int, "float": float, "bool": bool, "min": _linear(min), "max": _linear(max), "abs": abs,
#     "sorted": _sorted, "sum": _linear(sum), "range": _range, "is_str": lambda x: isinstance(x, str),
#     "base62": _base62, "md5": _md5, "sha256": _sha256, "random_int": _random_int, "random_string": _random_string,
#     "now": lambda: SIM.env.now / 1000,
#     "response": lambda status, body=None: {"status": status, "body": body or {}},
#     "Unavailable": Unavailable,
# }


# def compile_user_code(source, name, wired=None):
#     tree = ast.parse(source, filename=name)
#     check_user_code(tree, name, wired or {})
#     user_funcs = {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}
#     tree = Rewriter(user_funcs, meter=CPU_MODE == "count", pause=PAUSE_MODE == "rewrite").visit(tree)
#     if CPU_MODE == "count":
#         add_statement_steps(tree)
#     tree = ast.fix_missing_locations(tree)
#     scope = {"__builtins__": {"__import__": _safe_import}, "__step": _step, "__contains": _contains,
#              "__sized": _sized, "__method": _method, **SAFE_BUILTINS}
#     exec(compile(tree, name, "exec"), scope)
#     return {n: scope[n] for n in user_funcs}


# # ---------------------------------------------------------------- 5. THE SIMULATION
# class Sim:
#     def __init__(self, design, question, seed=0):
#         global SIM
#         SIM = self
#         self.design, self.seed = design, seed
#         self.code_log = []          # (request type, measured user-code microseconds) per request
#         self.trace, self.keep_trace, self.next_rid = [], False, 0
#         self.env = simpy.Environment()
#         self._rngs = {}
#         self.pools = []
#         self.modelled_rows = question["modelled_rows"]
#         self.scale = question["modelled_rows"] / question["seed_rows"]
#         self.wires = {}
#         for a, b in design["wires"]:
#             self.wires.setdefault(a, []).append(b)
#         self.handlers = {n: compile_user_code(c["code"], n, {t: design["nodes"][t]["kind"] for t in self.wires.get(n, [])})
#                          for n, c in design["nodes"].items() if c["kind"] == "app_server"}
#         self.nodes = {n: KINDS[c["kind"]](self, n, c) for n, c in design["nodes"].items() if c["kind"] != "client"}
#         self.entry = self.wires["client"][0]

#     def rng(self, name):
#         if name not in self._rngs:
#             self._rngs[name] = random.Random(f"{self.seed}/{name}")
#         return self._rngs[name]

#     def pool(self, name, capacity):
#         p = Pool(self.env, name, capacity)
#         self.pools.append(p)
#         return p

#     def send(self, src, target, rtype, payload, rid=0, depth=0):
#         """One request travels src -> target, is handled there, and the response travels back."""
#         start = self.env.now
#         yield self.env.timeout(NET_HOP)
#         resp = yield from self.nodes[target].handle(rtype, payload, rid, depth)
#         yield self.env.timeout(NET_HOP)
#         self.record(rid, src, target, rtype, start, self.env.now, resp.get("status"))
#         return resp

#     def client_send(self, rtype, payload):
#         self.next_rid += 1
#         return (yield from self.send("client", self.entry, rtype, payload, self.next_rid, 0))

#     def record(self, rid, src, dst, what, start, end, status=None):
#         if self.keep_trace:
#             self.trace.append({"req": rid, "from": src, "to": dst, "what": what,
#                                "start": start, "end": end, "status": status})


# def cost_per_hour(design):
#     total = 0.0
#     for cfg in design["nodes"].values():
#         price = PRICE_PER_HOUR.get(cfg["kind"], 0)
#         if isinstance(price, dict):
#             price = price[cfg["tier"]] * cfg.get("instances", 1)
#         total += price
#     return round(total, 3)



# # ---------------------------------------------------------------- 6. QUESTION + SOLUTION
# question = {
#     "id": "url-shortener",
#     "modelled_rows": 20_000_000,   # how big the real dataset is supposed to be
#     "seed_rows": 2000,             # how many rows the load test really creates
# }

# APP_CODE = '''
# ALIAS_CHARS = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-"

# def valid_url(url):
#     if not is_str(url) or len(url) > 2048:
#         return False
#     for prefix in ["http://", "https://"]:
#         if url.startswith(prefix) and len(url) > len(prefix):
#             return True
#     return False

# def valid_alias(alias):
#     if not is_str(alias) or len(alias) < 3 or len(alias) > 16:
#         return False
#     for ch in alias:
#         if ch not in ALIAS_CHARS:
#             return False
#     return True

# def handle_createShortUrl(self, req):
#     url = req.get("longUrl")
#     if not valid_url(url):
#         return response(400, {"error": "invalid longUrl"})
#     alias = req.get("customAlias")
#     if alias is not None:
#         if not valid_alias(alias):
#             return response(400, {"error": "invalid customAlias"})
#         if not self.db_insert("urls", alias, url):
#             return response(409, {"error": "alias taken"})
#         return response(201, {"shortCode": alias})
#     for attempt in range(5):
#         code = base62(self.db_incr("counters", "next"))
#         if self.db_insert("urls", code, url):
#             return response(201, {"shortCode": code})
#     return response(500, {"error": "could not allocate a code"})

# def handle_getLongUrl(self, req):
#     code = req.get("shortCode")
#     if not is_str(code) or len(code) == 0:
#         return response(400, {"error": "invalid shortCode"})
#     url = None
#     try:
#         url = self.cache_get(code)
#     except Unavailable:
#         pass
#     if url is None:
#         url = self.db_get("urls", code)
#         if url is None:
#             return response(404, {"error": "not found"})
#         try:
#             self.cache_set(code, url)
#         except Unavailable:
#             pass
#     return response(200, {"longUrl": url})

# def handle_deleteShortUrl(self, req):
#     code = req.get("shortCode")
#     if not is_str(code) or len(code) == 0:
#         return response(400, {"error": "invalid shortCode"})
#     if not self.db_delete("urls", code):
#         return response(404, {"error": "not found"})
#     try:
#         self.cache_delete(code)
#     except Unavailable:
#         pass
#     return response(200, {})
# '''

# design = {
#     "nodes": {
#         "client": {"kind": "client"},
#         "lb":     {"kind": "load_balancer"},
#         "app":    {"kind": "app_server", "tier": "small", "instances": 2, "code": APP_CODE},
#         "cache":  {"kind": "cache", "tier": "small"},
#         "db":     {"kind": "database", "tier": "small", "engine": "postgres"},
#     },
#     "wires": [("client", "lb"), ("lb", "app"), ("app", "cache"), ("app", "db")],
# }

# # ---------------------------------------------------------------- 7. TEST RUNNER
# CODE_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")


# def dig(obj, path):
#     for part in path.split("."):
#         obj = obj.get(part) if isinstance(obj, dict) else None
#     return obj


# def fill(value, saved):
#     if isinstance(value, str) and value.startswith("$") and value[1:] in saved:
#         return saved[value[1:]]
#     if isinstance(value, dict):
#         return {k: fill(v, saved) for k, v in value.items()}
#     return value


# def mismatch(expected, actual, saved, where="response"):
#     """Return None when actual matches expected, else a message."""
#     if isinstance(expected, dict):
#         if not isinstance(actual, dict):
#             return f"{where}: expected an object, got {actual!r}"
#         for k, v in expected.items():
#             err = mismatch(v, actual.get(k), saved, f"{where}.{k}")
#             if err:
#                 return err
#         return None
#     if isinstance(expected, list):                      # any of these values
#         return None if actual in expected else f"{where}: expected one of {expected}, got {actual!r}"
#     if expected == "$any_str":
#         return None if isinstance(actual, str) and actual else f"{where}: expected a non-empty string, got {actual!r}"
#     if expected == "$generated_code":
#         ok = isinstance(actual, str) and 1 <= len(actual) <= 8 and set(actual) <= CODE_CHARS
#         return None if ok else f"{where}: expected 1-8 letters/digits, got {actual!r}"
#     expected = fill(expected, saved)
#     return None if expected == actual else f"{where}: expected {expected!r}, got {actual!r}"


# def run_test_case(design, question, case):
#     global CPU_MODE
#     mode, CPU_MODE = CPU_MODE, "fixed"     # pass/fail must not depend on how fast this machine is
#     try:
#         return _run_test_case(design, question, case)
#     finally:
#         CPU_MODE = mode


# def _run_test_case(design, question, case):
#     sim = Sim(design, question, seed=0)
#     saved, failures = {}, []

#     def one(step, results):
#         payload = fill(step.get("payload", {}), saved)
#         resp = yield from sim.client_send(step["send"], payload)
#         results.append((step, payload, resp))

#     def check(step, payload, resp):
#         if "expect" in step:
#             err = mismatch(step["expect"], resp, saved)
#             if err:
#                 detail = resp.get("body") if resp.get("status", 0) >= 500 else ""
#                 return f"{step['send']} {payload} -> {err} {detail}".rstrip()
#         for var, path in step.get("save", {}).items():
#             saved[var] = dig({"body": resp.get("body"), "status": resp.get("status"), "request": payload}, path)

#     def script():
#         for i, step in enumerate(case["steps"]):
#             results = []
#             if "parallel" in step:
#                 procs = [sim.env.process(one(s, results)) for s in step["parallel"]]
#                 yield sim.env.all_of(procs)
#                 err = None
#                 for s, payload, resp in results:
#                     err = err or check(s, payload, resp)
#                 counts = {}
#                 for _, _, resp in results:
#                     counts[resp["status"]] = counts.get(resp["status"], 0) + 1
#                 if not err and "expect_status_counts" in step and counts != step["expect_status_counts"]:
#                     err = f"status counts: expected {step['expect_status_counts']}, got {counts}"
#                 if not err and "unique" in step:
#                     values = [dig(resp, step["unique"]) for _, _, resp in results]
#                     if len(set(values)) != len(values):
#                         err = f"{step['unique']} repeated: {len(values) - len(set(values))} duplicates in {len(values)} responses"
#                 if not err and "save_where" in step:
#                     rule = step["save_where"]
#                     for s, payload, resp in results:
#                         if resp["status"] == rule["status"]:
#                             for var, path in rule["save"].items():
#                                 saved[var] = dig({"body": resp.get("body"), "request": payload}, path)
#             else:
#                 yield from one(step, results)
#                 err = check(*results[0])
#             if err:
#                 failures.append(f"step {i + 1}: {err}")
#                 return

#     sim.env.process(script())
#     sim.env.run()
#     return failures


# def run_test_cases(design, question, cases, verbose=True):
#     passed = 0
#     for case in cases:
#         try:
#             failures = run_test_case(design, question, case)
#         except SyntaxError as e:
#             failures = [str(e)]
#         passed += not failures
#         if verbose and failures:
#             print(f"FAIL  {case['name']}\n      {failures[0]}")
#     if verbose:
#         print(f"correctness: {passed}/{len(cases)} passed")
#     return passed, len(cases)


# # ---------------------------------------------------------------- 8. TEST CASES
# OK_URL = "https://example.com/a"


# def create(url=OK_URL, alias=None, status=201, save=None):
#     payload = {"longUrl": url}
#     if alias is not None:
#         payload["customAlias"] = alias
#     step = {"send": "createShortUrl", "payload": payload, "expect": {"status": status}}
#     if status == 201:
#         step["expect"]["body"] = {"shortCode": alias if alias is not None else "$generated_code"}
#     if save:
#         step["save"] = {save: "body.shortCode"}
#     return step


# def get(code, status=200, url=None):
#     step = {"send": "getLongUrl", "payload": {"shortCode": code}, "expect": {"status": status}}
#     if url is not None:
#         step["expect"]["body"] = {"longUrl": url}
#     return step


# def delete(code, status=200):
#     return {"send": "deleteShortUrl", "payload": {"shortCode": code}, "expect": {"status": status}}


# def raw(rtype, payload, status):
#     return {"send": rtype, "payload": payload, "expect": {"status": status}}


# test_cases = [
#     # ---- basic behaviour
#     {"name": "create returns 201 and a valid code",
#      "steps": [create()]},
#     {"name": "create then get returns the same url",
#      "steps": [create(save="c"), get("$c", 200, OK_URL)]},
#     {"name": "get is repeatable (second read may come from a cache)",
#      "steps": [create(save="c"), get("$c", 200, OK_URL), get("$c", 200, OK_URL), get("$c", 200, OK_URL)]},
#     {"name": "unknown code returns 404",
#      "steps": [get("nope123", 404)]},
#     {"name": "unknown code returns 404 even after other urls exist",
#      "steps": [create(), get("nope123", 404)]},
#     {"name": "two different urls get two different codes",
#      "steps": [create("https://example.com/1", save="a"), create("https://example.com/2", save="b"),
#                get("$a", 200, "https://example.com/1"), get("$b", 200, "https://example.com/2")]},
#     {"name": "same url twice: both codes resolve (same or different code is fine)",
#      "steps": [create(save="a"), create(save="b"), get("$a", 200, OK_URL), get("$b", 200, OK_URL)]},
#     {"name": "300 creates in a row: every code is valid and resolves to its own url",
#      "steps": [create(f"https://example.com/p/{i}", save=f"c{i}") for i in range(300)]
#               + [get(f"$c{i}", 200, f"https://example.com/p/{i}") for i in range(300)]},

#     # ---- url is stored exactly as given
#     {"name": "url with query string and fragment is returned unchanged",
#      "steps": [create("https://example.com/search?q=a+b&lang=en#top", save="c"),
#                get("$c", 200, "https://example.com/search?q=a+b&lang=en#top")]},
#     {"name": "url with non-ASCII characters is returned unchanged",
#      "steps": [create("https://example.com/caf\u00e9/\u6771\u4eac", save="c"),
#                get("$c", 200, "https://example.com/caf\u00e9/\u6771\u4eac")]},
#     {"name": "urls that differ only by case or trailing slash are different urls",
#      "steps": [create("https://example.com/Page", save="a"), create("https://example.com/page", save="b"),
#                create("https://example.com/page/", save="c"),
#                get("$a", 200, "https://example.com/Page"), get("$b", 200, "https://example.com/page"),
#                get("$c", 200, "https://example.com/page/")]},
#     {"name": "http scheme is accepted",
#      "steps": [create("http://example.com", save="c"), get("$c", 200, "http://example.com")]},
#     {"name": "url of exactly 2048 characters is accepted",
#      "steps": [create("https://example.com/" + "a" * 2028, save="c"),
#                get("$c", 200, "https://example.com/" + "a" * 2028)]},

#     # ---- createShortUrl validation
#     {"name": "missing longUrl returns 400",
#      "steps": [raw("createShortUrl", {}, 400)]},
#     {"name": "empty longUrl returns 400",
#      "steps": [create("", status=400)]},
#     {"name": "longUrl that is not a string returns 400",
#      "steps": [raw("createShortUrl", {"longUrl": 12345}, 400), raw("createShortUrl", {"longUrl": None}, 400),
#                raw("createShortUrl", {"longUrl": ["https://example.com"]}, 400)]},
#     {"name": "longUrl without http or https returns 400",
#      "steps": [create("example.com/a", status=400), create("ftp://example.com/a", status=400),
#                create("javascript:alert(1)", status=400), create(" https://example.com", status=400)]},
#     {"name": "scheme with nothing after it returns 400",
#      "steps": [create("https://", status=400), create("http://", status=400)]},
#     {"name": "url of 2049 characters returns 400",
#      "steps": [create("https://example.com/" + "a" * 2029, status=400)]},
#     {"name": "a rejected create stores nothing",
#      "steps": [create("not-a-url", alias="keepfree", status=400), get("keepfree", 404),
#                create(alias="keepfree"), get("keepfree", 200, OK_URL)]},

#     # ---- getLongUrl and deleteShortUrl validation
#     {"name": "get with missing, empty or non-string shortCode returns 400",
#      "steps": [raw("getLongUrl", {}, 400), raw("getLongUrl", {"shortCode": ""}, 400),
#                raw("getLongUrl", {"shortCode": 42}, 400)]},
#     {"name": "delete with missing, empty or non-string shortCode returns 400",
#      "steps": [raw("deleteShortUrl", {}, 400), raw("deleteShortUrl", {"shortCode": ""}, 400),
#                raw("deleteShortUrl", {"shortCode": 42}, 400)]},
#     {"name": "codes are case sensitive",
#      "steps": [create(alias="MyLink"), get("mylink", 404), get("MYLINK", 404), get("MyLink", 200, OK_URL)]},

#     # ---- custom alias
#     {"name": "custom alias is used as the code",
#      "steps": [create("https://example.com/docs", alias="my-docs_1"), get("my-docs_1", 200, "https://example.com/docs")]},
#     {"name": "alias length limits: 3 and 16 accepted, 2 and 17 rejected",
#      "steps": [create(alias="abc"), create(alias="a" * 16), create(alias="ab", status=400),
#                create(alias="a" * 17, status=400), create(alias="", status=400)]},
#     {"name": "alias with characters outside letters, digits, _ and - returns 400",
#      "steps": [create(alias="my link", status=400), create(alias="my/link", status=400),
#                create(alias="my.link", status=400), create(alias="caf\u00e9s", status=400),
#                create(alias="a?b=c", status=400)]},
#     {"name": "alias that is not a string returns 400",
#      "steps": [raw("createShortUrl", {"longUrl": OK_URL, "customAlias": 12345}, 400)]},
#     {"name": "taken alias returns 409 and the first mapping survives",
#      "steps": [create("https://example.com/first", alias="promo"), create("https://example.com/second", alias="promo", status=409),
#                get("promo", 200, "https://example.com/first")]},
#     {"name": "taken alias returns 409 even when the url is the same",
#      "steps": [create(alias="promo"), create(alias="promo", status=409)]},
#     {"name": "aliases that differ only by case are different aliases",
#      "steps": [create("https://example.com/1", alias="Sale"), create("https://example.com/2", alias="sale"),
#                get("Sale", 200, "https://example.com/1"), get("sale", 200, "https://example.com/2")]},
#     {"name": "alias equal to an existing generated code is refused",
#      "steps": [create("https://example.com/1"), create("https://example.com/2"), create("https://example.com/3"),
#                create("https://example.com/long-enough", save="c"),
#                {"send": "createShortUrl", "payload": {"longUrl": "https://example.com/evil", "customAlias": "$c"},
#                 "expect": {"status": [409, 400]}},
#                get("$c", 200, "https://example.com/long-enough")]},
#     {"name": "4000 generated codes never take over an existing alias",
#      "steps": [create(f"https://example.com/alias/{a}", alias=a) for a in ["100", "101", "10a", "10A", "1000"]]
#               + [create(f"https://example.com/g/{i}", save=f"c{i}") for i in range(4000)]
#               + [get(a, 200, f"https://example.com/alias/{a}") for a in ["100", "101", "10a", "10A", "1000"]]
#               + [get(f"$c{i}", 200, f"https://example.com/g/{i}") for i in (0, 99, 100, 255, 1295, 3843, 3844, 3999)]},

#     # ---- delete
#     {"name": "delete then get returns 404",
#      "steps": [create(save="c"), delete("$c"), get("$c", 404)]},
#     {"name": "delete after reads returns 404 (stale cache check)",
#      "steps": [create(save="c"), get("$c", 200, OK_URL), get("$c", 200, OK_URL), delete("$c"),
#                get("$c", 404), get("$c", 404)]},
#     {"name": "delete unknown code returns 404",
#      "steps": [delete("nope123", 404)]},
#     {"name": "second delete returns 404",
#      "steps": [create(save="c"), delete("$c"), delete("$c", 404)]},
#     {"name": "delete removes only that code",
#      "steps": [create("https://example.com/1", save="a"), create("https://example.com/2", save="b"),
#                delete("$a"), get("$a", 404), get("$b", 200, "https://example.com/2")]},
#     {"name": "alias can be reused after delete and points to the new url",
#      "steps": [create("https://example.com/old", alias="reuse"), get("reuse", 200, "https://example.com/old"),
#                delete("reuse"), get("reuse", 404),
#                create("https://example.com/new", alias="reuse"), get("reuse", 200, "https://example.com/new")]},
#     {"name": "a 404 is not remembered after the alias is created (negative cache check)",
#      "steps": [get("later", 404), get("later", 404), create(alias="later"), get("later", 200, OK_URL)]},

#     # ---- many requests at the same instant
#     {"name": "50 creates at once: all succeed with 50 different codes",
#      "steps": [{"parallel": [create(f"https://example.com/c/{i}", save=f"c{i}") for i in range(50)],
#                 "expect_status_counts": {201: 50}, "unique": "body.shortCode"}]
#               + [get(f"$c{i}", 200, f"https://example.com/c/{i}") for i in range(50)]},
#     {"name": "20 creates of one alias at once: exactly one wins and its url is stored",
#      "steps": [{"parallel": [{"send": "createShortUrl",
#                               "payload": {"longUrl": f"https://example.com/w/{i}", "customAlias": "race"},
#                               "expect": {"status": [201, 409]}} for i in range(20)],
#                 "expect_status_counts": {201: 1, 409: 19},
#                 "save_where": {"status": 201, "save": {"winner": "request.longUrl"}}},
#                get("race", 200, "$winner")]},
#     {"name": "40 gets of one code at once: all return the url",
#      "steps": [create(save="c"), {"parallel": [get("$c", 200, OK_URL) for _ in range(40)],
#                                   "expect_status_counts": {200: 40}}]},
#     {"name": "40 gets of an unknown code at once: all return 404",
#      "steps": [{"parallel": [get("ghost", 404) for _ in range(40)], "expect_status_counts": {404: 40}}]},
#     {"name": "10 deletes of one code at once: exactly one succeeds",
#      "steps": [create(save="c"), {"parallel": [{"send": "deleteShortUrl", "payload": {"shortCode": "$c"},
#                                                 "expect": {"status": [200, 404]}} for _ in range(10)],
#                                   "expect_status_counts": {200: 1, 404: 9}}, get("$c", 404)]},
#     {"name": "mixed creates and gets at once do not disturb each other",
#      "steps": [create("https://example.com/base", save="b"),
#                {"parallel": [create(f"https://example.com/m/{i}", save=f"c{i}") for i in range(20)]
#                             + [get("$b", 200, "https://example.com/base") for _ in range(20)],
#                 "expect_status_counts": {201: 20, 200: 20}},
#                ] + [get(f"$c{i}", 200, f"https://example.com/m/{i}") for i in range(20)]},
# ]


# # ---------------------------------------------------------------- 9. LOAD TEST
# load_test = {
#     "seed": 1,
#     "warmup_s": 2,
#     "duration_s": 10,
#     "read_rps": 3500,
#     "create_rps": 35,
#     "unknown_fraction": 0.02,
#     "zipf_theta": 1.1,
#     "slo": {"get_p99_ms": 5, "create_p99_ms": 20, "success_rate": 0.999},
#     "faults": [],        # e.g. {"at_s": 5, "node": "cache", "action": "down"}, {"at_s": 7, "node": "cache", "action": "up"}
# }


# def percentile(sorted_values, p):
#     if not sorted_values:
#         return None
#     return sorted_values[min(len(sorted_values) - 1, int(p * len(sorted_values)))]


# def run_load_test(design, question, spec, seed=None, verbose=True):
#     sim = Sim(design, question, seed=spec["seed"] if seed is None else seed)
#     env = sim.env
#     oracle = {}                      # code -> url: what a correct system must return
#     codes = []                       # seeded codes, most popular first
#     records = []                     # (type, start, latency, outcome)
#     wrong = []                       # correctness violations, with a message
#     started = [0]
#     S = 1_000_000

#     def request(rtype, payload, expect):
#         started[0] += 1
#         start = env.now
#         resp = yield from sim.client_send(rtype, payload)
#         latency = env.now - start
#         status, body = resp.get("status"), resp.get("body") or {}
#         outcome = "ok"
#         if status >= 500 or latency > CLIENT_TIMEOUT:
#             outcome = "failed"
#         elif rtype == "createShortUrl":
#             code = body.get("shortCode")
#             if status != 201 or not (isinstance(code, str) and 1 <= len(code) <= 8 and set(code) <= CODE_CHARS):
#                 outcome = "wrong"; wrong.append(f"create returned {status} {body}")
#             elif code in oracle:
#                 outcome = "wrong"; wrong.append(f"code {code!r} was handed out twice")
#             else:
#                 oracle[code] = payload["longUrl"]
#         elif expect is None and status != 404:
#             outcome = "wrong"; wrong.append(f"unknown code {payload['shortCode']!r} returned {status}")
#         elif expect is not None and (status != 200 or body.get("longUrl") != expect):
#             outcome = "wrong"; wrong.append(f"get {payload['shortCode']!r} returned {status} {body}, expected {expect!r}")
#         records.append((rtype, start, latency, outcome))
#         return resp

#     def seed_phase():
#         procs = []
#         for i in range(question["seed_rows"]):
#             procs.append(env.process(request("createShortUrl", {"longUrl": f"https://seed.example/{i}"}, None)))
#             yield env.timeout(2000)                      # 500 creates per second
#         yield env.all_of(procs)
#         codes.extend(oracle.keys())
#         sim.rng("popularity").shuffle(codes)

#     def reads(until):
#         r, pick = sim.rng("arrivals:read"), sim.rng("keys")
#         weights, total = [], 0.0
#         for i in range(1, len(codes) + 1):
#             total += 1 / i ** spec["zipf_theta"]
#             weights.append(total)
#         while True:
#             yield env.timeout(max(1, int(r.expovariate(spec["read_rps"]) * S)))
#             if env.now >= until:
#                 return
#             if pick.random() < spec["unknown_fraction"]:
#                 code = "zz" + "".join(pick.choice("0123456789") for _ in range(6))
#                 if code in oracle:
#                     continue
#                 env.process(request("getLongUrl", {"shortCode": code}, None))
#             else:
#                 code = codes[bisect.bisect_left(weights, pick.random() * total)]
#                 env.process(request("getLongUrl", {"shortCode": code}, oracle[code]))

#     def create_then_read(i):
#         url = f"https://new.example/{i}"
#         resp = yield from request("createShortUrl", {"longUrl": url}, None)
#         code = (resp.get("body") or {}).get("shortCode")
#         if resp.get("status") == 201 and oracle.get(code) == url:
#             yield env.timeout(50_000)                    # read your own write 50 ms later
#             yield from request("getLongUrl", {"shortCode": code}, url)

#     def creates(until):
#         r, i = sim.rng("arrivals:create"), 0
#         while True:
#             yield env.timeout(max(1, int(r.expovariate(spec["create_rps"]) * S)))
#             if env.now >= until:
#                 return
#             i += 1
#             env.process(create_then_read(i))

#     def fault(at, node, action):
#         yield env.timeout(at)
#         target = sim.nodes[node]
#         target.down = action == "down"
#         if action == "up" and hasattr(target, "data"):
#             target.data.clear()                          # a cache comes back empty

#     marks = {}

#     def main():
#         yield from seed_phase()
#         if wrong or len(codes) < question["seed_rows"]:
#             return
#         t0 = env.now
#         measure_from = t0 + spec["warmup_s"] * S
#         until = measure_from + spec["duration_s"] * S
#         marks.update(measure_from=measure_from, until=until)
#         env.process(reads(until))
#         env.process(creates(until))
#         for f in spec.get("faults", []):
#             env.process(fault(measure_from + f["at_s"] * S - env.now, f["node"], f["action"]))
#         yield env.timeout(measure_from - env.now)
#         marks["busy0"] = {p.name: p.busy for p in sim.pools}
#         cache_nodes = [n for n in sim.nodes.values() if isinstance(n, Cache)]
#         marks["cache0"] = [(c.hits, c.misses) for c in cache_nodes]
#         yield env.timeout(until - env.now)
#         marks["busy1"] = {p.name: p.busy for p in sim.pools}
#         marks["cache1"] = [(c.hits, c.misses) for c in cache_nodes]

#     env.process(main())
#     wall = time.time()
#     env.run()                                           # run until nothing is left
#     wall = time.time() - wall

#     result = {"cost_per_hour": cost_per_hour(design), "wrong": wrong[:5], "wrong_count": len(wrong)}
#     if "until" not in marks:
#         result["verdict"] = "FAIL: seeding failed"
#         if verbose:
#             print(result)
#         return result
#     window = [r for r in records if marks["measure_from"] <= r[1] < marks["until"]]
#     ok = [r for r in window if r[3] == "ok"]
#     result["requests"] = len(window)
#     result["success_rate"] = len(ok) / max(1, len(window))
#     for rtype in ("getLongUrl", "createShortUrl"):
#         lat = sorted(r[2] for r in ok if r[0] == rtype)
#         result[rtype] = {k: round(percentile(lat, p) / 1000, 2) if lat else None
#                          for k, p in (("p50_ms", 0.50), ("p95_ms", 0.95), ("p99_ms", 0.99))}
#     elapsed = marks["until"] - marks["measure_from"]
#     result["utilisation"] = {p.name: round((marks["busy1"][p.name] - marks["busy0"][p.name]) / (p.capacity * elapsed), 2)
#                              for p in sim.pools}
#     if marks["cache0"]:
#         h = sum(b[0] - a[0] for a, b in zip(marks["cache0"], marks["cache1"]))
#         m = sum(b[1] - a[1] for a, b in zip(marks["cache0"], marks["cache1"]))
#         result["cache_hit_rate"] = round(h / max(1, h + m), 3)
#     slo = spec["slo"]
#     gates = {
#         "no wrong answers": len(wrong) == 0,
#         f"success rate >= {slo['success_rate']}": result["success_rate"] >= slo["success_rate"],
#         f"get p99 <= {slo['get_p99_ms']} ms": (result["getLongUrl"]["p99_ms"] or 1e9) <= slo["get_p99_ms"],
#         f"create p99 <= {slo['create_p99_ms']} ms": (result["createShortUrl"]["p99_ms"] or 1e9) <= slo["create_p99_ms"],
#     }
#     result["gates"] = gates
#     result["verdict"] = "PASS" if all(gates.values()) else "FAIL"
#     result["wall_seconds"] = round(wall, 1)
#     if verbose:
#         print(f"load test: {result['verdict']}   cost ${result['cost_per_hour']}/h   "
#               f"requests {result['requests']}   simulated in {result['wall_seconds']} s")
#         for name, passed in gates.items():
#             print(f"  {'ok  ' if passed else 'FAIL'} {name}")
#         print(f"  success rate {result['success_rate']:.4f}   cache hit rate {result.get('cache_hit_rate')}")
#         print(f"  get    {result['getLongUrl']}")
#         print(f"  create {result['createShortUrl']}")
#         hot = sorted(result["utilisation"].items(), key=lambda kv: -kv[1])[:4]
#         print("  busiest: " + ", ".join(f"{n} {u:.0%}" for n, u in hot))
#         for w in result["wrong"]:
#             print("  wrong:", w)
#     return result


# if __name__ == "__main__":
#     run_test_cases(design, question, test_cases)
#     run_load_test(design, question, load_test)



import time

start = time.perf_counter()
print(781+718)
print(time.perf_counter() - start)