"""Derive tables directly from the archived matrix, including regressions/rejections."""

import json
import re
import statistics
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
base = ROOT / "evidence/phase2/matrix"
rows = []
for p in sorted(base.glob("r*/*/*/summary.json")):
    d = json.loads(p.read_text())
    final = d["final"]
    n = final["requests"]
    statuses = d["outcomes"]["status_counts"]
    c = d["worker_counter_delta"]
    assert d["passed"] and n == sum(statuses.values())
    assert not (set(statuses) - {"200", "201", "409", "429"})
    assert len(d["worker_pids"]) == 2
    hits = c["cache_hit"]
    fills = c["cache_db_load"]
    loads = c["event_db_load"] + fills
    entry = {
        "round": d["round"],
        "variant": d["variant"],
        "scenario": d["scenario"],
        "requests": n,
        "rps": final["requests_per_second"],
        "p50": final["p50_ms"],
        "p95": final["p95_ms"],
        "p99": final["p99_ms"],
        "201": statuses.get("201", 0),
        "409": statuses.get("409", 0),
        "429": statuses.get("429", 0),
        "successful_reservations_rps": statuses.get("201", 0) * final["requests_per_second"] / n,
        "cache_hit_rate": hits / (hits + fills) if hits + fills else None,
        "event_database_loads": loads,
        "sql_count": c["sql_count"],
        "pg_database_delta": d["database_delta"],
        "inventory_correct": d["passed"],
    }
    samples = json.loads((p.parent / "resources.json").read_text())
    prev = {}
    cpu = {}
    mem = {}
    connections = []

    def seconds(text):
        return sum(
            float(value)
            * {"ns": 1e-9, "µs": 1e-6, "us": 1e-6, "ms": 0.001, "s": 1, "m": 60, "h": 3600}[unit]
            for value, unit in re.findall(r"([0-9.]+)(ns|µs|us|ms|s|m|h)", text)
        )

    def memory(text):
        value, unit = re.match(r"([0-9.]+)([A-Za-z]+)", text).groups()
        return (
            float(value)
            * {
                "B": 1,
                "kB": 1e3,
                "MB": 1e6,
                "GB": 1e9,
                "KiB": 1024,
                "MiB": 1048576,
                "GiB": 1073741824,
            }[unit]
        )

    for sample in samples:
        connections.append(sum(w[3] for w in sample["waits"]))
        for container in sample["containers"]:
            name = container["name"]
            t = sample["at"]
            used = seconds(container["cpu_time"])
            mem[name] = max(mem.get(name, 0), memory(container["mem_usage"].split(" / ")[0]))
            if name in prev:
                old_t, old_used = prev[name]
                cpu[name] = max(cpu.get(name, 0), (used - old_used) / (t - old_t) * 100)
            prev[name] = (t, used)
    entry["resource_sample_peaks"] = {
        "interval_cpu_percent": cpu,
        "cgroup_memory_bytes": mem,
        "api_database_connections": max(connections),
    }
    groups = json.loads((p.parent / "latency-by-status.json").read_text())
    entry["latency_by_status"] = {
        k: {a: b for a, b in v.items() if a != "raw_ms"} for k, v in groups.items()
    }
    rows.append(entry)
assert len(rows) == 24, f"Expected 24 complete runs, got {len(rows)}"
summary = []
for scenario in ["ReadHeavy", "Hotspot", "Mixed"]:
    for variant in ["baseline", "cache", "cache_limit", "targeted"]:
        pair = [r for r in rows if r["scenario"] == scenario and r["variant"] == variant]
        summary.append(
            {
                "scenario": scenario,
                "variant": variant,
                "rps_mean": statistics.mean(r["rps"] for r in pair),
                "p95_range": [min(r["p95"] for r in pair), max(r["p95"] for r in pair)],
                "runs": pair,
            }
        )
