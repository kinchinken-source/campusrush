# CampusRush Phase 4 源码链

## 1. Nginx 请求分发

每个 API 通过启动器以只读查询核对 Alembic heads，匹配镜像迁移后才绑定 Uvicorn 端口。Podman Compose 重建时出现的依赖进程启动顺序差异由此约束。 [scripts/phase4_serve.py:15](../../scripts/phase4_serve.py#L15)

两个服务名由容器 DNS 解析进 Nginx upstream 共享 zone。默认轮询选择后端，连接/发送/读取超时分别为 2/30/30 秒。max_fails=1 与 fail_timeout=3s 记录失败连接并暂避该实例，DNS 重新确认容器地址。proxy_next_upstream off 关闭跨实例自动重试，因此本次故障探针可看到失败。[deploy/nginx.conf.template:14](../../deploy/nginx.conf.template#L14) · [deploy/nginx.conf.template:42](../../deploy/nginx.conf.template#L42)

Nginx 丢弃来访请求的转发头内容并填入 socket 对端地址。API 仅对固定代理源 IP 接受该转发值。客户端原 Authorization、Idempotency-Key 等 HTTP 头继续传递。ASGI 观测中间件给返回请求生成 Request-ID，Nginx log_format 记录同一个 ID 与上游。开测试实例标识后，响应另带实例名及解析后的来源地址。[deploy/nginx.conf.template:35](../../deploy/nginx.conf.template#L35) · [compose.phase4a.yaml:28](../../compose.phase4a.yaml#L28) · [app/observability.py:66](../../app/observability.py#L66) · [scripts/phase4a_accept.py:23](../../scripts/phase4a_accept.py#L23)

## 2. 跨实例限流与幂等

admitted_user 校验 JWT 签名，使用 Redis 共享 user/IP key。即使请求被轮询到另一进程，用户 20 次/10 秒配额仍共享。IP200 的计数继续观测，生产路径按 User 配额执行。验证用户存在后，book 把规范化命令交给 idempotent_command。[app/api/routes.py:146](../../app/api/routes.py#L146) · [app/services/redis_support.py:140](../../app/services/redis_support.py#L140) · [app/api/routes.py:169](../../app/api/routes.py#L169)

事务插入唯一的 (user_id,key) 账本占位。不同实例同键竞争由 PG 裁决。相同指纹查询原响应，异参返回 409。业务路径先用 PG 条件 UPDATE 抢名额，再插预约。库存为零或重复有效预约时仍沿用原拒绝合同。跨实例重放返回原业务结果，可能先遇到预约限流。[app/services/reservations.py:21](../../app/services/reservations.py#L21) · [app/services/reservations.py:72](../../app/services/reservations.py#L72)

## 3. Outbox 事务写入

4B 预约 flush 成功生成 reservation ID 后，且 OUTBOX_ENABLED 打开时，reserve 把历史成功事件加入当前 Session。业务 savepoint 包住库存、预约和 Outbox，外层事务补齐幂等账本后一起提交。已经保存的结果从幂等分支返回，因而不会重新构造事件。新迁移通过 (event_type,reservation_id) 唯一约束限制每种逻辑事件，event_id 是其稳定身份。4B 回滚实验在真正 COMMIT 时抛错并逐表核对。[app/services/reservations.py:21](../../app/services/reservations.py#L21) · [app/services/reservations.py:72](../../app/services/reservations.py#L72) · [app/services/notifications.py:11](../../app/services/notifications.py#L11) · [migrations/versions/8ad4f153b29c_outbox_notifications.py:13](../../migrations/versions/8ad4f153b29c_outbox_notifications.py#L13)

## 4. 发布与失败恢复

Relay 串行 SELECT 到期、未发布、未终止行。psycopg autocommit 使 SELECT 先结束，发布网络等待不占用 PG 事务锁。Publisher 用 py-amqp confirm_publish、持久 delivery_mode=2、durable direct exchange 与明确的 routing key。mandatory Basic.Return 被回调捕获并按失败入账，再将已确认且已路由消息的 published_at 写入 PostgreSQL。[app/outbox_relay.py:126](../../app/outbox_relay.py#L126) · [app/outbox_relay.py:33](../../app/outbox_relay.py#L33)

失败后保留 last_error 类型与下一次时间。第五次仍失败则写 failed_at，人工定位后可 --retry 重置并重新调度。同一事件已到 Broker、尚未 mark_published 时杀死 Relay，恢复后产生另一个 task_id。消费者记录两次投递，却保持同一事件对应一条通知。[app/outbox_relay.py:97](../../app/outbox_relay.py#L97) · [app/outbox_relay.py:155](../../app/outbox_relay.py#L155) · [scripts/phase4_faults.py:32](../../scripts/phase4_faults.py#L32)

## 5. 消费、ACK 与重复

Celery prefork 子进程执行 generate_reservation_notification。任务参数是 event_id，业务用户与预约取自 PostgreSQL Outbox。事务 INSERT ON CONFLICT DO NOTHING RETURNING 决定新增还是重复，事务退出后任务才返回。数据库瞬态异常最多重试三次，超过预算或输入非法送死信。RabbitMQ quorum queue 有 delivery limit，Worker 丢失时可重投。[app/notification_tasks.py:43](../../app/notification_tasks.py#L43) · [app/notification_tasks.py:77](../../app/notification_tasks.py#L77) · [app/services/notifications.py:21](../../app/services/notifications.py#L21)

测试专用 task_postrun 在返回 inserted 后、父进程收到结果发送 ACK 前杀死子进程。实测父进程 WorkerLostError，RabbitMQ 重投原 task_id，delivery_info.redelivered=true，新子进程命中 event_id 去重返回 duplicate。消费成功和 ACK 是否发生由任务结果、Broker 队列状态和红投事件联合核验。生产 Compose 不载入故障入参模块。[scripts/phase4_faults.py:14](../../scripts/phase4_faults.py#L14) · [scripts/phase4b_accept.py:102](../../scripts/phase4b_accept.py#L102)

## 6. 通知查询

GET /api/v1/notifications 的 CurrentUser 经 JWT 和 PG 用户校验，SQL WHERE 使用 user.id，按 created_at 倒序分页。响应说明过去何时发生预约成功和何时生成通知，预约当前状态仍在原预约接口。无身份 401。另一个认证用户查询自己的空收件箱时返回 200 空列表。[app/api/routes.py:263](../../app/api/routes.py#L263)
