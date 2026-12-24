from typing import List, Dict, Optional, Any
from dataclasses import dataclass
import simpy
import random

random.seed(42)

READ_TIME = 5   
WRITE_TIME = 10 
COMPUTE_TIME = 3 

class PostGreSQL:
    def __init__(self, env):
        self.env = env

    def write(self):
        yield self.env.timeout(WRITE_TIME)
        # print(f"written at {self.env.now}") # Optional: Print to see it work

    def read(self):
        yield self.env.timeout(READ_TIME)

class Server:
    def __init__(self, env):
        self.env = env

    def compute(self):
        yield self.env.timeout(COMPUTE_TIME)

@dataclass
class Request:
    req_id: int
    worklist: List[str]
    start_time: float
    end_time: float = 0.0

def randomize_worklist(request_types: List[str]) -> List[str]:
    worklist_size = random.randint(1, 5)
    worklist = []
    for _ in range(worklist_size):
        worklist.append(random.choice(request_types))
    return worklist


def process_request(req_id, postgres, server):
    start_time = env.now
    worklist = randomize_worklist(["read", "write", "compute"])
    
    for work in worklist:
        if work == "read":
            yield from postgres.read()     
        elif work == "write":
            yield from postgres.write()    
        elif work == "compute":
            yield from server.compute()   
            
    end_time = env.now
    print(f"Req {req_id:04d} | Start: {start_time:2.0f}ms | End: {end_time:2.0f}ms | Work: {worklist}")

# THE FIX: run is now a generator
def run(env, postgres, server):
    for i in range(100): # Reduced to 20 so the terminal doesn't explode
        # Spawn a separate process for the request so it runs concurrently
        env.process(process_request(i, postgres, server))
        
        # Wait a random amount of time before the next request arrives
        yield env.timeout(random.expovariate(0.1)) # ~10ms between arrivals

env = simpy.Environment()
postgres = PostGreSQL(env)
server = Server(env)

env.process(run(env, postgres, server))
env.run()