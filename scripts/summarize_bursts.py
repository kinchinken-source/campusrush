import json
import os
from collections import Counter
from pathlib import Path

from scripts.burst_client import quantiles
from scripts.resource_summary import peaks

root = Path(__file__).resolve().parents[1]
base = root / os.getenv("P3_EXPERIMENT", "evidence/phase3") / "bursts"
summary = []
text = """# A：1000请求突发的客户端与服务端耗时

第二阶段客户端原本已是独立进程，并没有与API共用事件循环。问题是客户端把1000个HTTPX协程集中于单个事件循环；本轮进一步使用独立容器、1/4个客户端进程对照。没有把“另开进程”伪装成此前不存在的架构修复。

## 固定条件与口径

全新campusrush-p3，API1CPU/512MiB、2worker，PG1CPU/512MiB、max_connections100；连接池20+10/worker没有放大，Redis0.5CPU/192MiB、2秒连接/操作预算。各场恢复相同1000用户、1活动、10时段快照，争抢第一个100名额时段；每个用户只发送一次。原生客户端独立进程固定一个逻辑核，未限制内存；容器客户端均1CPU/512MiB，单进程与4进程总资源不变。API开诊断，存在日志开销。共享宿主非独占物理CPU，单次实验不作显著性或SLA保证。没有可用且获授权的独立机器，本轮使用独立容器网络/进程命名空间，不接触其它机器。

客户端通过进程间Event同时释放，记录释放到协程运行的排队、trace TCP connect/send/receive/response_close、响应完成；服务端请求ID匹配逐请求JSONL，记录ASGI入口到response.start及body发送完成。服务器墙钟含框架调度、认证、连接池、SQL等待，不是纯业务CPU。pool_get含排队/新连接，SQL墙钟含网络/锁/客户端驱动调度。跨容器monotonic仅用于同宿主且未配置time namespace偏移的分解，不用于异机时钟比较。

pre-ASGI包括客户端调度/连接/网络/HTTP解析及ASGI入口前等待，无法仅靠middleware继续拆分socket backlog与协议层排队。post-server为客户端完成时间减服务器完成时间，包含接收、调度与连接交还。按每条请求计算后汇总，不把不同分位数相减/相加估算百分比。无此状态的分位数记为—，不填0冒充观测。

## 实测结果

|客户端/策略|201|409|429|503|总耗时s|201客户端P95ms|201服务器完成P95ms|IP拒绝|
|---|---:|---:|---:|---:|---:|---:|---:|---:|
"""
for directory in sorted(base.iterdir()):
    if not (directory / "summary.json").exists():
        continue
    d = json.loads((directory / "summary.json").read_text())
    rows = json.loads((directory / "requests.json").read_text())
    for r in rows:
        if r.get("server_start_ns") and "complete_ms" in r.get("server_record", {}):
            r["post_server_ms"] = (r["end_ns"] - int(r["server_start_ns"])) / 1e6 - r[
                "server_record"
            ]["complete_ms"]
    d["post_server"] = {
        str(s): quantiles(
            [r["post_server_ms"] for r in rows if r["status"] == s and "post_server_ms" in r]
        )
        for s in [201, 409, 429, 503]
    }
    s = d["status_counts"]
    client = d["latencies"]["201"]["client_ms"]["p95"]
    server = d["server_completion"]["201"]["p95"]
    text += f"|{directory.name}|{s.get('201', 0)}|{s.get('409', 0)}|{s.get('429', 0)}|{s.get('503', 0)}|{d['elapsed_s']:.3f}|{client:.1f}|{server:.1f}|{d['rejection_dimensions'].get('ip', 0)}|\n"
    samples = json.loads((directory / "pg-waits.json").read_text())
    d["pg_sample_peaks"] = {
        "connections": max(sum(w[3] for w in x["waits"]) for x in samples),
        "lock_waiters": max(sum(w[3] for w in x["waits"] if w[1] == "Lock") for x in samples),
    }
    d["codes"] = dict(Counter(r.get("code") or str(r["status"]) for r in rows))
    d["resources"] = peaks(json.loads((directory / "resources.json").read_text()))
    summary.append({"name": directory.name, **d})
    assert len(rows) == 1000 and len({r["user_id"] for r in rows}) == 1000
    assert d["matched_server_records"] == 1000 and d["inventory"]["conserved"]
