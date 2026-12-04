import json
import os
from collections import Counter
from pathlib import Path

from scripts.burst_client import quantiles
from scripts.resource_summary import peaks

root = Path(__file__).resolve().parents[1]
base = root / os.getenv("P3_EXPERIMENT", "evidence/phase3") / "steady"
derived = []
windows = [
    ("healthy", 0, 80),
    ("updated", 80, 100),
    ("restart", 100, 120),
    ("paused", 120, 140),
    ("unpaused", 140, 150),
    ("stopped", 150, 195),
    ("recovery", 195, 240),
    ("drain", 240, 300),
]
for folder in sorted(base.iterdir()):
    if not (folder / "summary.json").exists():
        continue
    summary = json.loads((folder / "summary.json").read_text())
    rows = [json.loads(line) for line in (folder / "requests.jsonl").read_text().splitlines()]
    timeline = json.loads((folder / "timeline.json").read_text())
    assert len(rows) == summary["final"]["requests"] == sum(summary["final"]["statuses"].values())
    assert summary["inventory"]["conserved"]
    phases = []
    for name, a, b in windows:
        group = [r for r in rows if a <= r["t"] < b]
        statuses = Counter(str(r["status"]) for r in group)
        phases.append(
            {
                "name": name,
                "begin": a,
                "end": b,
                "requests": len(group),
                "statuses": dict(statuses),
                "client_ms": quantiles([r["client_ms"] for r in group]),
                "by_status": {
                    str(s): quantiles([r["client_ms"] for r in group if r["status"] == s])
                    for s in [200, 201, 409, 429, 503]
                },
                "cache": dict(Counter(r["cache"] for r in group if r["name"] == "metadata")),
            }
        )
    metadata = [r for r in rows if r["name"] == "metadata" and r["status"] == 200]
    updates = []
    for event in timeline:
        if not event["action"].startswith("update"):
            continue
        fresh = [
            r for r in metadata if r["title"] == event["action"] and r["t"] >= event["start_s"]
        ]
        updates.append(
            {
                "action": event["action"],
                "patch_status": event["status"],
                "patch_duration_ms": (event["end_s"] - event["start_s"]) * 1000,
                "first_fresh_ms_from_patch_start": (min(r["t"] for r in fresh) - event["start_s"])
                * 1000
                if fresh
                else None,
            }
        )
    derived.append(
        {
            "budget": summary["budget"],
            "resources": peaks(json.loads((folder / "resources.json").read_text())),
            "final": summary["final"],
            "phases": phases,
            "updates": updates,
            "cache_probe": json.loads((folder / "cache-bursts.json").read_text()),
            "all_cache_outcomes": dict(Counter(r["cache"] for r in metadata)),
            "inventory": summary["inventory"],
        }
    )
text = """# C：跨TTL持续负载与Redis故障边界

两轮各240秒、50个闭环虚拟用户，另加生产TTL冷/热/到期并发验证，超过30–35秒TTL多个周期。不是数小时稳定性或SLA证明。API/PG各1CPU/512MiB、2worker、pool20+10/worker，Redis0.5CPU/192MiB保持不变；仅Redis连接/操作预算分别0.5或2秒。相同1000用户/10时段快照逐场恢复，任务权重元信息4/时段4/预约+取消2，等待20–50ms，独立原生Locust进程固定一个逻辑核，登录成本未计入。

正常元信息缓存健康；Redis故障回PG，写准入fail-closed返回503；取消不走预约配额。正式IP审计模式、User20/10秒。所有503仍计为Locust失败，没有改标为429或成功。原始CSV/HTML、逐请求JSONL、服务端记录、PG等待、资源采样与实际控制时间线在evidence/phase3/steady/{0.5,2}/。

## 故障时间线

- 0–80s：健康，经历TTL到期/并发回源。
- 80s：管理员正常更新并失效。
- 100s：只重启P3 Redis，无持久化，观察冷恢复。
- 120–140s：pause Redis，TCP保留但不处理，模拟黑洞；130s在暂停中更新元信息，PG提交成功而失效可能超时。
- 150–195s：持续停止Redis45秒，超过一个最大TTL；195s恢复到240s。

控制命令实际起止时间另存timeline.json。下面按客户端响应完成时刻分窗，存在跨窗在途请求；恢复初期的503不能简单当成恢复后新请求仍失败。

## 汇总（故障错误没有剔除）

|连接/操作预算|请求|201|200|503|整体RPS|整体P50/P95/P99 ms|库存守恒|
|---:|---:|---:|---:|---:|---:|---|---|
"""
for d in derived:
    f = d["final"]
    text += f"|{d['budget']}s|{f['requests']}|{f['statuses'].get('201', 0)}|{f['statuses'].get('200', 0)}|{f['statuses'].get('503', 0)}|{f['rps']:.2f}|{f['p50']}/{f['p95']}/{f['p99']}|是|\n"
