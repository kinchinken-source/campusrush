# CampusRush Phase 4 实测与证据

原件统一位于 evidence/phase4。基线从 Phase 3 交付包恢复并逐项验证了清单中 713 个文件。Phase 4A 与 4B 分别保存运行原件。回归使用真实 PostgreSQL 与 Redis，通过 ASGITransport 访问 FastAPI。黑盒验收访问真实 Nginx 和 API 容器，使用真实 HTTP。宿主使用 rootless Podman，Docker Engine 实机验收待完成。

## 回归与冷启动

| 检查 | JUnit 路径 | 通过 |
|---|---|---:|
| 开发前 Phase 3 基线 | evidence/phase4/baseline/pytest.xml | 37 |
| Phase 4A 双实例阶段 | evidence/phase4/4a/pytest.xml | 37 |
| Phase 4A 新卷迁移门槛 | evidence/phase4/4a/startup-gate-pytest.xml | 37 |
| Phase 4B 首次集成 | evidence/phase4/4b/pytest.xml | 37 |

前置 pytest 有一个缓存目录权限警告，后续测试服务把缓存放到 work。冷启动的 startup-gate-*-timestamps.log 显示两个 API 在绑定前均确认数据库迁移版本。原测试文件和断言保持原字节。

## 4A 双实例和突发负载

同一个 JWT 在两个实例上返回本人 ID。21 次同 Key 预约有 20 个 201，其中 19 次重放，第 21 次触发跨实例用户配额，库存只减 1。外部随请求提供的转发地址被覆盖，不受信任容器直接发给 API 的转发地址被忽略。两个内部 edge 来源分别被识别，宿主端口经 rootless 转发产生共享地址。

停止 API1 到启动之间记录 1 个 502、11 个 API2 的 200、1 个停止完成前由 API1 返回的 200。恢复后 API1 又收到请求。替换其容器后，从新的 API1 可查询原预约，库存不变。

| 环境 | 201 / 409 / 429 / 503 / timeout | 时长秒 | 新预约/s | 201 P95 ms |
|---|---|---:|---:|---:|
| 历史 Phase 3 shared-ip-audit | 100 / 743 / 0 / 157 / 0 | 14.222 | 7.03 | 5529.55 |
| Phase 4A run-02 | 100 / 706 / 0 / 194 / 0 | 10.476 | 9.55 | 4703.37 |

两轮为 1000 个不同用户各发一次，目标时段 100 名额，均用 IP 只统计策略及总 API 1 CPU / 512 MiB、2 Worker、60 连接。P3 使用限额客户端容器，4A 使用宿主四进程，另有受限额的 Nginx。历史对照不能归因于多实例，4A 实测的系统失败数较高。观察吞吐为新建数除以从释放到最后响应的墙钟。

| 4A 状态 | 数量 | 客户端 P50/P95/P99 ms |
|---|---:|---|
| 总体 | 1000 | 7993.82 / 10006.57 / 10286.94 |
| 201 | 100 | 3573.72 / 4703.37 / 4776.67 |
| 409 SLOT_FULL | 706 | 7668.51 / 10093.42 / 10301.34 |
| 503 DATABASE_UNAVAILABLE | 194 | 8793.86 / 9599.57 / 9813.82 |
| 429 与客户端超时 | 0 | 无样本 |

原件 evidence/phase4/4a/run-02 下包括 smoke、failover、burst、客户端逐请求 trace、Nginx 日志和资源采样。1000 个响应 ID 全部匹配 Nginx 上游日志，500/500。库存 100 = 100 confirmed + 0 remaining，重复有效预约为 0。32 次 PG 观测的 API 连接峰 60，Lock 等待连接峰 55，另存 14 次容器资源观测。连接总数计入空闲行，瞬时峰值可能漏采。分状态使用 nearest-rank 分位数。

## 4B 可靠性

| 场景 | 测试断言及原件字段 |
|---|---|
| A 正常 | 201，published_at 非空，Celery inserted，通知一条 |
| B 同 Key | 4 次 201，其中 3 次重放，预约、事件、通知各一条 |
| C 重复消息 | 3 个新的 task_id 全部输出 duplicate，通知仍一条 |
| D 事务回滚 | 真 PG DEFERRED 触发器于 COMMIT 抛 40001。503，库存未扣，预约、账本、事件均回滚 |
| E Relay 停于发布前 | API 正常提交事件。Relay 重启后发布与消费 |
| F Broker 停机 | API 正常提交，Relay 记录失败。Broker 恢复后在预算内重发 |
| G 发布确认后、标记前崩溃 | SIGKILL，初次消息已消费。恢复后同 event_id 配不同 task_id 再消费，通知一条 |
| H 通知提交后、ACK 前崩溃 | WorkerLostError，同 task_id、redelivered=true，PG 去重将结果保持为一条 |
| I 归属隔离与历史 | 本人 200 可见，另一账号 200 空列表，匿名 401，取消后保留历史成功事件 |
| J 回归 | 37 项原用例与双实例黑盒测试分别执行 |

首次 Broker 实验中，五次重试在 Broker 重新监听前用完，事件保留失败终态。调整 Relay 退避及 RabbitMQ Erlang 调度参数后复跑。第二次的队列探针在统计收敛前读到 0，稍后读取为 1。第三次的补充探针因脚本缺少 time 导入中止。原件独立保留。验收结论引用最终一轮。

Relay 输出 broker_confirmed、published、publish_failed、publish_exhausted 结构化日志，Worker 输出 inserted、duplicate、consumer_retry 与 redelivered。Relay --status 返回整库待处理数、最老等待时间、已发布和失败数。压测采样按目标时段隔离，避免把其他实验事件加入分母。


