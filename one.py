
import simpy
import random
from typing import (
    List,
    Any,
    Dict,
    Optional,
    Literal
)


#FIRST STEP IN USERS RUN IS CREATING THE HLD, WHICH IS THE COMPONENTS (CLIENT[ALWAYS THERE], LOAD BALANCER, APP SERVER, DB, CACHE)
#COMPONENTS:        
db_setting = {
    "vcpu":2,
    "RAM":4096, 
    "storage":20_480
}
class PostGreSQL:
    def __init__(self,env,settings:Dict[str,Any]):
        self.env = env
        self.store = {}
        self.cfg = settings
        self.replicas = settings.get("replicas",[1])


    def perform_op(self,op:Literal["read","write"],key:str, write_data: Optional[str] = None):
        if op == 'read':
            yield self.env.timeout(2)
            item = self.store.get(key)
            return item
        elif op == "write":
            yield self.env.timeout(5) #timeout 5 seconds
            self.store[key] = write_data
            return write_data

    def get_replica_list(self):
        return self.replicas


# def resolve_settings(entry, user_settings):
#     cfg = {
#         "concurrency": entry.concurrency,
#         "queue_limit": entry.queue_limit,
#         "replicas": 1,
#     }
#     cfg.update(entry.defaults)

#     tier = user_settings.get("tier", entry.defaults.get("tier"))
#     if entry.tiers and tier in entry.tiers:
#         over = entry.tiers[tier].model_dump(exclude_unset=True)
#         over.pop("cost", None)          #cost isnt physics, handled separately
#         cfg.update(over)

#     cfg.update(user_settings)
#     return cfg


server_settings = {
    "vcpu":2,
    "RAM":4096,
    "replicas":1
}

class AppServer:
    def __init__(self,env,settings:Dict[str,Any]):
        self.env = env        
        self.cfg = settings
        self.replicas = settings.get("replicas",[1])

    def perform_code(self):
        yield self.env.timeout(1) #code takes 1 seconds to compute
        return

    def get_replica_list(self):
        return self.replicas

class Client:
    def __init__(self,env, user_design:Dict[str,Any]):
        self.env = env
        self.user_design = user_design

    # def send_req(self,req_no:int = 100, mod:int = 50):
    #     for i in range(req_no):






        



user_canvas = {
    "nodes":{
        "client":{"type":"Client"},
        "server":{"type":"AppServer","settings":{"vcpu":2,"RAM":4096,"replicas":1}},
        "db1":{"type":"PostGreSQL","settings":{"vcpu":2,"RAM":4096,"storage":20_480}}
    },
    "edges":{
        "e1":{"from":"client","to":"server1"},
        "e2":{"from":"server1","to":"db1"}
    }
}

#now getting the user canvas,i just have to make a graph
components_list = {node_id: node_res["type"] for node_id,node_res in user_canvas["nodes"].items()}

outgoing_graph = {}

for e_id, e_resource in user_canvas["edges"].items():
    c_from = e_resource.get("from")
    c_to = e_resource.get("to")
    outgoing_graph[c_from] = outgoing_graph.get(c_from,[])
    outgoing_graph[c_from].append(c_to)

print(outgoing_graph)

componentRegistry = {
    "Client":Client,
    "Postgres:":PostGreSQL,
    "Server":AppServer
}

current_components = {}
env = simpy.Environment()

#init all the components in nodes
for node_id, node_res in user_canvas["nodes"].items():
    node_name = node_res.get("type",None)
    node_settings = node_res.get("settings")
    if not node_name:
        print("Error no  type defined ", node_id)

    current_components[node_id] = componentRegistry[node_name](env=env,settings=node_settings)