(base / "derived.json").write_text(json.dumps({"runs": rows, "summary": summary}, indent=2))
text = """# D：固定资源性能对照

所有数字由 scripts/summarize_matrix.py 从原始结果推导，没有用第一阶段不受限资源的733RPS充当本轮基线。

## 固定条件

同一宿主机rootless Podman；API 1CPU/512MiB、2 worker，PG 1CPU/512MiB、Redis0.5CPU/192MiB。pool每worker20+overflow10，超时保持不变；Locust发生器固定到一个允许逻辑核。宿主机是共享环境，没有独占物理核，不能保证其他用户负载不变；本轮也有监控/测试命令，短测波动不作为统计显著性的证明。

独立容器库在每场景停止API后TRUNCATE并恢复完全相同SQL快照：1000用户、1活动、10时段各100名额，无预约/幂等记录；只触及campusrush-p2容器。快照及SHA256在fixture.sql/fixture-manifest.json。每次清理本轮Redis namespace，执行20对元信息/时段只读预热，确认两个worker可用再测。每场50虚拟用户、50/s爬升、20秒含爬升、20–50ms等待。读写任务权重19:1或7:3；成功写任务还会取消，因此HTTP比例与任务权重不同。任务为随机模型，实际201/409/429和读请求量全部给出。

四种配置：baseline=缓存关/限流关/原middleware；cache=只缓存；cache_limit=缓存+签名后PG前Lua准入；targeted=在前者上改为纯ASGI middleware。两轮，第二轮反转配置顺序。源码事务/幂等算法始终相同。限流参数用户20/10秒、IP200/10秒；热点循环1000账户且只抢第一个100名额时段，售罄后主要为拒绝路径。

RPS包含读、写与预期拒绝；201只代表成功预约。429 RATE_LIMITED与409 SLOT_FULL/DUPLICATE单独统计；其余5xx/连接/超时仍算系统失败。下表为全体请求分位数，不能替代成功预约分位数；成功/业务拒绝/限流分位数在 derived.json 与各场景 latency-by-status.json。Locust整体分位数来自量化直方图，按状态分位数由原始request事件耗时计算。

## 两轮结果（全部24组系统失败为0，库存守恒、重复有效预约为0）

|负载|配置|两轮平均RPS|两轮P95范围ms|预约成功/限流次数（r1,r2）|
|---|---|---:|---:|---|
"""
for d in summary:
    pair = sorted(d["runs"], key=lambda r: r["round"])
    text += (
        f"|{d['scenario']}|{d['variant']}|{d['rps_mean']:.2f}|{d['p95_range'][0]}–{d['p95_range'][1]}|"
        + ", ".join(f"{r['201']}/{r['429']}" for r in pair)
        + "|\n"
    )
text += """
## 每次原始汇总

|轮|负载|配置|请求数|RPS|P50|P95|P99|201|409|429|缓存命中率|元信息回源|SQL计数|
|---:|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
"""
for r in sorted(rows, key=lambda r: (r["round"], r["variant"], r["scenario"])):
    hit = "—" if r["cache_hit_rate"] is None else f"{r['cache_hit_rate']:.1%}"
    text += f"|{r['round']}|{r['scenario']}|{r['variant']}|{r['requests']}|{r['rps']:.2f}|{r['p50']}|{r['p95']}|{r['p99']}|{r['201']}|{r['409']}|{r['429']}|{hit}|{r['event_database_loads']}|{r['sql_count']}|\n"
text += """
缓存命中率只统计元信息路径，预热后测试窗口通常100%，不表示所有接口都命中缓存。slots和权威库存仍查PG。SQL计数由两个worker分别采集差值，包含少量ops/health查询，不是严格只计业务SQL。PG xact_commit/tup_read等差值在summary/derived.json，监控查询也会贡献统计。

## 资源采样峰值

podman stats单次CPU百分比可能是自容器启动的平均值；这里使用相邻cpu_time差/真实采样间隔计算CPU百分比。RAM为容器cgroup使用量（含页缓存），与第一阶段RSS求和不同，不能直接比较。原始资源CSV/JSON和等待事件完整保留；轮询会漏掉更短峰值。

|轮|负载|配置|API CPU峰值%|API内存MB|PG CPU峰值%|PG内存MB|API连接峰值|
|---:|---|---|---:|---:|---:|---:|---:|
"""
for r in sorted(rows, key=lambda r: (r["round"], r["variant"], r["scenario"])):
    peaks = r["resource_sample_peaks"]
    cpu = peaks["interval_cpu_percent"]
    mem = peaks["cgroup_memory_bytes"]
    text += f"|{r['round']}|{r['scenario']}|{r['variant']}|{cpu.get('campusrush-p2_api_1', 0):.1f}|{mem.get('campusrush-p2_api_1', 0) / 1e6:.1f}|{cpu.get('campusrush-p2_db_1', 0):.1f}|{mem.get('campusrush-p2_db_1', 0) / 1e6:.1f}|{peaks['api_database_connections']}|\n"
text += """
## 解读与局限

缓存主要减少元信息查询，热点预约没有走这条缓存路径，不能用其波动宣称缓存解决了热行。限流后的高RPS主要包括快速429；例如每场热点仍只成功100次，其它是409或429。混合负载的201可能因限流减少，必须同时看成功数和拒绝数。纯ASGI对不同场景有不同结果，首轮ReadHeavy P95从cache_limit的200ms退化为targeted的270ms，没有删除这条退化记录。默认开关仍关闭，不把短测中的最快配置自动承诺为生产SLA。

这是20秒、50闭环虚拟用户、两轮描述性对比，不是长期稳态或极限容量测试。原始1000用户突发与本对照负载模型不同；其9秒尾延迟不能用本表更低的分位数替换。初轮因第二worker未就绪而中断的尝试在matrix-initial/和matrix-initial.log，未混入正式24组；脚本增加等待两worker后才开始统计。

复现：先完成容器启动，在工程目录执行 `MATRIX_OUTPUT=evidence/phase2/matrix-new .venv/bin/python -m scripts.benchmark_matrix`。该脚本会清空自己专用容器的应用业务表并恢复新快照，不操作原28432数据库或28080服务。已有输出目录拒绝覆盖。自动汇总脚本默认读取本次归档的matrix目录。
"""
(ROOT / "docs/performance-phase2.md").write_text(text)
print(json.dumps([{k: v for k, v in x.items() if k != "runs"} for x in summary], indent=2))
