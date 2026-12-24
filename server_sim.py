


"""
Routing will be done by keeping a parent as prev component, so as to prevent backtracking for no reason. We will implement a forward only routing, and then a backtrack back to the client for the response, then the routing based components (LB, API_GATEWAY etc) will be able to choose where to route an api. The normal components will only route forward, 
in the case of a DB,Cache being connected to a Server, and a LB connected forward to a server, we will maintain a global knowledge of what all components are forwarding types, and based on that we will only forward requests from non forwarding components to forwarding components(as they require a forwarding). 
So for a lb to server, it wil forward, for a server to db,cache it wont forward as theres nothing there and for a server to lb , it will forward.
"""
"""
Servers contain 
CPU  |   Threading ,  Multiprocessing(n_cpu) ,  
RAM  |   Data in memory 
Storage [possibly none if compute cluster]  
OS   |   Scheduling 
"""

"""
- Model L1,L2 cache thrashing for N requests when there are more than C*some amount of requests where N is the number of requests and C is the number of cpu cores    |   look into cache thrashing and when it happens on some cpu core . thread
Have to just run the server ,and provide some code, and input to test the sandbox and working, to ensure that the memory, cpu, workers is all working well
"""
import copy
import importlib.util
import json
import sys
import random
import time
import tracemalloc
import simpy
from dataclasses import dataclass, field

from typing import(
    List,
    Dict,
    Any,
    Optional,
    Literal,
    ClassVar
)

# Windows' CPU clock only updates every ~15.6 ms, so use wall time there. Linux (Piston) has a precise CPU clock.
cpu_clock = time.perf_counter_ns if sys.platform == "win32" else time.process_time_ns  
"""calcs real time cpu clock"""


"""
Request Dataclass
req_id                         id
req_name                       name
req_total_size                 complete dataclass size
api_name/api_function_name     what api / function the req called, child processes possibly only spawn to call functions so they will most probably have function name       
start_time                     start clock time
end_time                       final completion clock time
path_traced                    a dict list of all the paths it took and what paths the separate child req took
data                           Just the data in the api  (this will be explained exactly what is contained in this)
"""
@dataclass
class Request:
  req_id: int
  req_name: Optional[str] = None
  req_total_size: float = 0
  api_name: Optional[str] = None
  start_time: float = 0.0   #maybe these 2 be timestamp or what idk floats fine ig
  end_time: Optional[float] = None
  path_traced : Dict[str,List] = field(default_factory=dict)
  data: Dict[str,Any] = field(default_factory=dict)
  status: Optional[int] = None
  error: Optional[str] = None
  helper_metadata: Dict[str,Any] = field(default_factory=dict)





