# CampusRush Phase 4 简历表述

可按岗位从以下三条选两条。完整条件与原件见 [测试与性能证据](CAMPUSRUSH_PHASE4_TEST_AND_PERFORMANCE_EVIDENCE.md)。

- 用 Compose 和 Nginx 部署两个 FastAPI 实例，共享 PostgreSQL、Redis 和 JWT。在 rootless Podman 验证轮询、跨实例用户限流及同 Key 幂等。停止一个实例后另一实例继续服务，恢复实例重新接流量，重建 API 后历史预约可查。
- 在保持 API 合计 1 CPU、512 MiB、两个 Worker 和 60 条数据库连接预算的条件下，实测 1000 个用户争抢 100 个名额。100 次成功、706 次库存不足，194 次数据库 503，库存守恒且无重复有效预约。通过 Request-ID 关联客户端和 Nginx，上游分发为 500/500。
- 用 PostgreSQL Transactional Outbox、RabbitMQ 发布确认和 Celery 晚 ACK 实现预约成功站内通知。复现发布确认后 Relay 退出，以及通知提交后 Worker 退出。分别观察到不同任务 ID 重复发布和同任务 ID 重投，依靠 event_id 约束保持单条通知。原有 37 项测试均已回归。

口述时给出测试边界。双 API 是单宿主验证，Nginx、数据库和 Broker 各有单点。异步开关对照用于说明额外写入和后台等待，吞吐受测试轮次及宿主调度影响。重点放在故障窗口、可靠恢复和可复算证据。