text += """
所有场景成功预约100、目标时段剩余0（其余9个时段未争抢），无重复有效预约，库存守恒；系统错误不被重标为业务成功。每个场景原始worker文件、完整HTTPcore trace、按Request-ID匹配的服务端记录、PG等待事件和资源采样均在evidence/phase3/bursts/。

## 分状态客户端与服务端P50/P95/P99

"""
for d in summary:
    text += f"### {d['name']}\n\n|状态|数量|客户端P50/P95/P99 ms|服务器完成P50/P95/P99 ms|连接池获取P95ms|库存SQL墙钟P95ms|\n|---|---:|---|---|---:|---:|\n"

    def fmt(q):
        return " / ".join("—" if q.get(k) is None else f"{q[k]:.1f}" for k in ["p50", "p95", "p99"])

    for status in ["201", "409", "429", "503"]:
        row = d["latencies"][status]
        pool = row["server"]["pool_get_ms"]["p95"]
        sql = row["server"]["inventory_sql_ms"]["p95"]
        text += f"|{status}|{row['count']}|{fmt(row['client_ms'])}|{fmt(d['server_completion'][status])}|{'—' if pool is None else f'{pool:.1f}'}|{'—' if sql is None else f'{sql:.1f}'}|\n"
    text += "\n逐请求排队/建连/发送/响应交还及post-server分布见derived.json；这些阶段不全是可独立相加的子区间。\n"
text += """
## 可支持的结论与仍未知的部分

- 旧IP硬规则三组均800个429，触发维度全部是IP，不是用户配额。只准入200次不能拿来宣称1000合法用户都被后端处理。
- 相同容器总资源下，4客户端进程的201客户端P95比单进程更低，但服务器完成P95没有同步改善；这是负载发生器/链路差异，不是预约后端优化收益。服务器CPU、连接池和热行等待仍存在。
- 取消IP硬限制后，1000合法瞬时请求出现503；关闭整个防刷限流也没有消除503。数据库等待/有界池超时是可观察的容量边界，不能靠任意扩大连接池或只优化429掩盖。
- 1000个一次性突发与50虚拟用户闭环持续负载完全不同：后者响应慢会自然降低发出速率，不能将其RPS或P95替换突发结果。也不能将全部请求RPS写成成功预约吞吐。
- 这些是单宿主、单次分解；尚未独立测出协议层排队与数据库纯执行CPU的精确占比。服务器日志开销、网络路径、共享宿主噪声均是局限。

复现入口：先按runbook准备独立P3，`make burst-boundary`。输出目录已存在时拒绝覆盖，另设新目录或在新副本运行，不删除原件。启动时逐项核验实际容器开关，配置不匹配则直接失败。早期YAML共享配置覆盖与启动语法失败保存在独立失败目录，未混入正式结果。
"""

text += "\n\n## 资源和等待事件采样\n\n|场景|API CPU峰值%|API内存MB|PG CPU峰值%|PG内存MB|API连接峰值|Lock等待连接峰值|\n|---|---:|---:|---:|---:|---:|---:|\n"
for d in summary:
    cpu = d["resources"]["interval_cpu_percent"]
    mem = d["resources"]["cgroup_memory_MB"]
    pg = d["pg_sample_peaks"]
    text += f"|{d['name']}|{cpu.get('campusrush-p3_api_1', 0):.1f}|{mem.get('campusrush-p3_api_1', 0):.1f}|{cpu.get('campusrush-p3_db_1', 0):.1f}|{mem.get('campusrush-p3_db_1', 0):.1f}|{pg['connections']}|{pg['lock_waiters']}|\n"
text += "\nCPU来自相邻cpu_time差/真实采样间隔，100%为一逻辑核；内存为cgroup用量含页缓存。池与锁等待同时存在，API频繁接近单核配额，不能把闲置ClientRead当PG CPU。采样可能漏短峰值；CFS周期与采样不同步时短段可略超100%，不代表持续多核。不通过放大池作性能承诺。\n"
text += "\n## 成功预约201的客户端阶段观测（P95，ms）\n\n|场景|释放到协程开始|pre-transport|TCP建连|pre-ASGI|post-server残差|连接交还|\n|---|---:|---:|---:|---:|---:|---:|\n"
for d in summary:
    q = d["latencies"]["201"]
    text += f"|{d['name']}|{q['scheduling_ms']['p95']:.1f}|{q['pre_transport_ms']['p95']:.1f}|{q['tcp_ms']['p95']:.1f}|{q['pre_asgi_ms']['p95']:.1f}|{d['post_server']['201']['p95']:.1f}|{q['response_close_ms']['p95']:.1f}|\n"
text += "\n这些是有重叠边界的观测，不可相加。post-server是同宿主时钟的完成时间残差，服务器记录含发送后资源清理，个别值可能为负；不能将其当作纯网络延迟。\n"
(base / "derived.json").write_text(json.dumps(summary, indent=2))
(root / "docs/burst-latency-analysis.md").write_text(text)
print([(d["name"], d["status_counts"], d["pg_sample_peaks"]) for d in summary])
