"""Interpret raw Podman CPU-time deltas; never treat startup-average CPU as peaks."""

import json
import re


def seconds(text):
    return sum(
        float(v) * {"ns": 1e-9, "µs": 1e-6, "us": 1e-6, "ms": 0.001, "s": 1, "m": 60, "h": 3600}[u]
        for v, u in re.findall(r"([0-9.]+)(ns|µs|us|ms|s|m|h)", text)
    )


def megabytes(text):
    value, unit = re.match(r"([0-9.]+)([A-Za-z]+)", text).groups()
    return (
        float(value)
        * {
            "B": 1e-6,
            "kB": 0.001,
            "MB": 1,
            "GB": 1000,
            "KiB": 0.001024,
            "MiB": 1.048576,
            "GiB": 1073.741824,
        }[unit]
    )


def peaks(samples):
    previous = {}
    cpu = {}
    memory = {}
    for sample in samples:
        try:
            containers = json.loads(sample["raw"])
        except (ValueError, TypeError):
            continue
        t = sample["ns"] / 1e9 if "ns" in sample else sample["t"]
        for container in containers:
            name = container["name"]
            used = seconds(container["cpu_time"])
            memory[name] = max(
                memory.get(name, 0), megabytes(container["mem_usage"].split(" / ")[0])
            )
            if name in previous:
                old_t, old_used = previous[name]
                if t > old_t:
                    cpu[name] = max(cpu.get(name, 0), (used - old_used) / (t - old_t) * 100)
            previous[name] = (t, used)
    return {"interval_cpu_percent": cpu, "cgroup_memory_MB": memory}
