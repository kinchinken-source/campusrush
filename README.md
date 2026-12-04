# CampusRush

高并发校园活动预约后端。FastAPI + PostgreSQL 管理活动、预约、取消与库存，Redis 提供缓存和用户限流，Phase 4 的 Nginx 分发请求。4B 可在预约事务内写 Outbox，由 RabbitMQ 和 Celery 异步生成站内通知。 [源码架构](docs/phase4/CAMPUSRUSH_PHASE4_MASTER_ARCHITECTURE.md)

```mermaid
flowchart LR
  Client["Swagger UI / API 客户端"] --> Edge["Nginx"]
  Edge --> A["FastAPI 实例 A"]
  Edge --> B["FastAPI 实例 B"]
  A --> Cache["Redis · 缓存和限流"]
  B --> Cache
  A --> PG[("PostgreSQL · 库存 / 幂等 / Outbox")]
  B --> PG
  PG --> Relay["Outbox Relay"]
  Relay --> Broker["RabbitMQ"]
  Broker --> Worker["Celery Worker"]
  Worker --> PG
```

- 条件更新扣减库存，预约、库存、请求幂等账本与 Outbox 属于同一 PostgreSQL 事务。
- Relay 只在收到 Broker 确认后标记已发布。至少一次投递下，消费者按 event ID 做持久去重。
- 默认验收路径使用回环端口和独立的 Compose 项目。4A 双 API，4B 增加通知。限流与库存一致性分别验证。

[本地 Swagger 合成演示截图](docs/screenshots/swagger-demo.png) · [API](docs/api.md) · [调用链](docs/phase4/CAMPUSRUSH_PHASE4_SOURCE_CHAINS.md)

## 启动和验证

安装 Python 3.12 和 Docker Compose，或 rootless Podman 与 podman-compose。历史容器验收使用 Podman。第一次启动先生成本地随机配置。

```bash
python3.12 scripts/init_env.py
# Podman 用户设置 P4_ENGINE=podman 和 P4_COMPOSE_PROVIDER=podman-compose
scripts/phase4ctl b up --build -d
curl --noproxy '*' -f http://127.0.0.1:32080/api/v1/health/ready
scripts/phase4ctl b exec -T api1 python -m scripts.seed
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements-phase2.lock
.venv/bin/python -m scripts.demo --host http://127.0.0.1:32080
scripts/phase4ctl b --profile tools up -d test
scripts/phase4ctl b logs test
```

本机 Swagger 位于 `http://127.0.0.1:32080/docs`。用于 pytest 的 PostgreSQL 库须为独立的 `campusrush_test`。测试会清理这个测试库。停止命令为 `scripts/phase4ctl b down`。

## 测试与性能

发布副本在隔离 PostgreSQL 18.6 和 Redis 7.4 上复验 37 项测试。历史 Phase 4B 的 1,000 请求、100 名额的突发实验收到 100 个 201、732 个 409 和 168 个 503，库存守恒、没有重复有效预约。历史通知 ABBA 对照每组 200 请求、16 并发。开启的两组端到端通知写库 P95 分别为 532.9 ms 和 206.8 ms，组间有波动。 [脱敏数值证据](docs/release-evidence.json) · [历史实验口径](docs/phase4/CAMPUSRUSH_PHASE4_TEST_AND_PERFORMANCE_EVIDENCE.md)

本仓收录代码、测试与可复算的聚合结果。真实配置、数据库、私人日志和未经许可的外部资料不随发布副本分发。项目未声明开源许可证。 [参考来源与许可审计](docs/reference-audit.md)
