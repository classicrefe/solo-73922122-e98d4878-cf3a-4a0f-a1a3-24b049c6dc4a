# 水运馆双闸蓄水池取水放行 API

两座模型船闸共用一个蓄水池。本服务用 FastAPI 提供补记/取水/核账/更正 API，
SQLite 持久化池容量、初始水量与每一笔流水。

## 1. 业务规则与实现映射

| 需求 | 实现 |
| --- | --- |
| 补记取/回水用整数升**闭区间**，可附操作后实测池量 | `POST /entries/backfill`，`amount_lo/amount_hi`（整数，`amount_hi` 缺省等于 `amount_lo`），`measured_after` 可选 |
| 核账：从初始水量起**同一条变化过程**满足每笔区间和实测，池量始终在 `[0, 容量]` | `app/reconciliation.py` 逐笔做整数闭区间传播；传播后与 `[0, 容量]` 求交，再与实测值求交。区间加法/求交对闭区间是精确的，故最终区间非空当且仅当存在同一条全过程可行轨迹 |
| 全账无解时指出**最早对不上的一笔**，原账照用 | 传播在第一笔失败处立即返回 `conflict.entry_id` 与原因（`level_range`/`measurement`）；补记与更正生效均先试算后写库，失败不改动现账（HTTP 422） |
| 两闸报整数升数，只有**当前可能的最低池量**够用才放行，并同步把确定取水量入账 | `POST /locks/intake`；判定用核账结果的 `current_lo`，不够返回 409 且不写库；够则写入一笔 `kind=intake`、区间退化为单点的取水 |
| 可更正前几轮演示的补记 | 只能更正 `kind=backfill` 的流水；船闸确定取水不可更正。更正走两阶段：`POST /corrections`（pending，不影响现账）→ `POST /corrections/{id}/apply`（按最新账重算，有解才覆盖） |
| 复核期间两闸仍可申请取水 | 取水与更正共用同一把 `threading.RLock`，“读账→核账→写账”原子完成，并发取水不会超卖（见测试 10） |
| 查当前池量范围只用**已生效的账** | `GET /pool` / `GET /ledger` / `GET /reconcile` 只读取 `ledger` 表；pending 更正只存在于 `corrections` 表 |
| 更正生效前要算上**先入账的取水** | apply 时以当前 `ledger` 全量（含期间所有 intake）替换目标笔后重新核账 |

### 核账算法（为什么区间传播就够）

对每笔流水，取水量变化量 `delta` 本身是闭区间：

- 回水 `in [a,b]`：`delta ∈ [a,b]`
- 取水 `out [a,b]`：`delta ∈ [-b,-a]`

已知进入该笔前可行池量为 `[lo, hi]`，转移后为 `[lo+dlo, hi+dhi]`，再与
`[0, capacity]` 求交；若有实测值 `m`，要求 `m` 落在区间内并把区间收敛为
`[m,m]`。闭区间经加法和求交仍为闭区间，不存在“区间非空但无单点轨迹”的情况，
因此无需回溯/DP，线性扫描即可，首次失败点即“最早对不上的一笔”。

## 2. 目录结构

```
app/
  reconciliation.py   # 纯逻辑核账（无 IO，可单测）
  db.py               # SQLite 连接、schema、CRUD（RLock 串行化）
  schemas.py          # Pydantic 请求模型与校验
  service.py          # 业务规则：试算、放行、更正两阶段
  main.py             # FastAPI 路由与统一错误格式
tests/test_api.py     # 11 个端到端测试（TestClient）
Dockerfile
docker-compose.yml
requirements.txt
```

## 3. 启动方式

### Docker Compose（交付方式）

```bash
docker compose up --build
# 打开 http://localhost:8000/docs 即可交互试调
```

