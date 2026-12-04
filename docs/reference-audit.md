# 参考仓库与许可证审计

审计日期：2026-11-16（Asia/Shanghai）。通过 GitHub API 固定 HEAD 提交、读取文件树、下载相关实现；`evidence/reference-audit.json` 保存提交、许可元数据、已读文件路径和 SHA256。未将第三方源码或 README 复制进本项目，业务模型和逻辑独立实现。

| 仓库与固定提交 | 许可证检查 | 具体审计与采纳 |
|---|---|---|
| [FastAPI full stack template](https://github.com/fastapi/full-stack-fastapi-template/tree/77e550a73bb49dd2967622c5ed11bf7a49603c93) `77e550a` | 根目录 LICENSE 为 MIT | 查看 compose.yml、backend/app/core/config.py、security.py。借鉴设置集中管理、Bearer JWT/口令哈希、DB 健康检查的工程组织；本项目使用 SQLAlchemy 2 AsyncSession，自行实现预约模型 |
| [concurrent ticket booking](https://github.com/guselvaraanni/fastapi-concurrent-ticket-booking-system/tree/5e3be190e6b185c17da311c96f84190da66ac414) `5e3be19` | API license=null；当前完整文件树未找到 LICENSE/COPYING | 查看 app/services/booking_mgr.py、models/booking.py、routes/bookings.py、tests/test_booking.py。参考真实 PostgreSQL 行锁与并发冲突测试思路；本项目改为容量条件扣减、保留取消状态、DB 幂等账本。未复制代码或素材 |
| [TicketCore](https://github.com/VladyslavSeliukov/TicketCore/tree/45e8318dbecc7ff15db187b228c0fb9f95eb1bc1) `45e8318` | API license=null；当前完整文件树未找到 LICENSE/COPYING | 查看 src/services/ticket.py、idempotency.py、worker.py、tests/stress/test_concurrency.py 及配置。借鉴把库存/幂等/worker 故障窗口拆开检验的审计思路；其 Redis Gatekeeper、Redis 幂等锁和 ARQ 实现未采用。本项目将最终库存与幂等都放入 PG 事务。未复制代码或素材 |
| [testdrivenio fastapi-celery](https://github.com/testdrivenio/fastapi-celery/tree/191ff138701777838c363772253f73a276c16d68) `191ff13` | 根目录 LICENSE 为 MIT | 查看 project/worker.py 和 docker-compose.yml。确认独立 worker 与 Redis broker 的最小组织方式；第一阶段未实现 Celery，后续需自行加入 Outbox、幂等和失败记录 |

“未发现许可证”只描述这次固定版本的检查结果，不推断作者授权范围。此类仓库没有作为可复制模板使用。所有性能和功能成果均以本项目的原始证据为依据，没有引用其 README 中的吞吐或测试数字。

原生 PostgreSQL 后备来自 `embedded-postgres==18.6.3` wheel，作为开发依赖使用；运行的是其提供的 PostgreSQL 18.6 服务器进程。生产容器配置使用官方 PostgreSQL 镜像，不依赖这个后备包。
