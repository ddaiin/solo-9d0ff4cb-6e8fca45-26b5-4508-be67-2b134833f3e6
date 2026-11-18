# Dependency Alert API

值班工程师面对一串服务故障告警时，需要先处理真正的**上游根因故障**，同时保留尚未恢复的
下游告警但予以抑制。本服务用 **FastAPI + SQLite（WAL）** 实现：

- 整版提交服务依赖图（`A` 依赖 `B`，则 `B` 是 `A` 的上游）；
- 带**每服务递增正整数序号**上报故障 / 恢复，支持幂等重试、冲突拒绝、迟到不回退；
- 查询时动态计算**需处理故障**与**被抑制故障**及其上游根因；
- 替换依赖图时按服务名保留状态，恢复后下游自动重新归类，无需重报；
- **多环境隔离**：每个环境有独立依赖图、服务状态与事件历史，同名服务和相同序号互不相干；
- 所有写操作走序列化事务，并发上报 / 换版 / 查询不会混合不同已提交状态。

## 运行

### Docker Compose（推荐）

```bash
# 可选：给“创建环境”加上管理口令（生产/共享部署建议设置）
ALERT_ADMIN_TOKEN=change-me docker compose up --build

# API:   http://localhost:8000
# 文档:  http://localhost:8000/docs   （Swagger UI，可直接操作）
# 健康:  http://localhost:8000/health
```

SQLite 数据文件保存在命名卷 `alert-data`（容器内 `/data/alerts.db`）。
不设置 `ALERT_ADMIN_TOKEN` 时，创建环境接口无需口令，便于本地和 `/docs` 演示；
访问凭据本身仍然只在创建时返回一次。

### 本地直接运行

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
ALERT_DB_PATH=./data/alerts.db uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 环境隔离与访问凭据

```bash
# 1. 创建环境，响应中的 token 只出现这一次
curl -X POST http://localhost:8000/environments \
  -H 'Content-Type: application/json' \
  -d '{"name": "prod-eu"}'
# => {"id":"env_...","name":"prod-eu","created_at":"...","token":"env_..."}

# 2. 之后所有调用带上凭据
TOKEN=env_...
curl -X POST http://localhost:8000/graph \
  -H "X-Environment-Token: $TOKEN" -H 'Content-Type: application/json' \
  -d '{"services":[{"name":"A","dependencies":["B"]},{"name":"B","dependencies":[]}]}'
```

- 凭据通过 `X-Environment-Token: <token>` 传递；也接受
  `Authorization: Bearer <token>`。
- 服务端只保存 token 的 SHA-256 摘要，不保存明文；进程 / 容器重启后凭据仍然有效。
- **不带凭据**的调用作用于 `default` 环境，旧版客户端无需修改即可继续工作。
- **错误 / 任意伪造凭据**一律返回 `401 invalid_credentials`，绝不回退到默认环境或其他
  环境。格式错误的 `Authorization` 头同样按错误凭据处理。
- `POST /admin/reset` 只清空调用方所属环境，环境本身和凭据保留。
- 在 `/docs` 中点击 **Authorize**，填入某个 token，即可让整个 Swagger UI 以该环境操作；
  清空后即为默认环境。

### 旧数据库升级

