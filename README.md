# 运单箱号迁移服务

把旧库里"逗号分隔字符串"形式的运单箱号，迁移成 SQLite 明细表，并通过 FastAPI 同时对外提供：

- **旧端**：整单读取 / 凭修订号整单换箱（乐观锁，过期提交退回并保留当前箱号）
- **扫描端**：逐箱增删
- **回填管理端**：分批把旧库运单物化为明细行，支持暂停、重启续跑、与在线改箱交错

## 目录

```
app/                  FastAPI 应用
  config.py           环境变量配置
  database.py         SQLite 连接、建表、旧库只读 ATTACH
  models.py           Pydantic 报文模型
  services.py         运单读视图、整单换箱、逐箱增删、物化
  backfill.py         分批回填与后台回填线程
  main.py             路由与应用工厂
scripts/
  seed_legacy.py      生成旧库样例（已存在则不动）
  entrypoint.sh       容器入口：先播种旧库再启动服务
  smoke_test.py       端到端自测脚本（回填×改箱交错、过期提交、重启续跑）
tests/                pytest 用例
data/                 SQLite 数据目录（compose 挂载卷）
Dockerfile / docker-compose.yml
```

## 一键启动（Docker Compose）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000/docs
```

首次启动会在 `./data/legacy.db` 播种旧库样例（10 张运单，含空箱串、重复箱号等边界数据），
新库 `./data/boxes.db` 自动建表。停止后再启动，回填进度从 `backfill_state` 表恢复。

## 本地直接运行（无 Docker 时）

```bash
export PYTHONPATH=.pydeps
python3 scripts/seed_legacy.py
python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 演示流程（/docs 或 curl）

1. 先看旧端读到的旧库数据（此时以旧字符串为准，`backfilled=false`）：
   `GET /api/legacy/waybills/WB0001`
2. 跑一批回填：`POST /api/admin/backfill/run?batch_size=3`，查看进度 `GET /api/admin/backfill/status`
3. 对**还没回填**的运单先在扫描端删一个箱（触发即时物化），再继续回填，确认被删箱号不会被写回
4. 旧端整单换箱：先 `GET` 拿 `revision`，`PUT` 时带上 `expected_revision`；
   期间若扫描端改过箱子，修订号变大，旧提交收到 `409` 且当前箱号原样保留，重新读最新修订号再提交即可
5. 后台自动回填的启停（compose 默认 `BACKFILL_WAYBILL_DELAY=2`，单批约 6 秒，便于观察）：
   - `POST /api/admin/backfill/start` 启动，`status` 里 `background_state=running`
   - 看到 `processing` 变 3（批次已认领、明细还在写）时 `POST /api/admin/backfill/stop`：
     接口最多等 5 秒，批次没收尾完就答复 `{"stopped": false, "state": "stopping"}`，
     `status` 同步显示 `background_state=stopping`；已认领的这批会写完，余下运单留待续跑
   - `stopping` 期间 `POST /start` 被拒（`409`）；扫描改箱、手动 `/run` 照常可用
   - 线程收尾完自动落 `stopped`，此时再 `start` 正常启动；上一轮未返回的停止请求不会影响新一轮

## 自测

```bash
PYTHONPATH=.pydeps python3 -m pytest tests/ -v
PYTHONPATH=.pydeps python3 scripts/smoke_test.py
```

## 设计与一致性说明

- **物化是唯一的迁移动作**：回填批次和在线接口走同一个 `materialize_locked()`。新库已有该运单时，
  回填只补登状态、绝不重写明细，因此"回填把已移除箱号写回来"不可能发生。
- **同一修订、同一组箱号**：两端共用同一个读视图，物化前读旧库字符串拆分结果，物化后读明细表；
  任何成功写操作（整单换箱 / 增箱 / 删箱）都让 `revision + 1`；幂等增删不推进修订号。
- **过期提交**：旧端 `PUT` 在事务内比对修订号，不一致直接回滚并返回 `409 + 当前修订号 + 当前箱号`；
  若该运单尚未物化，连物化动作也随事务一起回滚，不留副作用。
- **重启续跑**：回填状态落盘；启动时把残留 `processing` 回收为 `pending`，物化本身幂等可重试。
- **后台启停状态机**：`stopped → running → stopping → stopped`。每轮 `start` 生成一个代次与专属
  停止事件，`stop` 只作用于自己那一代——新一轮启动不会抹掉旧线程的停止信号，旧一代迟返回的
  停止请求也改不动新一轮状态，因此任何时刻只有一轮后台线程。`stop` 受理后已认领批次继续收尾、
  余下 `pending` 不再认领；最多等 `BACKFILL_STOP_TIMEOUT`（默认 5）秒，未停稳答复
  `stopping` 并拒绝 `start`（409），线程收尾完自动落 `stopped`。
- **存储**：WAL 模式、写操作串行化（进程内写锁 + `BEGIN IMMEDIATE`），旧库以只读 URI 方式 ATTACH，
  对旧库的 INSERT/UPDATE/DELETE/DDL 实测均被 SQLite 拒绝。

## 实测记录（本仓库交付前）

- `pytest tests/`：24/24 通过。其中 `tests/test_backfill_control.py` 8 个用例专测启停生命周期：
  停止超时显示 `stopping` 且 `start` 被拒（409）、只收尾已认领批次、收尾期间扫描改箱与手动回填照常、
  旧停止请求不影响新一轮、反复启停任意时刻至多一轮线程。
- `scripts/smoke_test.py`：32/32 通过，端到端覆盖 A 回填 / B 回填×改箱交错 / C 过期提交 /
  D 重启续跑 / E 后台线程并发 / F 启停接口生命周期。
- 真实 uvicorn 进程走 HTTP 验证（与 compose 相同环境变量 `BACKFILL_WAYBILL_DELAY=2`）：
  批次认领中（`processing=3`）调 `stop` → 等满 5 秒答复 `stopping`，`status` 同步显示
  `background_state=stopping`；`start` 返回 409；收尾期间扫描加箱、手动 `/run` 均 200；
  约 1 秒后自动落 `stopped`；再 `start` 正常，最终 10/10 完成、自动停稳，
  收尾期间加的箱号保留；`/docs` 与 `/openapi.json`（14 条路径，`start` 已登记 409 响应）。
- 重启实测：置 `processing` 模拟崩溃 → 重启后自动回收为 `pending` → 续跑批次对已存在明细走 skip 分支（`materialized=0, skipped=1`），在线改动全部保留。
- 并发压力：7 线程（4 扫描端 + 2 旧端 + 1 回填）共数百次写，0 错误、0 死锁、无重复箱号、修订号与视图一致。

## 已知余项

- 写锁与后台线程代次隔离都是**单进程内**机制；若未来要多副本部署，需改用单写节点或引入外部锁/队列
  （当前 compose 单实例足够）。
- 回填状态只跟踪旧库运单；旧库在服务运行期间新增运单时，下次调用任意回填接口会自动补登 pending（`seed_pending` 每次先跑）。
- `BACKFILL_WAYBILL_DELAY` 是演示/自测钩子（模拟单张物化耗时），生产环境应保持 `0`。
- 未接入认证鉴权，管理端接口默认仅在内网演示使用，上生产需补网关/鉴权。
- 本环境无 docker 二进制，compose 配置已按标准语法编写并做 YAML 校验，未在本机实际 `docker compose up`；
  本地以相同环境变量的 uvicorn 进程等价实测通过（含 /docs 与全部启停路径）。