最终可靠性记录为 `12 项场景原件`（本地原始证据）。A–I 全部完成，另外验证了 mandatory 错误路由与人工恢复、已确认消息跨 Broker 重启，以及消费者 DB 异常重试。J 单列为回归。F 第一次观测到失败时 attempts=1，最终在第 3 次尝试确认发布。G 的发布后注入进程退出码为 137，H 的同任务重投保持 retries=0 和 redelivered=true。另一次数据库注入的应用级重试由 retries=0 变为 1。

最终可靠性运行中的 Relay 主进程日志记录 8 次确认后标记和 2 次发布失败。诊断进程另外完成 5 次错误路由和一次确认后杀进程，详见 unroutable-attempt-*.log 与 confirmed-crash.log。Worker 日志记录 8 次 inserted、5 次 duplicate 和 1 次 consumer_retry。该日志统计只覆盖这次可靠性运行，4B 性能运行单独归档。Broker 持久性检查中，Worker 停止，队列在 Broker 重启前和恢复后均为 quorum、durable、ready=1、unacked=0，随后完成消费。

## 通知开关固定负载

同一 4B 部署、相同应用镜像及容器配额。顺序为关、开、开、关。每组使用同一批 200 用户、16 个并发、单独的 200 名额时段与唯一 Key，预热 32 次认证 GET。Relay、Worker、Broker 在四组均在线。4B 数据库启用了 track_commit_timestamp，预约与通知的 COMMIT 时间通过两条未更新目标行的 xmin 查询。前台延迟从请求开始到完整 HTTP 响应。后台延迟是 PostgreSQL 的通知提交时间减去预约提交时间。采样峰值可低于瞬时真实峰值。

| benchmark-02 | 201/s | 客户端 P50/P95/P99 ms | 通知提交差 P50/P95/P99 ms | 待发布采样峰 | 最老采样秒 |
|---|---:|---|---|---:|---:|
| 1 关 | 45.09 | 155.0 / 1795.7 / 2369.5 | — | 0 | 0.000 |
| 2 开 | 37.02 | 263.4 / 1292.3 / 1912.2 | 188.3 / 532.9 / 790.4 | 6 | 0.193 |
| 3 开 | 43.61 | 295.9 / 813.3 / 1447.7 | 145.1 / 206.8 / 215.0 | 5 | 0.144 |
| 4 关 | 60.96 | 179.3 / 800.6 / 1137.3 | — | 0 | 0.000 |

四组各 200 个 201，库存守恒。开启组各有 200 条已发布 Outbox 与 200 条通知，关闭组均为 0。原件 `benchmark-02`（本地原始证据） 逐组保留 requests.json、commit-times.json、samples.json 与 summary.json。开启时增加一次事务内 INSERT 并启动实际后台消费。宿主调度、运行顺序和连接复用仍使单组差异明显，样本不足以估计稳定的性能变化。当前证据支持测量新增开销和通知时延。

首次 `benchmark-01`（本地原始证据） 也保留四组各 200 个 201，开关恢复结束时 Podman 因静态代理地址残留退出 125。针对本项目重建网络并保留卷，解除了 Nginx 的容器启动依赖，再执行 benchmark-02。冷启动时 Nginx 可先绑定入口，成功开放以 readiness 为准。

后续容量关注项为热行/连接池压力、单 Relay 的排队、按 event_id 定位死信与保留期。当前未验证磁盘损坏恢复、跨主机、多 Relay 协调或官方 Docker Engine 实机。RabbitMQ 持久卷重启证据限于本机单节点。Celery 5.5.3 的 direct exchange ETA 回退会在 Worker 内等待，本次额外重试是秒级短延迟。


## J 最终回归与发布确认现场

最终 `JUnit`（本地原始证据） 记录 37 通过、0 失败、0 错误、0 跳过。4A 黑盒流程在 4B 配置下重跑完整通过，包括 JWT、IP 转发、跨实例配额与 Key、停止/恢复/重建 API。原件为 `deployment-regression`（本地原始证据）。

4B 热点回归 1000 个不同用户，100 个 201、732 个库存不足、168 个数据库 503、0 个 429、0 个客户端超时。API 分布 500/500，100 个有效预约、0 剩余、0 重复。时长 11.154 秒，8.97 新预约/s，201 P95 5038.1 ms，整体 P95 10597.9 ms。API 数据库连接峰 60，全客户端连接观测峰 62。后台与 API 用不同 application_name 记录。

`Broker 通道现场`（本地原始证据） 可见 confirm=true 的发布通道，`Broker 队列现场`（本地原始证据）显示业务队列及死信队列 durable，采样时队列已清空且 unacked=0。发布确认、被拒路由、跨重启持久性及消费确认由不同实验支撑。

执行入口为 scripts/phase4ctl a/b up --build -d、tools test、scripts.phase4a_accept、scripts.phase4b_accept 和 scripts.phase4b_benchmark。完整步骤见 [README](../../README.md)。本轮源码基线、各轮失败日志、原始 HTTP trace、PG 库存、容器资源、Celery 和 RabbitMQ 日志均可在 evidence/phase4 复核。


## 默认配置复验

撤下测试头和故障钩子后，重新验证默认 4B。新合成用户获得 201，查询到真实站内通知。原件为 evidence/phase4/4b/default-profile-demo.json。Alembic check 报告 No new upgrade operations detected。版本记录为 Python 3.12.16、Celery 5.5.3、Kombu 5.5.4、amqp 5.3.1、RabbitMQ 4.1.8。

默认复验后，待发布数为 0。失败计数包含早期短退避实验留下的一条终止 Outbox，保留供恢复演示和诊断。它有原始失败记录，当前通知成功路径不受该条影响。
