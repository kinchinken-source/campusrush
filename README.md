# CampusRush — 高并发校园活动预约系统

**Campus Event Booking · Transactional Consistency · Reliable Messaging**

CampusRush 是一个个人后端工程项目，面向集中报名、热点名额争抢及预约通知场景，实现活动查询、预约、取消、库存一致性保护与可靠异步通知。重点验证并发正确性、缓存优化及故障场景下的消息幂等，而不是仅实现 CRUD。

`Python` · `FastAPI` · `SQLAlchemy` · `PostgreSQL` · `Redis` · `RabbitMQ` · `Celery` · `Nginx` · `Compose`

[系统架构](#系统架构) · [核心设计](#核心工程设计) · [性能与可靠性](#测试与性能) · [启动与验证](#启动和验证)

## 项目亮点一览

| 并发正确性 | 性能优化 | 消息可靠性 |
| --- | --- | --- |
| 千人争抢百席，**零超卖、零重复预约** | Phase 2 **24 组**对照实验；读多场景仅缓存使吞吐 **+34.2%** | Phase 4B **12 项**正常及故障场景验证；**37/37** 集成回归通过 |

指标来自不同历史阶段、固定测试条件；不代表线上容量或端到端高可用。

## 系统架构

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

## 核心工程设计

| 实际问题 | 实现方案 |
| --- | --- |
| 库存竞争与重复预约 | PostgreSQL 原子条件 UPDATE、部分唯一索引和 SAVEPOINT；事务级幂等账本处理重复提交与网络异常重试，保持库存守恒。 |
| 数据库读压力与热点缓存 | Redis + Lua 用户限流，Cache Aside、回源租约、代际失效和 TTL 抖动；验证热点重建与缓存回填边界。 |
| 预约成功但通知未发送 | Transactional Outbox 将预约与事件同事务提交；Relay 结合 RabbitMQ Publisher Confirm 与退避补发，Celery 在通知落库后 ACK，按 event_id 持久去重。 |
| 单 API 实例与故障排查 | Compose/Nginx 双实例负载分发、跨实例幂等；通过 Request-ID、连接池与 PostgreSQL 等待事件定位热点压力。 |

[源码架构](docs/phase4/CAMPUSRUSH_PHASE4_MASTER_ARCHITECTURE.md) · [调用链](docs/phase4/CAMPUSRUSH_PHASE4_SOURCE_CHAINS.md) · [API 文档](docs/api.md)

## API 演示

![本地 Swagger 合成演示截图](docs/screenshots/swagger-demo.png)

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

### Phase 2：缓存控制变量实验

历史 Locust 实验采用 4 种配置（基线、仅缓存、缓存+限流、再使用纯 ASGI 中间件）× 3 种负载（读多、热点争抢、混合）× 2 轮，共 24 组；每组 50 VU、20 秒，相同容器配额、连接池及初始化快照。

| 读多场景（无缓存 → 仅缓存） | 基线 | 仅缓存 |
| --- | ---: | ---: |
| 全请求平均吞吐 | 287.88 req/s | **386.27 req/s（+34.2%）** |
| 全请求 P95（两轮范围） | 310–320 ms | **200–240 ms** |

该对照没有开启限流，不把快速拒绝产生的吞吐计作缓存收益。历史 Phase 3 专项实验中，50 并发冷读及 TTL 到期后的冷读窗口均仅触发一次数据库回源。Phase 2/3 原始压测材料保留于本地项目归档，以上为历史审计摘要，并非本次 README 更新重新压测的结果。

### Phase 4B：一致性及消息可靠性

| 验证方向 | 结果 |
| --- | --- |
| 千人抢百席 | 100 个 201、732 个库存不足 409、168 个数据库 503、零客户端超时；库存守恒、零重复有效预约。 |
| 可靠异步通知 | 12 项正常及故障场景，覆盖事务提交失败、Broker 停机恢复、发布确认后崩溃、消费落库后 ACK 前崩溃；重复投递下通知仍仅一条。 |
| 双实例 | 千次请求 500/500 分发；跨实例幂等、停止/恢复与容器替换验证。停机切换存在短时 502。 |
| 集成回归 | 隔离 PostgreSQL 18.6 / Redis 7.4，37/37 通过。 |
| 通知开销 | 历史 ABBA 对照每组 200 请求、16 并发；开启组通知提交差 P95 为 532.9 ms、206.8 ms，组间波动明显。 |

[脱敏数值证据](docs/release-evidence.json) · [完整 Phase 4 实验口径、失败记录与复现入口](docs/phase4/CAMPUSRUSH_PHASE4_TEST_AND_PERFORMANCE_EVIDENCE.md)

## 适用范围

当前为同宿主双 API 实例的个人工程实践，未验证跨主机 HA；Nginx、PG、Redis、Broker 和宿主仍有共享故障点。热点行锁和连接池仍是容量瓶颈。消息采用至少一次投递与幂等消费，不承诺端到端 exactly-once。历史容器验收使用 Podman。

本仓收录代码、测试与可复算的聚合结果。真实配置、数据库、私人日志和未经许可的外部资料不随发布副本分发。项目未声明开源许可证。 [参考来源与许可审计](docs/reference-audit.md)