class Server:

  def __init__(
      self,
      env: simpy.Environment,
      server_id: str,
      code_file_path: str,
      max_allowed_queue_count: int,
      cpu_cores: int,
      total_ram_bytes: float,
      storage_bytes: Optional[float] = None,
      os_type: Literal["Windows", "Linux"] = "Linux",
  ):
    self.env = env
    self.server_id = server_id
    self.max_allowed_queue_count = max_allowed_queue_count
    self.cpu = simpy.Resource(env=env, capacity=cpu_cores)
    self.ram = simpy.Container(
        env=env, init=total_ram_bytes, capacity=total_ram_bytes
    )

    self.total_ram_bytes = total_ram_bytes
    self.storage_bytes = storage_bytes
    self.os_type = os_type

    #summary stats
    self.cpu_busy_s = 0.0
    self.peak_ram_used = 0
    self.longest_queue = 0

    #loads user Solution class
    spec = importlib.util.spec_from_file_location(server_id, code_file_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    try:
      self.solution_instance = mod.Solution()
    except AttributeError as e:
      print(f"Solution Class not found: {str(e)}")
      raise



  def log(
      self, 
      req_id, 
      message
    ):
    queue_len = len(self.cpu.queue)
    print(f"[{self.env.now * 1000:10.3f} ms] {self.server_id} | req {req_id:>3} | queue {queue_len:>2} | free RAM {self.ram.level / 1024:8.1f} KB | {message}")



  def process_request(
      self, 
      request_class: Request,
  ):
    req_id = request_class.req_id
    api_name = request_class.api_name
    start_time = request_class.start_time
    end_time = request_class.end_time
    req_total_size = request_class.req_total_size
    path_traced = request_class.path_traced
    path_traced.setdefault(api_name, []).append(self.server_id)
    data = request_class.data


    arrival_t = self.env.now
    self.log(req_id, f"arrived ({api_name} {data})")
    self.longest_queue = max(self.longest_queue, len(self.cpu.queue))


    method = getattr(self.solution_instance, f"Sol_{api_name}", None)
    if not method:  
      self.log(req_id, f"FAILED 404: Sol_{api_name} does not exist")
      request_class.status = 404
      request_class.error = f"Request Incomplete method not exist error | Request fell out of server {self.server_id} , api: {api_name} did not exist"
      request_class.end_time = self.env.now
      request_class.helper_metadata = {
        "cpu_ms": 0.0,
        "ram_bytes": 0
      }
      return request_class

    #if req falls out of queue
    if len(self.cpu.queue) >= self.max_allowed_queue_count:
      self.log(req_id, "REJECTED 503: queue full")
      request_class.status = 503
      request_class.error = f"Request Incomplete Fallout<NV> error | Request fell out of server {self.server_id} queue , max allowed: {self.max_allowed_queue_count}"
      request_class.end_time = self.env.now
      request_class.helper_metadata = {
        "cpu_ms": 0.0,
        "ram_bytes": 0,
      }
      return request_class

    #waiting for an available CPU Core
    with self.cpu.request() as cpu_req:
      yield cpu_req
      queue_wait_ms = (self.env.now - arrival_t) * 1000.0
      self.log(req_id, f"got a core after waiting {queue_wait_ms:.3f} ms")

      # copy of the server's state before this request, used only to measure RAM
      ram_copy = copy.deepcopy(self.solution_instance)

      c_start = cpu_clock()

      try:
        output = method(**data) #run the users function on the code
      except Exception as e:
        self.log(req_id, f"FAILED 500: {type(e).__name__}: {e}")
        request_class.status = 500
        request_class.error = f"{str(e)}"
        request_class.end_time = self.env.now
        request_class.helper_metadata = {
          "cpu_ms": 0.0,
          "ram_bytes": 0
        }
        return request_class

      cpu_ns = cpu_clock() - c_start

      # run the same request again on the copy, with tracemalloc on, to get its peak RAM
      tracemalloc.start()
      getattr(ram_copy, f"Sol_{api_name}")(**data)
      _, peak_ram_bytes = tracemalloc.get_traced_memory()
      tracemalloc.stop()

      # Add baseline per-request socket/frame RAM overhead (e.g., 64 KB)
      req_ram_bytes = peak_ram_bytes + 65_536
      cpu_ms = max(0.01, cpu_ns / 1_000_000.0)  # Minimum 0.01ms floor
      self.log(req_id, f"measured: cpu {cpu_ms:.3f} ms, ram {req_ram_bytes / 1024:.1f} KB (code {peak_ram_bytes / 1024:.1f} KB + 64 KB base)")

      # 4. Dynamic RAM Check: Fail if available RAM < required RAM right now
      if self.ram.level < req_ram_bytes:
        self.log(req_id, f"FAILED 502: needs {req_ram_bytes / 1024:.1f} KB RAM")
        request_class.status = 502
        request_class.error = f"Out of memory error"
        request_class.end_time = self.env.now  #simtime
        request_class.helper_metadata = {
          "ram_needed": req_ram_bytes,
          "ram_available": self.ram.level,
          "latency_ms": round( (self.env.now - start_time) * 1000.0 , 4 )
        }
        return request_class
        # return {
        #     "req_id": req_id,
        #     "server": self.server_id,
        #     "status": 502,
        #     "error": "ERR_OUT_OF_MEMORY",
        #     "ram_needed": req_ram_bytes,
        #     "ram_available": self.ram.level,
        #     "latency_ms": round((self.env.now - arrival_t) * 1000.0, 4),
        # }

      # 5. Reserve RAM, Hold CPU Core for Measured Duration, Then Release RAM
      yield self.ram.get(req_ram_bytes)
      self.peak_ram_used = max(self.peak_ram_used, self.ram.capacity - self.ram.level)
      try:
        yield self.env.timeout(cpu_ms / 1000.0)
        self.cpu_busy_s += cpu_ms / 1000.0
      finally:
        yield self.ram.put(req_ram_bytes)

      total_latency_ms = (self.env.now - start_time) * 1000.0
      self.log(req_id, f"DONE 200: output {output}, latency {total_latency_ms:.3f} ms")
      request_class.status = 200
      request_class.error = None
      request_class.end_time = self.env.now  #simtime
      request_class.helper_metadata = {
        "output": output,
        "queue_wait_ms": round(queue_wait_ms,4),
        "cpu_ms": round(cpu_ms,4),
        "ram_bytes": req_ram_bytes,
        "total_latency": round(total_latency_ms,4)
      }
      return request_class
      # return {
      #     "req_id": req_id,
      #     "server": self.server_id,
      #     "status": 200,
      #     "output": output,
      #     "queue_wait_ms": round(queue_wait_ms, 4),
      #     "cpu_ms": round(cpu_ms, 4),
      #     "ram_bytes": req_ram_bytes,
      #     "latency_ms": round(total_latency_ms, 4),
      # }


#random inputs for each api
API_INPUTS = {
  "APIA": lambda: {"a": random.randint(1,1000), "b": random.randint(1,1000)},
  "APIB": lambda: {"n": random.choice([10_000, 50_000, 100_000, 200_000, 300_000])},
}

#request generator
def generate_workload(api_names: List[str], num_requests: int, rps: float) -> list:
  """Generates realistic Poisson arrival timestamps, picking a random api and random inputs per request."""
  current_t = 0.0
  workload = []
  for i in range(num_requests):
    # Inter-arrival time follows exponential distribution for realistic traffic bursts
    current_t += random.expovariate(rps)
    api_name = random.choice(api_names)
    request_obj = Request(
      req_id = i+1,
      req_name = api_name+str(i),
      req_total_size = 0,
      api_name = api_name,
      start_time = current_t,
      end_time = None,
      path_traced = { api_name: ["client"] },
      data = API_INPUTS[api_name](),
    )
    request_size = len(json.dumps(request_obj.data))
    request_obj.req_total_size = request_size
    
    workload.append(request_obj)
  return workload








def run_simulation():
  env = simpy.Environment()

  # Instantiate 2 servers pointing to their respective user code files
  servers = [
      Server(
          env,
          "server_id1",
          "server_1.py",
          max_allowed_queue_count=10,
          cpu_cores=1,
          total_ram_bytes=2 * 1024 * 1024,
      )
      # Server(
      #     env,
      #     "server_id2",
      #     "server_id2.py",
      #     max_queue_count=10,
      #     cpu_cores=1,
      #     total_ram_bytes=2 * 1024 * 1024,
      # ),
  ]

  workload = generate_workload(api_names=["APIA", "APIB"], num_requests=100, rps=200.0)
  logs = []

  def dispatch_request(req_data, target_server: Server):
    # Wait until this request's scheduled arrival time
    yield env.timeout(req_data.start_time)
    result = yield env.process(
        target_server.process_request(
          request_class = req_data
        )
    )
    logs.append(result)

  # Simple Round-Robin Load Balancer dispatch
  for idx, req in enumerate(workload):
    chosen_server = servers[idx % len(servers)]
    env.process(dispatch_request(req, chosen_server))

  env.run()

  # Print structured trace logs
  for entry in sorted(logs, key=lambda x: x.req_id):
    print(entry)

  print_summary(logs, servers, env)


def print_summary(logs, servers, env):
  print("\n===== SUMMARY =====")
  print(f"simulated time: {env.now * 1000:.3f} ms, requests: {len(logs)}")

  statuses = {}
  for entry in logs:
    statuses[entry.status] = statuses.get(entry.status, 0) + 1
  print(f"requests per status: {dict(sorted(statuses.items()))}")

  latencies = sorted((entry.end_time - entry.start_time) * 1000 for entry in logs if entry.status == 200)
  if latencies:
    p95 = latencies[min(len(latencies) - 1, int(len(latencies) * 0.95))]
    print(f"latency of 200s: avg {sum(latencies) / len(latencies):.3f} ms, p95 {p95:.3f} ms, max {latencies[-1]:.3f} ms")

  for server in servers:
    cpu_busy_pct = 100 * server.cpu_busy_s / (server.cpu.capacity * env.now)
    print(f"{server.server_id}: CPU busy {cpu_busy_pct:.1f}% | peak RAM used {server.peak_ram_used / 1024:.1f} KB of {server.total_ram_bytes / 1024:.0f} KB | longest queue {server.longest_queue} (max {server.max_allowed_queue_count})")


if __name__ == "__main__":
  run_simulation()

