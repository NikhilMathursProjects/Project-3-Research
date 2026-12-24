"""Builds components.json. Written as Python so the JSON is always valid; edit here, then run."""
import json

M, P, E = "measured", "published", "estimate"   # where each value comes from

data = {
  "_meta": {
    "version": 2,
    "units": {"time": "microseconds (us)", "money": "USD per hour unless the key says otherwise",
              "memory": "GB", "disk": "operations per second (iops) and MB/s"},
    "sources": {
      "measured": "measured on a 2-vCPU cloud VM during this project (pgbench, redis-benchmark, timeit)",
      "published": "taken from vendor documentation or price pages, listed in _references",
      "estimate": "chosen to be plausible; replace with your own measurement when you can"},
    "engine_note": "Fields marked planned are not read by engine v5 yet. Everything else maps to a v5 constant."
  },

  "_references": {
    "network_round_trip": "Latency Numbers Every Programmer Should Know (gist.github.com/jboner/2841832): 0.5 ms round trip in one data centre, 10 us to send 1 KB over 1 Gbps",
    "gp3": "AWS EBS gp3: 3,000 IOPS and 125 MiB/s baseline, single-digit ms latency (docs.aws.amazon.com/ebs/latest/userguide/general-purpose.html)",
    "aws_prices": "m5.large $0.096/h (2 vCPU, 8 GiB); cache.m5.large $0.156/h (2 vCPU, 6.38 GiB), us-east-1 on-demand (calculator.holori.com)",
    "postgres": "shared_buffers 25% of RAM recommended, relies on OS cache too (postgresql.org/docs/current/runtime-config-resource.html)",
    "mongodb": "WiredTiger cache = larger of 50% of (RAM - 1 GB) or 0.256 GB; journal synced every 100 ms or on j:true; checkpoint every 60 s (mongodb.com/docs/manual/faq/storage)",
    "cassandra": "periodic commit log mode acknowledges before fsync, default period 10,000 ms (cassandra.apache.org/doc/4.0/architecture/storage_engine.html)",
    "memcached": "-t threads, default 4 (memcached man page)",
    "kafka": "since Kafka 3.0 the producer defaults to acks=all and enable.idempotence=true (Apache Kafka 3.0 release blog)",
    "s3": "at least 3,500 PUT/COPY/POST/DELETE and 5,500 GET/HEAD per second per prefix; small-object latency roughly 100-200 ms (S3 performance guidelines)"
  },

  "network": {
    "hop_us": {"value": 250, "source": P, "note": "one way, same zone; half of the 0.5 ms round trip"},
    "per_kb_us": {"value": 10, "source": P, "note": "1 Gbps link; planned: charge per KB of request and response"},
    "client_timeout_us": {"value": 1_000_000, "source": E},
    "cross_region_round_trip_us": {"value": 150_000, "source": P, "note": "planned, for multi-region and CDN levels; CA-Netherlands-CA packet"}
  },

  "disk": {
    "page_kb": {"value": 8, "source": P, "note": "PostgreSQL page size; a row read from disk costs one page"},
    "page_read_us": {"value": 1000, "source": E, "note": "network SSD; gp3 is 'single-digit ms'. 3,000 iops = 3 slots of 1 ms"},
    "log_flush_us": {"value": 300, "source": M, "note": "pg_test_fsync measured 288 us per flush; shared by all commits waiting (group commit)"}
  },

  "code": {
    "fixed_cpu_per_request_us": {"value": 200, "source": E, "note": "framework work: parse request, build response"},
    "timing_mode": {"value": "measure", "options": ["measure", "count", "fixed"],
                    "note": "measure = CPU clock like LeetCode; correctness tests always use fixed"},
    "time_limit_us": {"value": 50_000, "source": E, "note": "CPU between two helper calls before 'time limit exceeded'"},
    "threads_per_vcpu": {"value": 25, "source": E},
    "allowed_imports": ["math", "collections", "heapq", "bisect", "itertools", "functools", "string",
                        "json", "re", "typing", "dataclasses"],
    "simulated_imports": ["random", "time", "uuid", "hashlib"]
  },

  "hardware_tiers": {
    "_note": "One shared hardware table. A component picks a tier; its price is tier vCPU x base price x the component's price_multiplier.",
    "small":  {"vcpu": 2,  "memory_gb": 4,  "gpus": 0, "gpu_memory_gb": 0, "disk_iops": 3000,  "disk_mbps": 125,  "storage_gb": 100,  "network_gbps": 1},
    "medium": {"vcpu": 4,  "memory_gb": 8,  "gpus": 0, "gpu_memory_gb": 0, "disk_iops": 15000, "disk_mbps": 500,  "storage_gb": 500,  "network_gbps": 2.5},
    "large":  {"vcpu": 16, "memory_gb": 32, "gpus": 0, "gpu_memory_gb": 0, "disk_iops": 60000, "disk_mbps": 1000, "storage_gb": 2000, "network_gbps": 10},
    "gpu_small": {"vcpu": 4, "memory_gb": 16, "gpus": 1, "gpu_memory_gb": 16, "disk_iops": 3000, "disk_mbps": 125, "storage_gb": 125, "network_gbps": 5,
                  "price_per_hour": 0.53, "source": E, "note": "shaped like a single-T4 cloud GPU machine; price is an estimate"},
    "_sources": {"vcpu_memory_iops_ratios": "from the original project document", "small_disk": "AWS gp3 baseline (published)", "rest": E}
  },

  "pricing": {
    "per_vcpu_hour": {"value": 0.048, "source": P, "note": "m5.large $0.096 / 2 vCPU; AWS prices scale linearly with size inside a family"},
    "storage_gb_month": {"value": 0.08, "source": E, "note": "block storage; planned"}
  },

  "memory_model": {
    "rows_per_gb": {"value": 1_000_000, "source": E, "note": "about 1 KB per row or cache entry including overhead"},
    "scaling": "memory slots = memory_gb x rows_per_gb / (modelled_rows / real_rows); same rule for database RAM and caches",
    "eviction": "least recently used"
  },

  "components": {
    "client": {
      "kind": "client", "category": "source", "has_code": False,
      "settings": {}, "note": "Owned by the question. Sends the traffic and waits up to network.client_timeout_us."
    },

    "load_balancer": {
      "kind": "load_balancer", "category": "router", "has_code": False,
      "operations": {"forward": {"cpu_us": 20, "source": E}},
      "limits": {"note": "no limit in v5; real managed load balancers scale automatically"},
      "pricing": {"per_hour": 0.0225, "source": E, "note": "close to a managed L7 load balancer's hourly fee, not re-checked"},
      "settings": {"algorithm": {"default": "round_robin", "options": ["round_robin", "least_connections", "consistent_hash"],
                                 "note": "only round_robin is in v5"},
                   "health_checks": {"default": False, "note": "planned: stop sending to dead servers"}}
    },

    "app_server": {
      "kind": "app_server", "category": "compute", "has_code": True,
      "tiers": ["small", "medium", "large"], "price_multiplier": 1.0,
      "operations": {"request": {"cpu_us": "code.fixed_cpu_per_request_us + measured user code", "source": M}},
      "limits": {"cores": "vcpu", "threads": "vcpu x code.threads_per_vcpu (held for the whole request)"},
      "settings": {"tier": {"default": "small"}, "instances": {"default": 1, "min": 1, "max": 20},
                   "autoscale_above_cpu": {"default": None, "note": "planned"}}
    },

    "worker": {
      "kind": "worker", "category": "compute", "has_code": True, "status": "planned",
      "tiers": ["small", "medium", "large"], "price_multiplier": 1.0,
      "operations": {"message": {"cpu_us": "code.fixed_cpu_per_request_us + measured user code", "source": M}},
      "limits": {"cores": "vcpu", "concurrent_messages": "vcpu x code.threads_per_vcpu"},
      "settings": {"tier": {"default": "small"}, "instances": {"default": 1}, "max_retries": {"default": 3}}
    },

    "postgres": {
      "kind": "database", "engine": "postgres", "category": "store", "has_code": False, "durable": True,
      "tiers": ["small", "medium", "large"], "price_multiplier": 1.8, "price_multiplier_source": E,
      "storage_structure": "b-tree: index kept in RAM, row page may be on disk",
      "memory": {"share_of_ram_for_data": 1.0, "source": E,
                 "note": "shared_buffers is 25% of RAM but Postgres also uses the OS cache, so the model counts all RAM"},
      "operations": {
        "get":    {"cpu_us": 70, "disk_reads_if_not_in_ram": 1, "log_flush": False, "source": M, "note": "pgbench key lookup, 66-93 us round trip"},
        "insert": {"cpu_us": 80, "disk_reads_if_not_in_ram": 1, "log_flush": True, "if_absent": "native unique index", "source": M},
        "put":    {"cpu_us": 80, "disk_reads_if_not_in_ram": 1, "log_flush": True, "source": M},
        "delete": {"cpu_us": 80, "disk_reads_if_not_in_ram": 1, "log_flush": True, "source": M},
        "incr":   {"cpu_us": 80, "disk_reads_if_not_in_ram": 1, "log_flush": True, "source": M, "note": "UPDATE ... SET n = n + 1"}
      },
      "limits": {"cores": "vcpu", "disk_slots": "disk_iops / 1000",
                 "max_connections": {"value": 100, "source": P, "note": "Postgres default; planned in the engine"}},
      "settings": {"tier": {"default": "small"},
                   "commit": {"default": "flush", "options": ["flush", "async"], "note": "async = synchronous_commit off"},
                   "read_replicas": {"default": 0, "note": "planned"}}
    },

    "mongodb": {
      "kind": "database", "engine": "mongodb", "category": "store", "has_code": False, "durable": True,
      "tiers": ["small", "medium", "large"], "price_multiplier": 1.8, "price_multiplier_source": E,
      "storage_structure": "b-tree (WiredTiger): _id index in RAM, document page may be on disk",
      "memory": {"cache_rule": "max(0.5 x (memory_gb - 1), 0.256) GB, plus OS cache", "source": P,
                 "share_of_ram_for_data": 1.0, "note": "model counts all RAM, like postgres"},
      "operations": {
        "get":    {"cpu_us": 70, "disk_reads_if_not_in_ram": 1, "log_flush": False, "source": E, "note": "assumed equal to postgres; not measured"},
        "insert": {"cpu_us": 80, "disk_reads_if_not_in_ram": 1, "log_flush": True, "if_absent": "native unique _id", "source": E},
        "put":    {"cpu_us": 80, "disk_reads_if_not_in_ram": 1, "log_flush": True, "source": E},
        "delete": {"cpu_us": 80, "disk_reads_if_not_in_ram": 1, "log_flush": True, "source": E},
        "incr":   {"cpu_us": 80, "disk_reads_if_not_in_ram": 1, "log_flush": True, "source": E, "note": "$inc"}
      },
      "limits": {"cores": "vcpu", "disk_slots": "disk_iops / 1000"},
      "settings": {"tier": {"default": "small"},
                   "commit": {"default": "flush", "options": ["flush", "async"],
                              "note": "flush = journaled write (j:true, implied by w:majority); async = synced every 100 ms"},
                   "shards": {"default": 1, "note": "planned"}}
    },

    "cassandra": {
      "kind": "database", "engine": "cassandra", "category": "store", "has_code": False, "durable": True,
      "tiers": ["small", "medium", "large"], "price_multiplier": 1.8, "price_multiplier_source": E,
      "storage_structure": "log-structured: writes append to memory and a commit log; reads may check several files",
      "operations": {
        "get":    {"cpu_us": 150, "disk_reads_if_not_in_ram": 2, "log_flush": False, "source": E},
        "insert": {"cpu_us": 60, "disk_reads_if_not_in_ram": 0, "log_flush": False,
                   "if_absent": "lightweight transaction", "if_absent_extra_round_trips": 3, "source": E},
        "put":    {"cpu_us": 60, "disk_reads_if_not_in_ram": 0, "log_flush": False, "source": E},
        "delete": {"cpu_us": 60, "disk_reads_if_not_in_ram": 0, "log_flush": False, "source": E, "note": "writes a tombstone"},
        "incr":   {"cpu_us": 60, "disk_reads_if_not_in_ram": 0, "log_flush": False, "source": E, "note": "counter column"}
      },
      "limits": {"cores": "vcpu", "disk_slots": "disk_iops / 1000"},
      "settings": {"tier": {"default": "small"},
                   "commit": {"default": "async", "options": ["async", "flush"],
                              "note": "async = periodic mode (acknowledged before fsync, synced every 10 s); flush = batch mode"},
                   "replication_factor": {"default": 1, "note": "planned"}}
    },

    "redis": {
      "kind": "cache", "engine": "redis", "category": "store", "has_code": False, "durable": False,
      "tiers": ["small", "medium", "large"], "price_multiplier": 1.625, "price_multiplier_source": P,
      "operations": {
        "get":    {"cpu_us": 10, "source": M, "note": "redis-benchmark, 50 connections: 101-110k ops/s on one thread"},
        "set":    {"cpu_us": 10, "source": M},
        "delete": {"cpu_us": 10, "source": M},
        "incr":   {"cpu_us": 10, "source": E, "note": "planned helper"},
        "pipelined_command": {"cpu_us": 2, "source": M, "note": "550-590k ops/s with 50 commands per round trip; planned"}
      },
      "limits": {"command_threads": {"value": 1, "source": P, "note": "commands run one at a time"}},
      "memory": {"share_of_ram_for_data": 0.75, "source": E, "note": "leave room for the process and fragmentation"},
      "settings": {"tier": {"default": "small"},
                   "eviction": {"default": "allkeys-lru", "options": ["allkeys-lru", "noeviction"],
                                "note": "real Redis defaults to noeviction (writes fail when full); the game defaults to LRU"},
                   "ttl_seconds": {"default": None, "note": "planned"},
                   "persistence": {"default": "none", "options": ["none"], "note": "data is lost on restart"}}
    },

    "memcached": {
      "kind": "cache", "engine": "memcached", "category": "store", "has_code": False, "durable": False,
      "tiers": ["small", "medium", "large"], "price_multiplier": 1.625, "price_multiplier_source": P,
      "operations": {
        "get":    {"cpu_us": 10, "source": E},
        "set":    {"cpu_us": 10, "source": E},
        "delete": {"cpu_us": 10, "source": E}
      },
      "limits": {"worker_threads": {"value": 4, "source": P, "note": "default -t 4"}},
      "memory": {"share_of_ram_for_data": 0.75, "source": E},
      "settings": {"tier": {"default": "small"}, "ttl_seconds": {"default": None, "note": "planned"}},
      "note": "no data types beyond strings; status planned"
    },

    "kafka": {
      "kind": "queue", "engine": "kafka", "category": "stream", "has_code": False, "durable": True, "status": "planned",
      "tiers": ["small", "medium", "large"], "price_multiplier": 1.5, "price_multiplier_source": E,
      "operations": {
        "push": {"cpu_us": 20, "source": E,
                 "waits_for": "replicas when acks=all (default since Kafka 3.0): one extra round trip"},
        "poll": {"cpu_us": 20, "source": E}
      },
      "limits": {"cores": "vcpu", "partitions": "setting; one consumer per partition"},
      "settings": {"partitions": {"default": 3}, "replicas": {"default": 3},
                   "acks": {"default": "all", "options": ["all", "1"], "source": P},
                   "batch_window_us": {"default": 0, "options": [0, 5000, 50000], "source": E}}
    },

    "s3": {
      "kind": "object_store", "engine": "s3", "category": "store", "has_code": False, "durable": True, "status": "planned",
      "operations": {
        "get": {"first_byte_us": 100_000, "first_byte_us_high": 200_000, "per_kb_us": 10, "source": P,
                "note": "small objects roughly 100-200 ms"},
        "put": {"first_byte_us": 100_000, "first_byte_us_high": 200_000, "per_kb_us": 10, "source": P}
      },
      "limits": {"get_per_second_per_prefix": {"value": 5500, "source": P},
                 "put_per_second_per_prefix": {"value": 3500, "source": P},
                 "over_limit": "503 Slow Down"},
      "pricing": {"per_hour": 0.0, "per_1000_get": 0.0004, "per_1000_put": 0.005, "per_gb_month": 0.023,
                  "source": E, "note": "AWS S3 Standard list prices as I know them; check the pricing page before relying on them"},
      "settings": {}
    },

    "cdn": {
      "kind": "cdn", "category": "router", "has_code": False, "durable": False, "status": "planned",
      "operations": {"hit": {"latency_us": 10_000, "source": E, "note": "edge near the user"},
                     "miss": {"latency_us": "network.cross_region_round_trip_us + origin time", "source": E}},
      "settings": {"ttl_seconds": {"default": 60}, "cache_paths": {"default": []}},
      "note": "only matters once the client is placed far from the servers"
    },

    "push_gateway": {
      "kind": "push_gateway", "category": "sink", "has_code": False, "status": "planned",
      "operations": {"push_to_client": {"cpu_us": 20, "delivery_us": 50_000, "source": E}},
      "limits": {"open_connections_per_vcpu": {"value": 10_000, "source": E}},
      "tiers": ["small", "medium", "large"], "price_multiplier": 1.0
    },

    "ml_inference": {
      "kind": "ml_inference", "category": "compute", "has_code": False, "status": "planned",
      "tiers": ["gpu_small"],
      "operations": {"predict": {"gpu_us": 20_000, "batch_max": 32, "source": E,
                                 "note": "depends entirely on the model; a batch of up to batch_max costs about one call"}},
      "limits": {"gpus": "gpus", "gpu_memory_gb": "gpu_memory_gb"},
      "settings": {"batch_max": {"default": 32}, "batch_wait_us": {"default": 2000}}
    }
  },

  "benchmark_checks": {
    "_note": "Throughput figures from the screenshot are whole-node or whole-cluster results under different workloads and hardware. Use them as rough checks, not inputs.",
    "redis_single_node": {"benchmark_ops_per_second": "100,000+", "model_max": "1 thread / 10 us = 100,000", "measured_here": "101,574-109,830 (50 connections)", "verdict": "agrees"},
    "postgres_8_vcpu": {"benchmark": "SysBench OLTP: 32,000 read / 16,000 write ops/s",
                        "model_max": "8 vCPU / 70 us = 114,000 key lookups/s",
                        "verdict": "not comparable: SysBench reads include range queries and sums, not just key lookups"},
    "cassandra_mongodb_couchbase": {"verdict": "not comparable: 4-node clusters with replication on different hardware; identical read and write columns suggest one 50/50 mixed figure copied into both"}
  }
}

with open("components.json", "w") as f:
    json.dump(data, f, indent=2)
print("written components.json")