# CampusRush Phase 4 架构

Phase 4 在独立工程扩展 Phase 3。Phase 3 用一个 API 容器内的两个 Uvicorn Worker 提供服务。4A 把两个 Worker 放入两个 API 容器，通过 Nginx 接入。4B 加入一条从 PostgreSQL 提交到站内通知的异步链。预约、取消、幂等和 Redis 配额仍共享原有实现。

```mermaid
flowchart LR
    client[HTTP 客户端] --> nginx[Nginx]
    nginx --> a[API1 单 Worker]
    nginx --> b[API2 单 Worker]
    a --> r[(Redis 缓存和配额)]
    b --> r
    a --> pg[(PostgreSQL)]
    b --> pg
    migrate[一次性 Alembic] --> pg
    pg -->|读取到期 Outbox 事件| relay[单 Relay]
    relay -->|持久消息和路由确认| rabbit[(RabbitMQ 队列和卷)]
    rabbit -->|未 ACK 投递| worker[Celery prefork 单并发]
    worker -->|按 event_id 插入通知| pg
```

4A 的图保留至 Alembic、PostgreSQL 和 Redis。4B 由 Compose 覆盖文件加入 Relay、Broker、Worker 和第二条迁移。对外只有 Nginx 回环端口，4A 为 31080，4B 为 32080。API 同时加入 edge/data，PG、Redis、Broker、Relay、Worker 使用内部 data。API 共享 JWT、业务库和 Redis namespace。两套项目分别命名，独立卷可同时保留。

| 角色 | CPU | 内存 | PostgreSQL 预算 |
|---|---:|---:|---:|
| 两个 API 合计 | 1 | 512 MiB | 2 实例 × 1 Worker × (20 + 10) = 60 |
| PostgreSQL | 1 | 512 MiB | max_connections 100 |
| Redis | 0.5 | 192 MiB | 0 |
| Nginx | 0.25 | 96 MiB | 0 |
| 4B RabbitMQ | 0.5 | 512 MiB | 0 |
| 4B Relay | 0.25 | 128 MiB | psycopg 串行 1 |
| 4B Celery Worker | 0.5 | 256 MiB | 单子进程池上限 2 |
| Alembic | 一次性 | 一次性 | 配置池上限 2 |
| 按需回归 | 测试环境 | 测试环境 | 独立 campusrush_test 数据库，池上限 20 |

常驻连接预算 63，迁移并行时预算 65，余 35 供运维和 PostgreSQL 保留连接。回归用同一隔离 PG 实例内的不同数据库，压测阶段单独运行。API/Nginx/Worker/Relay 使用非 root 用户，PostgreSQL、Redis、RabbitMQ 由官方镜像入口管理启动身份。Nginx 有固定 edge 源地址，Uvicorn 仅信任该地址。Nginx 动态解析 API，与 API 更换独立。启动命令返回后以 readiness 判断业务开放。

| 数据 | 权威与用途 |
|---|---|
| reservations、event_slots、idempotency_records | 原 PG 事务，执行条件扣库存、预约、账本。取消仍按固定锁序返还 |
| outbox_events | 每种事件类型与 reservation_id 的唯一组合。含事件 ID、所有者快照、发布时间、尝试次数、下一次时间及终态错误 |
| notifications | event_id 为主键。内容是已发生的预约成功事件，查询按 JWT 已确认的用户 ID 过滤 |
| Redis | 原活动元信息缓存及用户/IP 配额，正式 IP 仅统计 |
| RabbitMQ | 持久消息经 durable direct exchange 路由到 durable quorum queue。单节点有本机持久化卷，失败消息可进入 durable dead-letter queue |

出站事件与通知用不可变业务 ID 与快照表达历史。迁移没有把这两张表通过外键绑到可变预约行或用户行。Relay 成功发布后更新尝试次数和 published_at。失败最多尝试五次，带抖动的指数退避。人工重试仅重置终止的未发布行。Consumer 从 PG 按 event_id 读取事件快照后插入通知，再允许 ACK。处理重复时唯一键返回零行。

可用性范围为单宿主内 API 实例切换与通知故障恢复。单 Nginx、单 PG、单 Redis 和单 RabbitMQ 都是共享故障点。跨系统存在已确认发布但 PG 标记未提交的窗口，以及通知提交后 Celery ACK 尚未发出的窗口。重投后业务按事件主键去重。保留历史账本、Outbox 与通知，当前没有保留期清理。单 Relay 部署没有集群选主或并行认领。Broker 数据卷损坏、宿主故障和恢复时长需要另外验证。

依赖实测版本和证据见同目录 TEST_AND_PERFORMANCE_EVIDENCE。官方语义参考见 [Celery 5.5 配置](https://docs.celeryq.dev/en/v5.5.3/userguide/configuration.html)、[RabbitMQ 确认](https://www.rabbitmq.com/docs/confirms)及[队列行为](https://www.rabbitmq.com/docs/quorum-queues)。