启动时自动迁移：旧版五张表（`graph_meta`、`nodes`、`edges`、`service_state`、`events`）
会以单事务整体重建，所有历史行归入 `default` 环境，修订号、状态、序号、事件 id 均原样
保留。迁移失败会整体回滚，旧库保持可读；可用 `PRAGMA user_version = 2` 判断是否已完成迁移。
若数据库里同时存在新旧两种表结构，服务会拒绝启动而不是猜测如何合并。

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/environments` | 创建环境，返回只显示一次的 `token`（可用 `ALERT_ADMIN_TOKEN` 保护） |
| `GET` | `/environments/me` | 查看当前凭据所属环境 |
| `POST` | `/graph` | 整版替换当前环境依赖图。校验失败（环路 / 未知引用 / 重名 / 重边 / 自依赖）返回 `422` 并**保留旧版** |
| `GET` | `/graph` | 读取当前环境的已提交图（含本环境内部修订号 `revision`） |
| `POST` | `/reports` | 上报故障 / 恢复 |
| `GET` | `/alerts` | 查询当前环境告警分类（需处理 / 被抑制 / 根因 / 路径） |
| `POST` | `/admin/reset` | 清空**当前环境**的图、状态与事件（测试 / 运维辅助） |
| `GET` | `/health` | 健康检查 |

除 `/environments`、`/health` 外，所有接口都接受可选的环境凭据。

### 提交依赖图

```json
POST /graph
{
  "version": "v1",
  "services": [
    {"name": "A", "dependencies": ["B", "C"]},
    {"name": "B", "dependencies": ["D"]},
    {"name": "C", "dependencies": ["D"]},
    {"name": "D", "dependencies": []}
  ]
}
```

`dependencies` 中列出的是**上游**服务；所有被引用服务必须在同一次提交中出现，
整图必须是 DAG（Kahn 算法检环）。每次成功提交 `revision` 递增；修订号按环境各自维护，
不同环境可以同时处于 `revision = 1`。

### 上报故障 / 恢复

```json
POST /reports
{"service": "B", "seq": 7, "status": "fault"}
```

序号 `seq` 为**每个环境内每个服务各自维护的严格递增正整数**，规则：

| 情况 | 结果 |
| --- | --- |
| `seq > last_seq` | 应用新状态 |
| `seq == last_seq` 且内容相同 | 幂等重试，`applied=false, duplicate=true`，状态不变 |
| `seq == last_seq` 但内容不同（fault/recover 互斥） | `409 conflict`，状态不变 |
| `seq < last_seq`（迟到上报） | `409 conflict`，**绝不回退状态** |
| 服务不在当前环境中 | `404 unknown_service` |
| `seq <= 0` | `422`（请求体校验） |

序号允许有空洞（如 1 之后直接 3）。每次上报（含被拒绝的）都写入本环境 `events` 审计表。

### 查询告警

```json
GET /alerts
{
  "environment_id": "env_...",
  "environment_name": "prod-eu",
  "graph_revision": 1,
  "graph_version": "v1",
  "services": ["A", "B", "C", "D"],
  "actionable_faults": [{"service": "D", "last_seq": 1}],
  "suppressed_faults": [
    {
      "service": "B",
      "last_seq": 1,
      "root_causes": ["D"],
      "paths": [["B", "D"]]
    }
  ],
  "down_services": ["B", "D"],
  "unreported_services": ["C"],
  "healthy_services": []
}
```

## 抑制规则（核心语义）

1. 只有当前仍处于故障（down）状态的服务才会出现在 `actionable_faults` 或
   `suppressed_faults` 中，两类互斥且并集恰为全部 down 服务。
2. **根因**：故障且没有任何故障上游的服务。根因永远是需处理故障。
3. 一个非根因故障被抑制，当且仅当存在一条到达某根因的依赖路径，且**路径上每个节点都
   处于故障中**。
4. 健康节点或**从未上报**的节点会截断路径：其下游即使故障也不能经由该路径被抑制；
   若所有路径都被截断，该故障仍归入需处理。
5. 分类是查询时根据当前图 + 当前状态**动态计算**的。服务恢复、依赖图换版后立即重新
   归类，不需要下游重新上报。

以上规则在环境内计算，环境之间完全不共享节点、边、状态或事件。

## 换版与状态保留

- 服务状态（up/down、最后序号）独立于图存储，按 `(环境, 服务名)` 为主键。换版后同环境内
  同名服务的状态与序号历史原样保留；被移除服务的状态行不删除但不会出现在查询中，
  将来重新加入时恢复可见。
- 新图中首次出现的服务归入 `unreported_services`。

## 并发与一致性

- SQLite 开启 WAL；每个写事务以 `BEGIN IMMEDIATE` 开始，写者全局串行化，遇
  `SQLITE_BUSY` 短时重试。
- `environment_id` 出现在所有主键和查询条件中：换图只删除本环境的节点 / 边，上报只
  读写本环境的 `(服务, 序号)`，重置只清本环境行。一个环境的事务失败不会留下影响
  其他环境的数据。
- 读事务持有单一已提交快照，因此换版与查询并发时，每次 `/alerts` 看到的节点集、边与
  修订号必然属于同一环境、同一个已提交版本，不会出现混合状态。
- 迁移、换图、上报都在单个事务内完成；中途失败整体回滚。
- 每个请求使用独立的线程级连接，请求结束即关闭。

## 测试

### 端到端自测（需运行中的服务）

```bash
python tests/selftest.py                      # 默认 http://127.0.0.1:8000
BASE_URL=http://localhost:8000 python tests/selftest.py
# 容器内：docker compose exec alert-api python tests/selftest.py
```

覆盖：图校验与原子替换、序号幂等 / 冲突 / 迟到语义、全故障路径抑制与健康 / 未上报截断、
恢复即时重分类、换版状态保留、同序号并发重试、多序号乱序竞争、并发换版、换版与查询交错，
以及环境创建与凭据、同名服务 / 同序号跨环境隔离、错误凭据 401、默认环境兼容、
重置隔离、跨环境并发快照一致性（共 87 项断言）。

### 迁移 / 事务 / 重启测试（无需服务）

```bash
PYTHONPATH=.:.pylibs python -m unittest discover -s tests -p 'test_*.py' -v
```

覆盖：旧库整体迁移到 `default` 且数据逐项保真、重复启动幂等、迁移中途失败整体回滚、
换图失败保留旧版、上报中途写失败不留下状态 / 事件、跨环境写失败不串台、凭据重启后有效
且不存明文。

## 目录结构

```
app/
  main.py            FastAPI 路由、异常映射与 OpenAPI
  database.py        SQLite 连接、schema、旧库迁移、事务管理
  environments.py    环境注册、凭据签发与校验
  auth.py            从请求头解析调用环境
  graph_service.py   图校验、整版替换、告警分类（按环境）
  report_service.py  上报序号语义（按环境）
  schemas.py         Pydantic 模型
  errors.py          领域错误
tests/selftest.py    端到端自测（标准库）
tests/test_migration.py  迁移 / 原子性 / 重启的进程内测试
Dockerfile, docker-compose.yml, requirements.txt
```