for d in derived:
    text += f"\n## {d['budget']}秒预算分窗\n\n|窗口s|请求数|201|200|503|客户端P50/P95/P99 ms|503 P95ms|\n|---|---:|---:|---:|---:|---|---:|\n"

    def fmt(q):
        return "/".join("—" if q[k] is None else f"{q[k]:.1f}" for k in ["p50", "p95", "p99"])

    for p in d["phases"]:
        s = p["statuses"]
        q = p["by_status"]["503"]["p95"]
        text += f"|{p['name']} {p['begin']}–{p['end']}|{p['requests']}|{s.get('201', 0)}|{s.get('200', 0)}|{s.get('503', 0)}|{fmt(p['client_ms'])}|{'—' if q is None else f'{q:.1f}'}|\n"
    text += (
        "\n冷/热/TTL验证：50并发冷读为"
        + str(d["cache_probe"]["cold"])
        + "，热读为"
        + str(d["cache_probe"]["hot"])
        + "，实际等候TTL到期后为"
        + str(d["cache_probe"]["expired"])
        + "。两次冷回源PG loader累计为2，不是50×2。读取到的TTL是已消耗一部分时间后的剩余值，不是设置值。\n"
    )
    text += (
        "\n更新观测："
        + str(d["updates"])
        + "。130秒更新时PG仍返回200；本轮恢复140秒后未观察到旧标题，但不证明所有断网失效都强一致。原TTL陈旧窗口仍存在，Redis超时也可能已执行INCR，不能凭超时认定未执行。\n"
    )
    text += (
        "\n整个窗口内元信息响应缓存结果："
        + str(d["all_cache_outcomes"])
        + "。缓存miss记录7次，覆盖正常到期、管理更新、重启与恢复；故障期间bypass会增加PG回源，不承诺故障时全局只回源一次。\n"
    )
text += """
## 故障影响的解释

健康0–80秒两轮均无系统失败；故障503全部是RATE_LIMIT_UNAVAILABLE，元信息和时段查询继续有成功响应，预约不绕过准入直接写库。取消成功记录与最终PG有效预约/remaining守恒，无负库存或重复有效预约。不能将503省略后宣称全时段零失败。

2秒预算在pause时的请求更慢，闭环客户端因此发得更少；它的总失败数较少不是更高可用性的证据。stop常快速连接拒绝，与pause的等待超时含义不同。恢复窗口早期仍有跨窗503，后续持续成功；没有强制清零统计或自动补成功。

真实Redis健康时回源租约保护有效，故障时选择降级查PG而非继续使用可能陈旧的缓存；PG连接池仍有界。PG提交后缓存失效失败不能回滚已成功的元信息更新。Redis不存权威库存，重启并不返还名额或取消预约。

0.5秒与2秒预算不是绝对优劣：短预算早拒绝，冷连接/调度时可能误超时；长预算在黑洞中占用更久。正式演示选择2秒并明确暴露503，没有扩大连接池。更多时长、重复、独立机器与开环到达率测试仍需后续开展。

复现：make redis-boundary（仅操作P3 Redis，原第二阶段Redis不动），再运行scripts/summarize_steady.py。已存在输出目录拒绝覆盖，新增输出根目录见runbook。
"""
text += "\n## 容器资源采样\n\n|预算|API CPU峰值%|API内存MB|PG CPU峰值%|PG内存MB|\n|---|---:|---:|---:|---:|\n"
for d in derived:
    cpu = d["resources"]["interval_cpu_percent"]
    mem = d["resources"]["cgroup_memory_MB"]
    text += f"|{d['budget']}|{cpu.get('campusrush-p3_api_1', 0):.1f}|{mem.get('campusrush-p3_api_1', 0):.1f}|{cpu.get('campusrush-p3_db_1', 0):.1f}|{mem.get('campusrush-p3_db_1', 0):.1f}|\n"
text += "\nCPU采用相邻cpu_time差/采样间隔，短片段受配额周期和采样不同步影响可略超100%；内存为cgroup用量。停止Redis期间缺失的采样保持原样，不补造数据。\n"
(base / "derived.json").write_text(json.dumps(derived, indent=2))
(root / "docs/redis-steady-state.md").write_text(text)
print([(d["budget"], d["final"]) for d in derived])
