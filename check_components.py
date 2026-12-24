"""Checks components.json and prints what its numbers imply for each tier."""
import json, sys
d = json.load(open(sys.argv[1] if len(sys.argv) > 1 else "components.json"))
tiers, comps = d["hardware_tiers"], d["components"]
problems = []
for name, c in comps.items():
    for t in c.get("tiers", []):
        if t not in tiers:
            problems.append(f"{name}: unknown tier {t}")
    for op, spec in c.get("operations", {}).items():
        if "source" not in spec:
            problems.append(f"{name}.{op}: no source")
        if spec.get("source") not in (None, "measured", "published", "estimate"):
            problems.append(f"{name}.{op}: bad source {spec.get('source')}")
print("problems:", problems or "none")

price = d["pricing"]["per_vcpu_hour"]["value"]
rows_per_gb = d["memory_model"]["rows_per_gb"]["value"]
print(f"\n{'component':12} {'tier':7} {'$/hour':>7}  {'max ops/s (CPU only)':>22}  {'disk reads/s':>12}  {'rows in RAM':>12}")
for name, c in comps.items():
    if c.get("status") == "planned" or "tiers" not in c:
        continue
    for t in c["tiers"]:
        hw = tiers[t]
        cost = hw.get("price_per_hour") or round(hw["vcpu"] * price * c.get("price_multiplier", 1.0), 3)
        ops = c.get("operations", {})
        if c["kind"] == "cache":
            lim = c["limits"]
            threads = (lim.get("command_threads") or lim.get("worker_threads"))["value"]
            cap = f"{threads / ops['get']['cpu_us'] * 1e6:,.0f} gets"
        elif c["kind"] == "database":
            cap = f"{hw['vcpu'] / ops['get']['cpu_us'] * 1e6:,.0f} gets"
        else:
            cpu = d["code"]["fixed_cpu_per_request_us"]["value"]
            cap = f"{hw['vcpu'] / cpu * 1e6:,.0f} requests"
        share = c.get("memory", {}).get("share_of_ram_for_data", 1.0)
        rows = f"{hw['memory_gb'] * share * rows_per_gb:,.0f}" if c["kind"] in ("database", "cache") else "-"
        disk = f"{hw['disk_iops']:,}" if c["kind"] == "database" else "-"
        print(f"{name:12} {t:7} {cost:7.3f}  {cap:>22}  {disk:>12}  {rows:>12}")