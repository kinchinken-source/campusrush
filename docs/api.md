# API 协议

前缀 `/api/v1`。JSON 请求与响应；时间含时区，预约响应统一 UTC。注册和登录只接受小写字母、数字、下划线用户名（3–64 字符），口令 12–128 字符。登录得到 JWT 后传 `Authorization: Bearer <token>`；不提供刷新或主动注销接口，令牌默认 60 分钟有效。

| 方法与路径 | 权限 | 行为 |
|---|---|---|
| POST `/auth/register` | 公开 | 新建普通用户，201；不接受指定 role |
| POST `/auth/token` | 公开 | JSON username/password，返回 access_token |
| GET `/users/me` | 登录 | 返回当前用户与数据库角色 |
| POST `/events` | 管理员 | 新建活动以及 1–100 个未来时段，201 |
| GET `/events?limit=20&offset=0` | 公开 | 活动列表，单页最多 100 |
| GET `/events/{id}` | 公开 | 活动元信息 |
| GET `/events/{id}/slots` | 公开 | 时段和数据库剩余名额；读取后可能立即变化 |
| POST `/reservations` | 登录 | body `{"slot_id":"UUID"}`，需要 Idempotency-Key，成功 201 |
| GET `/reservations?limit=20&offset=0` | 登录 | 本人的预约，包含取消历史 |
| POST `/reservations/{id}/cancel` | 本人 | 空 body，需要 Idempotency-Key，成功或已经取消均 200 |
| GET `/health/live` | 公开 | 进程存活 |
| GET `/health/ready` | 公开 | 数据库可查询；不等于所有业务依赖已上线 |

创建活动例子：

```json
{
  "title": "校园技术分享",
  "description": "后端工程实践",
  "slots": [{
    "starts_at": "2027-01-01T10:00:00+08:00",
    "ends_at": "2027-01-01T11:00:00+08:00",
    "capacity": 100
  }]
}
```

预约响应包含 `id/user_id/slot_id/status/created_at/cancelled_at`。写请求响应头 `Idempotency-Replayed: true|false` 表示是否重放；所有响应带服务端生成的 `X-Request-ID`。

错误统一形状：

```json
{"error":{"code":"SLOT_FULL","message":"No places remain"}}
```

| HTTP | code | 客户端处理 |
|---|---|---|
| 401 | UNAUTHENTICATED / INVALID_CREDENTIALS | 获取合法令牌或检查账号 |
| 403 | FORBIDDEN | 当前数据库角色没有管理员权限 |
| 404 | EVENT_NOT_FOUND / SLOT_NOT_FOUND / RESERVATION_NOT_FOUND | 检查资源或所有权 |
| 409 | USERNAME_TAKEN | 更换用户名 |
| 409 | SLOT_FULL | 预期业务拒绝；主动再次报名需要新 Key |
| 409 | SLOT_CLOSED | 时段已开始，停止报名 |
| 409 | DUPLICATE_RESERVATION | 已有有效预约，不再占名额 |
| 409 | IDEMPOTENCY_CONFLICT | 同 Key 的动作或参数不同，不能覆盖原请求 |
| 422 | VALIDATION_ERROR / INVALID_SLOT_TIME | 修正输入；错误不回显口令和 body |
| 503 | DATABASE_UNAVAILABLE | Retry-After: 1；用原 Key 重试，结果可能已提交 |
| 500 | INTERNAL_ERROR | 系统异常，保留 Request-ID 供排查 |

SQLAlchemy 数据库异常统一返回 503，具体错误类别写入服务日志；当前对未知数据库异常没有细分 500/503，属于后续可完善项。不要把 409 当成系统故障，也不要在所有错误上无界自动重试。

Swagger 位于 `/docs`。`openapi.json` 是本轮运行中的 API 导出，不是手写的接口假数据。

## 第二阶段新增

管理员 `PATCH /api/v1/events/{id}` 接受title/description的非空更新，成功提交后失效元信息缓存；不修改时段容量。`GET /api/v1/ops/metrics` 仅管理员可访问，含当前PID/SQL与缓存计数、连接池状态及Redis缓存聚合指标。

启用限流时，POST /reservations 可能返回429 RATE_LIMITED（Retry-After整数秒），其请求尚未进入数据库，原Idempotency-Key可在等待后重试。Redis不可用且准入开启返回503 RATE_LIMIT_UNAVAILABLE；缓存回源保护等候超时返回503 CACHE_BUSY。取消接口不受预约准入限制。完整新接口schema另存为openapi-phase2.json，原openapi.json保留第一阶段快照。
