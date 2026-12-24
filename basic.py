"""Simulating just a simple server with an api to add 2 numbers"""
import os
import random


#users code for the 1 server
with open("server_1.txt",'r') as f:
    unknown_code = f.read()
print(unknown_code)




#writing the users code to a python file
with open("server_1.py","w") as f:
    f.writelines(unknown_code)




#generator
def generate_workload(num_requests: int, rps: float) -> list:
  """Generates realistic Poisson arrival timestamps and random inputs for APIA."""
  current_t = 0.0
  workload = []
  for i in range(num_requests):
    # Inter-arrival time follows exponential distribution for realistic traffic bursts
    current_t += random.expovariate(rps)
    workload.append({
        "req_id": i + 1,
        "arrival_sec": current_t,
        "api": "APIA",
        "args": {"a": random.randint(1, 1000), "b": random.randint(1, 1000)},
    })
  return workload
 


