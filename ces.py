"""Dynamic Class Allocator"""
from typing import (
    List,
    Dict,
    Any,
    Optional,
    Literal
)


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




class AppServer:
    def __init__(self,env,settings:Dict[str,Any]):
        self.env = env
        self.cfg = settings  #cfg defines how many cpu, RAM, storage etc it can use
        self.replicas = self.cfg.get("replicas",[1])

    # def solution():









connected_components = {
    "server1":"db1",
    "server1":"cache1",
    "server2":"db1",
    "db1":"server1",
    "db1":"server2",
    "cache1":"server1"
}

class_supply = {
    "server1": ["db1","cache1"],
    "server2":["db1"]
}





"""
Dynamically allot a user the different classes they can use, just that they cannot change the init and stuff or change the functions (so a private class ??)
"""


