# CampusRush Phase 4 面试复习

先用架构图讲进程边界，再选一个故障窗口画时序。每段用一次真实测试收尾。源码入口的函数及行号见 [源码调用链](CAMPUSRUSH_PHASE4_SOURCE_CHAINS.md)。

| 问题 | 结合本项目的回答 | 连续追问与答法 |
|---|---|---|
| 为什么要拆成两个 API 实例？ | 用独立进程和容器验证代理分流、容器替换和 API 实例恢复。两边共享 PG、Redis、JWT。 | 为什么仍不是整套 HA？单 Nginx、PG、Redis、RabbitMQ、同一个宿主都可中断服务。证据只覆盖 API1 故障。 |
| Nginx 默认怎么分发？ | 等权重轮询，upstream zone 保存共享状态，resolve 重新解析服务名。首次热点突发分布 500/500。 | 为什么会有 502？被动检测依赖首个真实失败。停止时确实观察到 1 个 502，随后由 API2 服务。 |
| 为什么关闭代理自动重试？ | 代理看到连接异常时，不能判断业务事务是否已经提交。客户端按原 Key 查询或重试，使业务身份不变。 | POST 重放也会被限流吗？会。只读账本恢复接口独立于预约准入。 |
| 怎么相信客户端 IP？ | Nginx 用实际 socket 对端覆盖 X-Forwarded-For，Uvicorn 只信任固定代理 IP。用站内两来源和直连验证。 | rootless 映射为何看见共享 IP？本机端口转发会重新映射对端。正式 IP 只统计，外网代理链需按部署独立验证。 |
| 两实例会把池翻倍吗？ | 每容器一个 Worker，每 Worker 最多 30 条连接，合计 60。Phase 3 已经是两个 Worker。 | 为什么仍有 503？池容量只是上限，同一库存行串行竞争，池获取和 PG 锁等待仍存在。 |
| 共享 Redis 之后如何证明限流跨实例？ | 用同一个 JWT 和 Key 连续走两个实例，前 20 次返回 201（19 次重放），第 21 次触发用户配额，实际库存只扣一次。 | 数据都来自同 Key，为什么会扣限流额度？准入在读幂等账本之前。 |
| Outbox 解决哪一个丢消息窗口？ | 成功预约和事件行一同提交，API 进程提交后即使退出，Relay 仍从 PG 事件恢复。 | 如果改为事务内直接 publish？会长时间持锁，还可能 Broker 已接收而 PG 回滚。 |
| 发布确认说明了什么？ | Broker 确认发布处理后才标记 published_at。mandatory 返回单独处理，否则无 binding 时 exchange 可能 ACK 一个未路由消息。 | 怎么验证？故意使用隔离的错误 routing key，事件进入失败保留。另在 Worker 停止时让已确认消息跨 Broker 重启。 |
| 为什么 Relay 不持事务到网络完成？ | 单 Relay 用 autocommit SELECT 取到期事件，网络后另开一条 UPDATE，提高数据库可用性。 | 会不会重复？Broker 确认后、写 PG 前杀进程会重投。消费者按 event_id 去重。 |
| 消费者如何去重？ | 通知 event_id 是 PG 主键，INSERT ON CONFLICT DO NOTHING 在独立事务中决定实际插入。 | 为什么不用 task_id？同事件可被 Relay 发成多个 Celery task_id。两次不同 task_id 的投递已实测。 |
| 晚 ACK、重投和应用重试怎么区分？ | 晚 ACK 把确认推到任务处理后。Worker 子进程突然死时可 requeue 原投递。应用重试会发带 retries 的任务。 | 证据？postrun 杀子进程后记录 WorkerLostError、同 task_id 与 redelivered=true。DB 插入失败的另一个实验显示 retries 增加。 |
| RabbitMQ 持久队列足够吗？ | 要有 durable queue、持久消息、正确路由、确认和可靠卷。还需验证消费者下线时的积压在 Broker 重启后仍能读到。 | quorum queue 是 HA 吗？当前副本数量为单节点，容器重启可以恢复卷，宿主机或磁盘损坏仍是风险。 |
| 达到重试上限时怎么办？ | 未发布事件保留 attempts、failed_at 和错误类别，由人工确认后 --retry。消费者失败达到预算进入死信队列。 | 已发布标记代表通知已生成吗？只代表 Broker 边界。查通知或消费日志确认下游结果。 |
| 为什么取消后仍能看到通知？ | 通知记录一个历史预约成功事件。当前是否取消查原预约资源。 | 如何保证查不到其他人的？用经过验证的 CurrentUser ID 做数据库查询条件，访问测试覆盖未登录和另一账号。 |
| 异步是否提高预约 RPS？ | 接口仍多一条同事务 Outbox INSERT。对照用相同 CPU、内存、连接池、200 次成功尝试和 16 并发，另量通知完成。 | 两个指标怎么衡量？HTTP P95 与成功预约/s 衡量前台，PG 两次提交时间差与最老待处理时间衡量后台。 |
| 先学什么？ | 先读 Nginx 请求和跨实例 Key，然后画同事务 Outbox。最后读两条崩溃的事件 ID、task_id、redelivered 证据。 | 如何表述边界？按单机测量和库存守恒描述。用具体失败数，避免把架构名当可靠性证明。 |
