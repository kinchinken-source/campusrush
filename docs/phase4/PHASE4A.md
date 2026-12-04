# Phase 4A 独立部署验收

2026-11-28，rootless Podman 5.6.0、podman-compose 1.6.0、Nginx 1.28.2。原 Phase 3 交付哈希匹配，独立容器开发前 37 项通过，4A Compose 测试服务 37 项再次通过。Docker Engine 与官方 Compose 运行待验证。

仅发布回环 31080。Nginx、API1、API2 共享 edge 网段，API 还连接无宿主映射的 data 内部网段。数据库使用 campusrush-p4a 专用命名卷。每个 API 单 Worker、0.5 CPU、256 MiB、20+10 数据库连接。总计 1 CPU、512 MiB、最多 60 个 API 连接。另给 Nginx 0.25 CPU 和 96 MiB。PostgreSQL 1 CPU、512 MiB、max_connections=100，Redis 0.5 CPU、192 MiB。迁移池预算 2。

历史 Phase 3 单容器双 Worker 与本轮 API 总配额相同。本次新增代理，客户端从宿主独立 4 进程发出，早期 Phase 3 客户端为独立配额容器，因而两场只作背景对照。4A 一次释放 1000 次、100 名额，100 成功、706 SLOT_FULL、194 DATABASE_UNAVAILABLE，429 与客户端超时为 0。观察到 9.55 新预约/s，201 P95 4703 ms，总 P95 10007 ms，PG 客户连接峰 60。API 分布 500/500。单热点下仍有数据库失败。

验收证据在 evidence/phase4/4a/run-02。相同 JWT 在两实例有效，21 次同 Key 尝试仅产生 1 次业务效果。前 20 次返回 201（含 19 次重放），21 次触发跨实例用户限流。停止 API1 期间抓到 1 个 502、11 个 API2 的 200，另有 1 个在停止完成前由 API1 返回的 200。恢复后 API1 重新处理。重建使 API1 容器 ID 变化，查询仍见原预约，库存一致。

Nginx 使用默认轮询、动态 DNS 和被动失败记录。代理覆盖 X-Forwarded-For，Uvicorn 只信任固定代理地址。不同 edge 内部来源在 API 上保持不同 IP，直接来自非代理节点的转发头被忽略。本机 rootless 端口发布会把宿主来源映射成共享地址，因此不能从这些端口证明公网源 IP 保真。正式 IP 策略仍然只统计。代理不自动换上游重试，单实例故障期间客户端可能收到 502。单机 Nginx、PG 和 Redis 都是共享故障点。

首次 Nginx 探针受宿主代理变量影响。改用 wget -Y off 后健康。首次直接 HTTP 探测也受代理变量影响，第二轮用 trust_env=False。原始失败日志保留。

使用生成的本地 .env。Podman 示例设置 P4_ENGINE=podman 和 P4_COMPOSE_PROVIDER 为 podman-compose 路径，Docker 默认使用 docker compose。在工程根运行 scripts/phase4ctl a up --build -d。启用 P4_TEST_API1=api1、P4_TEST_API2=api2、P4_DIAGNOSTICS=true 可复现实验。scripts/phase4ctl a --profile tools up -d test 运行隔离数据库回归。宿主 Python 环境安装 requirements-phase2.lock 后执行 python -m scripts.phase4a_accept --out evidence/phase4/4a/replay-01。脚本会创建合成数据，并停止和重建本项目 API1。普通停止使用 scripts/phase4ctl a down。确定丢弃该独立环境的数据后才使用 down -v。

[Nginx upstream 官方文档](https://nginx.org/en/docs/http/ngx_http_upstream_module.html#server) · [代理重试指令](https://nginx.org/en/docs/http/ngx_http_proxy_module.html#proxy_next_upstream)


新增迁移启动门槛后，用从 4A 源码快照恢复的全新项目及全新独立卷复验。两个 API 均先记录 Database schema ready: 7b50d24da75e，再绑定 Uvicorn 端口，readiness 返回 200，37 项回归再次通过。该修订源码位于 evidence/phase4/4a/startup-gate-source.zip，原分流与突发快照保持独立。