SQLite 文件放在命名卷 `waterhall-data`（容器内 `/data/waterhall.db`），
容器重建数据不丢。可用环境变量调整初始配置（仅首次建库生效）：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `POOL_CAPACITY` | 1000 | 池容量（整数升） |
| `INITIAL_LEVEL` | 600 | 初始水量（整数升） |
| `DB_PATH` | /data/waterhall.db | SQLite 文件路径 |

### 本地直接运行（无 Docker 时）

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
DB_PATH=./data/demo.db uvicorn app.main:app --reload --port 8000
```

演示重置（清空流水与更正单、重设容量/初始水量）：

```bash
curl -X POST localhost:8000/admin/reset -H 'Content-Type: application/json' \
  -d '{"capacity":1000,"initial_level":600}'
```

## 4. API 一览

| 方法 路径 | 说明 |
| --- | --- |
| `GET /pool` | 当前池量可行区间 `current_lo/current_hi`（只用生效账） |
| `GET /ledger` | 生效流水及每笔之后的可行区间 |
| `GET /reconcile` | 完整核账报告：逐笔传播步骤与冲突 |
| `POST /entries/backfill` | 补记取/回水（闭区间 + 可选实测） |
| `POST /locks/intake` | 船闸取水申请（body：`lock_id` 1或2，`amount` 正整数） |
| `POST /corrections?entry_id=N` | 提交更正（pending，返回预检结果） |
| `POST /corrections/{id}/apply` | 更正生效（重算含期间取水，无解则 422 原账照用） |
| `POST /corrections/{id}/cancel` | 撤销 pending 更正 |
| `GET /corrections?status=pending` | 更正单列表 |
| `POST /admin/reset` | 演示重置 |

错误统一为 `{"error": {"code", "message", ...}}`：
`422 ledger_infeasible`（含 `conflict` 最早冲突笔）、
`409 insufficient_water`（含 `shortfall`）、
`422 correction_target_invalid`、`404 *_not_found` 等。

## 5. /docs 手工演示脚本

1. `POST /admin/reset` → `{"capacity":1000,"initial_level":600}`
2. `POST /entries/backfill` → 回水 `[100,200]`，池量变 `[700,800]`
3. 再补一笔取水 `[50,80]` → `[620,750]`
4. 补一笔零变化带实测 `{"direction":"in","amount_lo":0,"measured_after":700}` → 收敛到 700
5. 补取水 900 → 422，提示最早冲突为该笔（700−900<0），`GET /ledger` 确认原账未动
6. `POST /locks/intake` 1 闸 500 → 放行；2 闸 201 → 409（最低只剩 200）；2 闸 200 → 放行至 0
7. 重置后演示更正：补回水 `[100,200]` → 1 闸取水 200 → 对第 1 笔提交更正回水 `[300,400]`
   → apply，返回区间 `[700,800]`（已算上先入账的 200 取水）
8. 再提交回水 401 的更正 → 预检失败（首笔后 1001 超容量），apply 返回 422，原账照用

## 6. 自测

```bash
.venv/bin/python -m pytest tests/ -q
# 11 passed
```

覆盖：区间传播、实测收敛/冲突、零界与容量越界、两闸放行与拒绝、
最低池量规则（不确定性下）、更正两阶段、更正计入期间取水、
目标合法性、最早冲突定位、8 并发取水不超卖、参数校验。

## 7. 已知限制 / 未完成项

- 本沙箱环境未安装 Docker，`docker compose up --build` 未实机执行；
  compose/Dockerfile 已通过 YAML 与语法静态校验，逻辑等价的本地
  uvicorn + SQLite 流程已完整实测。
- 测试遗留的本地 uvicorn 进程因环境 seccomp 策略（同 uid kill 返回
  EPERM）无法由我回收，仅监听 127.0.0.1:8000，无外部暴露。
- 单进程 + 内存锁模型；如需多进程/多机部署，应换用数据库事务或外部分布式锁。
- 没有鉴权层，`/admin/reset` 等接口假定运行在可信内网。
