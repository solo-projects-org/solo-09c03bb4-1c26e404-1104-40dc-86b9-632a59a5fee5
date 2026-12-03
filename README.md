# 多站巡测变暗机会 + 单站校时质控 API（FastAPI + SQLite + Docker Compose）

同一颗星被多个台站巡测时，要估算短暂变暗的发生率，首先要确定：**在分析员指定的起点范围内，哪些整数毫秒时刻开始的、指定时长的变暗，能被至少 K 个不同台站各自无缝完整记录**。本服务按「场次 × 台站」报送有效曝光时段，合并同站相接/重叠曝光，用事件扫描（不逐毫秒试算）返回合格起点的连续整数区间与总毫秒数；支持整份更正本站曝光、版本固定复查，以及 Docker Compose 一键启动。

在此之上，服务还提供**单站校时质控**：质控员按「场次 × 台站」分批补报/更正/撤回校时点，服务在线性钟模型 `UTC = a×本地时刻 + b`（`|a−1| ≤ 500 ppm`）下检验整批可行性（不可行则整批退回、保留原结果），并逐覆盖段给出**校正起点**与**时长**各自可达到的上下界（可小数），按调用方给的宽度上限判定该巡测时段的计时是否够准、能否用于短暂变暗分析。

- 框架：FastAPI 0.165 + Pydantic v2 + Uvicorn
- 存储：SQLite（WAL，标准库 `sqlite3`，无 ORM 依赖）
- 曝光/分析的时刻与时长为**整数毫秒**；校时质控的界限**可以是小数**（内部用分数精确计算）

---

## 1. 语义约定（曝光与分析，实现与测试均以此为准）

1. **曝光区间与变暗区间都是半开区间 `[start_ms, end_ms)`：含首不含尾。**
   曝光可用 `start_ms + duration_ms` 或直接给 `end_ms` 表示。
2. **分析员指定的起点范围是闭区间 `[start_from_ms, start_to_ms]`**，两端的整数毫秒都是候选起点。
3. 一次变暗为 `[x, x + duration_ms)`，`duration_ms > 0`。它可以结束在查询起点范围之外——查询范围只约束起点 `x`，不截断变暗末端。
4. 对同一台站，**相接（`[a,b)` 与 `[b,c)`）或重叠的曝光合并为一条无缝覆盖段**；不同台站之间**不能接力**：每个计入的台站都必须由自己的某一条合并覆盖段完整包含整个变暗。
5. 设某站合并覆盖段为 `[c, e)`，变暗时长为 `D`，则该站能完整记录的起点满足
   `c ≤ x` 且 `x + D ≤ e`，即闭整数窗口 `x ∈ [c, e - D]`；再与查询闭区间取交：
   `[max(L, c), min(R, e - D)]`（为空则无贡献）。
6. 把所有台站的起点窗口做端点差分扫描，得到「覆盖台站数 ≥ `min_stations`」的极大连续整数游程。输出区间 `[start_ms, end_ms]` 是**合格起点整数的闭区间**（与分析员起点闭区间同约定），`length_ms = end_ms - start_ms + 1`；`total_ms = Σ length_ms`，即合格起点的格点总数（每个整数起点占 1 ms 格点）。响应同时给出 `exclusive_end_ms = end_ms + 1`（半开跨度端）与 `candidate_start_count = R - L + 1`，方便直接估算发生率（合格机会毫秒数 / 候选毫秒数）。

---

## 2. 单站校时质控（语义约定）

1. **校时点**：每个点有 `point_id`（编号）、`local_ms`（本地毫秒读数）、
   `utc_lo_ms`/`utc_hi_ms`（参考 UTC 毫秒**闭区间**）。含义：本地钟读到
   `local_ms` 时，真实 UTC 时刻落在 `[utc_lo_ms, utc_hi_ms]` 内。
2. **钟模型**：同一场次内该站共享 `UTC = a × 本地时刻 + b`，且
   `|a − 1| ≤ 500 ppm`（`a ∈ [0.9995, 1.0005]`）。**本站覆盖段仍用本地时刻**
   存储与匹配，校时只负责把本地界限换算成 UTC 界限。
3. **分批报送**：`POST .../clock-calibration/batches`，body 含 `upsert`
   （按 `point_id` 补报/更正）与 `withdraw`（按编号撤回）两个列表，整批原子生效：
   - 先把批次应用到本站**当前生效**校时点集上，再检验结果集：若**没有任何一组
     `(a, b)` 能满足全部校时点**，整批退回（HTTP 422，`CALIBRATION_INFEASIBLE`），
     **保留原结果**，不产生新版本；
   - 撤回不存在的编号 → HTTP 404，同样不动原结果；
   - 载荷非法（空批、`utc_lo_ms > utc_hi_ms`、批内编号重复、同一编号既报又撤等）
     → HTTP 422，根本不触碰数据库。
4. **质控查询**：`GET/POST .../timing-qc` 从**同一已提交状态**（单个读事务内）
   读取校时点与**本站合并后的连续覆盖**（物化 `coverage`，不回读曝光明细），
   逐段给出：
   - `corrected_start_ms`：校正起点 `a·c + b` 在可行参数集上可达到的 `[lo, hi]`；
   - `duration_ms`：段时长 `(a·e + b) − (a·c + b) = a·(e−c)` 的 `[lo, hi]`——
     **两端用同一组 `(a, b)`**（`b` 抵消，即 `a_lo·L` 与 `a_hi·L`，绝不混用不同
     参数集的端点）；
   - 界限**可以是小数**：内部用 `Fraction` 精确计算，仅在 JSON 输出时转浮点。
5. **可用判定**：每段对每组门槛 `(max_start_width_ms, max_duration_width_ms)`
   给出 `usable`——**两项区间宽度都不超过上限**才为 `true`；本站**无校时点**
   则整体标为 `uncalibrated`（界限为 `null`，`usable` 全 `false`）。
6. **换门槛复查不重读**：`POST .../timing-qc` 一次可携带多组门槛（≤50），
   服务只读一次已提交状态、算一次界限，所有门槛在内存中评估；响应里也带着
   原始界限，调用方可自行再做其他门槛的离线复查。
7. **版本一致性**：校时批次与曝光更正**共用同一场次 `data_version` 台账**；
   每次提交把整场当前覆盖与校时点一起快照（`coverage_snapshot` +
   `calibration_snapshot`）。`timing-qc` 与分析接口一样支持 `version=N` 固定到
   某个已提交版本复查；更正曝光或撤回校时点后，默认查询即按新的生效数据出数。

---

## 3. 用 Docker Compose 启动（推荐交付方式）

```bash
cd /workspace
docker compose up --build -d          # 构建并后台启动，API 监听宿主机 :8000
docker compose ps                     # 健康检查状态
curl -s http://localhost:8000/healthz # {"status":"ok"}
```

- 容器内数据库路径为 `/data/skywatch.db`，由命名卷 `skywatch-data` 持久化；
  可通过环境变量 `SKYWATCH_DB` 覆盖。
- 交互式文档：<http://localhost:8000/docs>（Swagger）与 <http://localhost:8000/redoc>。
- 停止：`docker compose down`；连数据卷一起清除：`docker compose down -v`。

### 可试跑的请求

```bash
# 方式 A：带注释的 curl 全流程（报送→合并→分析→错误更正→有效更正→版本固定→批量复查
#         →校时点报送→质控判定→不可行退回→撤点前后判定对比）
bash examples/try_requests.sh
# 自定义地址：BASE_URL=http://127.0.0.1:8000 bash examples/try_requests.sh

# 方式 B：纯 Python 标准库的断言式试跑（无需 pip 安装任何东西）
python3 examples/demo_stdlib.py http://127.0.0.1:8000
```

`examples/demo_stdlib.py` 每次用带时间戳的新场次，幂等可重复运行；任一断言失败会以非零码退出。

### 本地不使用 Docker 开发/自测

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt pytest httpx
python -m pytest -q                                   # 165 个测试
SKYWATCH_DB=./data/dev.db uvicorn app.main:app --host 127.0.0.1 --port 8000
python3 examples/demo_stdlib.py http://127.0.0.1:8000
python3 scripts/concurrency_check.py http://127.0.0.1:8000 8
```

（本仓库自带的 `.tooling/` 是构建环境里为自测准备的独立虚拟环境与工具，已被 `.gitignore` / `.dockerignore` 排除，不属于交付运行依赖。）

---

## 4. API 一览（前缀 `/api/v1`）

| 方法 | 路径 | 作用 |
|---|---|---|
| `GET` | `/healthz` | 健康检查（含 `SELECT 1` 探活） |
| `GET` | `/` | 服务信息与端点清单 |
| `PUT` | `/sessions/{sid}/stations/{st}/exposures` | **整份报送/更正**某场次某台站的全部曝光（全量替换语义） |
| `POST` | `/reports` | 同上，`session_id`/`station_id` 放在 body |
| `GET` | `/sessions` | 场次列表（版本、台站数、曝光/覆盖段/校时点计数） |
| `GET` | `/sessions/{sid}` | 场次详情：台站汇总与版本台账 |
| `GET` | `/sessions/{sid}/stations/{st}/exposures` | 回读本站原始曝光明细（核对用） |
| `GET` | `/sessions/{sid}/stations/{st}/coverage` | 查看本站合并后的连续覆盖段 |
| `GET` | `/sessions/{sid}/versions` | 数据版本台账（含 `kind`：exposures/calibration） |
| `POST` | `/sessions/{sid}/stations/{st}/clock-calibration/batches` | **校时批次**：补报/更正/撤回校时点，整批原子生效 |
| `GET` | `/sessions/{sid}/stations/{st}/clock-calibration` | 回读本站当前生效的校时点 |
| `GET` | `/sessions/{sid}/stations/{st}/timing-qc` | 计时质控（query 给单组门槛：`max_start_width_ms,max_duration_width_ms[,version]`） |
| `POST` | `/sessions/{sid}/stations/{st}/timing-qc` | 计时质控（body 给多组门槛 `checks`，一次读取全部评估） |
| `GET` | `/sessions/{sid}/opportunities` | 分析（query 参数：`start_from_ms,start_to_ms,duration_ms,min_stations[,version]`） |
| `POST` | `/sessions/{sid}/opportunities` | 分析（JSON body，可选 `version`） |
| `POST` | `/sessions/{sid}/analyses/batch` | 一次读一份覆盖，批量复查多组 `(duration_ms,min_stations)` |
| `POST` | `/analyses` | 分析别名，`session_id` 放在 body |

### 报送请求示例

```bash
curl -X PUT http://localhost:8000/api/v1/sessions/SOI-001/stations/ST-A/exposures \
  -H 'Content-Type: application/json' -d '{
    "exposures": [
      {"start_ms": 0, "duration_ms": 1000},
      {"start_ms": 500, "duration_ms": 400},
      {"start_ms": 1200, "duration_ms": 1000},
      {"start_ms": 2200, "duration_ms": 100}
    ]
  }'
```

响应（同站重叠/相接已合并，且与原始行在同一事务生效）：

```json
{
  "session_id": "SOI-001", "station_id": "ST-A", "data_version": 1,
  "submitted_count": 4,
  "coverage_segments": [
    {"seg_index": 0, "start_ms": 0, "end_ms": 1000, "length_ms": 1000},
    {"seg_index": 1, "start_ms": 1200, "end_ms": 2300, "length_ms": 1100}
  ]
}
```

### 分析请求与响应示例

```bash
curl 'http://localhost:8000/api/v1/sessions/SOI-001/opportunities?start_from_ms=0&start_to_ms=3000&duration_ms=200&min_stations=2'
```

```json
{
  "session_id": "SOI-001",
  "head_version": 3, "served_version": 3, "pinned": false,
  "params": {"start_from_ms": 0, "start_to_ms": 3000, "duration_ms": 200, "min_stations": 2},
  "station_count": 3, "coverage_segment_count": 6,
  "candidate_start_count": 3001,
  "intervals": [
    {"start_ms": 0,    "end_ms": 800,  "length_ms": 801, "exclusive_end_ms": 801},
    {"start_ms": 900,  "end_ms": 1000, "length_ms": 101, "exclusive_end_ms": 1001},
    {"start_ms": 1200, "end_ms": 2100, "length_ms": 901, "exclusive_end_ms": 2101}
  ],
  "total_ms": 1803,
  "qualified_start_count": 1803
}
```

### 校时质控请求与响应示例

```bash
# 1) 质控员分批补报两个校时点（整批原子生效）
curl -X POST http://localhost:8000/api/v1/sessions/SOI-001/stations/ST-A/clock-calibration/batches \
  -H 'Content-Type: application/json' -d '{
    "upsert": [
      {"point_id": "P1", "local_ms": 0,     "utc_lo_ms": 1000000, "utc_hi_ms": 1000004},
      {"point_id": "P2", "local_ms": 10000, "utc_lo_ms": 1010000, "utc_hi_ms": 1010004}
    ]
  }'

# 2) 计时质控：起点宽度上限 5ms、时长宽度上限 2ms
curl 'http://localhost:8000/api/v1/sessions/SOI-001/stations/ST-A/timing-qc?max_start_width_ms=5&max_duration_width_ms=2'
```

```json
{
  "session_id": "SOI-001", "station_id": "ST-A",
  "head_version": 2, "served_version": 2, "pinned": false,
  "status": "calibrated", "drift_ppm": 500, "calibration_point_count": 2,
  "a_range": {"lo": 0.9996, "hi": 1.0004},
  "checks": [{"max_start_width_ms": 5.0, "max_duration_width_ms": 2.0}],
  "segments": [
    {"seg_index": 0, "local_start_ms": 0, "local_end_ms": 1000, "local_length_ms": 1000,
     "corrected_start_ms": {"lo": 1000000.0, "hi": 1000004.0, "width_ms": 4.0},
     "duration_ms": {"lo": 999.6, "hi": 1000.4, "width_ms": 0.8},
     "usable": [true]},
    {"seg_index": 1, "local_start_ms": 1200, "local_end_ms": 2300, "local_length_ms": 1100,
     "corrected_start_ms": {"lo": 1001200.0, "hi": 1001204.0, "width_ms": 4.0},
     "duration_ms": {"lo": 1099.56, "hi": 1100.44, "width_ms": 0.88},
     "usable": [true]}
  ]
}
```

```bash
# 3) 撤回 P2：远离校时点的段起点不确定度涨到 5.2ms，超过 5ms 上限 -> 不可用
curl -X POST http://localhost:8000/api/v1/sessions/SOI-001/stations/ST-A/clock-calibration/batches \
  -H 'Content-Type: application/json' -d '{"withdraw": ["P2"]}'
curl 'http://localhost:8000/api/v1/sessions/SOI-001/stations/ST-A/timing-qc?max_start_width_ms=5&max_duration_width_ms=2'
#   seg 0 仍 usable；seg 1 的 corrected_start_ms.width_ms = 5.2 -> usable: [false]

# 4) 多组门槛一次复查（一次读取，不重读校时点/曝光明细）
curl -X POST http://localhost:8000/api/v1/sessions/SOI-001/stations/ST-A/timing-qc \
  -H 'Content-Type: application/json' -d '{"checks": [
    {"max_start_width_ms": 5, "max_duration_width_ms": 2},
    {"max_start_width_ms": 6, "max_duration_width_ms": 2}
  ]}'
```

参数校验失败（`duration_ms ≤ 0`、`min_stations < 1`、`start_from_ms > start_to_ms`、
非整数、缺字段、`end_ms ≤ start_ms`、`utc_lo_ms > utc_hi_ms`、空校时批、批内编号
重复、负的宽度上限等）由 Pydantic/FastAPI 返回 **422**，请求不会触碰数据库，旧数据
原样保留；校时批不可行（无任何 `(a,b)` 满足全部校时点）返回 **422** 且错误体为
`{"error":{"code":"CALIBRATION_INFEASIBLE",...}}`；未知场次/台站/版本/校时编号返回
**404**（统一错误体 `{"error":{"code":"NOT_FOUND","message":...}}`）。

---

## 5. 标准试跑场景与手算预期

`examples/` 与测试使用同一三站场景（毫秒）：

| 台站 | 报送曝光 `(start, duration)` | 合并覆盖段（半开） |
|---|---|---|
| ST-A | `(0,1000)`、`(500,400)` 包含重叠、`(1200,1000)`、`(2200,100)` 与前段相接 | `[0,1000)`、`[1200,2300)` |
| ST-B | `(200,1000)`、`(1500,1000)`、`(2500,100)` 相接 | `[200,1200)`、`[1500,2600)` |
| ST-C | `(0,600)`、`(900,800)` | `[0,600)`、`[900,1700)` |

| 复查参数 | 合格起点闭区间 | `total_ms` |
|---|---|---|
| 起点 `[0,3000]`，D=200，K=2 | `[0,800]`、`[900,1000]`、`[1200,2100]` | **1803**（801+101+901） |
| 同上但 K=3 | `[200,400]`、`[1500,1500]`（x=1500 时 C 的 `[1500,1700)` 恰好贴合） | **202** |
| 起点闭区间截到 `[0,500]`，D=200，K=2 | `[0,500]`（x=500 的变暗终于 700，超出查询右端仍计入） | **501** |
| ST-C 整份更正为 `[0,3000)` 后，D=200，K=2 | `[0,1000]`、`[1200,2400]` | **2202** |
| 固定 `version=3` 复查（更正前快照） | 与第一行完全相同 | **1803** |
| 批量 v3：D=100,K=2 | — | **2102**（另两组为 1803、202） |

校时质控演示场景（ST-A，覆盖 `[0,1000)`、`[1200,2300)`）：

| 步骤 | 生效校时点 | 可行 `a` 区间 | 段 `[0,1000)` 起点宽度 / 时长宽度 | 段 `[1200,2300)` 起点宽度 / 时长宽度 | 判定（上限 5ms / 2ms） |
|---|---|---|---|---|---|
| 报送 P1(0→[1000000,1000004]) + P2(10000→[1010000,1010004]) | P1,P2 | `[0.9996, 1.0004]` | 4.0 / 0.8 | 4.0 / 0.88 | 两段均**可用** |
| 再补 P3(10000→[1000000,1000001]) | —（整批退回） | 不可行 | — | — | 原结果保留，仍两段可用 |
| 撤回 P2 后 | P1 | `[0.9995, 1.0005]` | 4.0 / 1.0 | **5.2** / 1.1 | 段 1 **不可用**，段 0 可用 |
| 再撤回 P1 | 无 | — | — | — | 整站 `uncalibrated` |

手算要点：P1 固定 `b ∈ [1000000, 1000004]`；P2 与 P1 联合得
`a ∈ [0.9996, 1.0004]`。段 `[1200,2300)` 的起点 `a·1200 + b` 在可行平行四边形
顶点处取到 `[1001200, 1001204]`（宽 4.0）；撤回 P2 后 `a` 退到漂移界
`[0.9995, 1.0005]`，起点变为 `[1001199.4, 1001204.6]`（宽 5.2）。时长两端用同一组
参数：`a·1100`，即 `[1099.56, 1100.44]`（撤点后 `[1099.45, 1100.55]`）。

---

## 6. 实现要点

```
app/
  coverage.py   # 纯算法：半开区间合并 + 起点窗口 + 端点差分扫描（O(N log N)）
  timing.py     # 校时几何：分数精确包络线（O(P log P)），可行 (a,b) 区间与映射界限
  db.py         # SQLite 连接/WAL/建表 + 旧库列迁移
  schemas.py    # Pydantic 请求/响应模型与校验
  service.py    # 用例：整份更正事务、校时批次事务、版本快照、单次/批量分析、计时质控、读模型
  main.py       # FastAPI 路由、异常处理、OpenAPI
tests/          # 165 个测试：算法单测（含随机暴力对拍）+ API 集成测试
examples/       # demo_stdlib.py（断言式试跑）、try_requests.sh（curl 全流程）
scripts/        # concurrency_check.py（活体并发浸泡与快照一致性核对）
Dockerfile     # python:3.11-slim + requirements + healthcheck
docker-compose.yml
requirements.txt
```

**不逐毫秒试算**：每个合并段至多产生一个起点窗口；所有窗口转成 `+1@lo / -1@(hi+1)`
事件，排序后扫描，在相邻事件坐标之间计数恒定，直接切出满足 K 的极大游程。
仓库内 `tests/test_coverage.py` 用 120 个随机小场景把扫描结果与逐点暴力判定对拍，
并含 `[0, 10^12]` 量级的性能用例。

**校时界限的精确计算**（`app/timing.py`）：固定 `a` 时 `b` 的可行区间为
`[max_i(lo_i − a·t_i), min_i(hi_i − a·t_i)]`，即两族直线的上/下包络；可行 `a`
区间是 `{a ∈ [1±500ppm] : L(a) ≤ U(a)}`（`U−L` 为凹函数，故为区间）。包络用
`Fraction` 精确构建（`O(P log P)`），起点/时长界限等分段线性目标只在包络拐点
处求值，结果**精确**而非浮点近似；`tests/test_timing.py` 用 1500 组随机场景与
「顶点枚举暴力解」对拍一致。时长界限为 `a_lo·L` / `a_hi·L`——两端各自由同一组
可行 `(a,b)` 达成，不混用。

**整份更正与校时批次的原子性**（`service.replace_station_exposures` /
`service.apply_calibration_batch`）都在单个 `BEGIN IMMEDIATE` 事务内完成：

1. Pydantic 先校验整份载荷（任何一条非法 → 422，根本不进事务）；
2. 校时批次：在本站当前生效集上应用 upsert/withdraw，对结果集做可行性检验——
   不可行或撤回未知编号则抛错回滚，**整批退回、保留原结果**；
3. 只动本站的旧明细与旧覆盖/校时点，写入新数据；
4. 场次 `data_version + 1`，写版本台账（`kind` 区分 exposures/calibration），
   并把**整场当前覆盖与校时点**复制进 `coverage_snapshot` /
   `calibration_snapshot(version=...)`；
5. 提交。任何异常 `ROLLBACK`，查询方始终看到上一份已提交数据。

**复查一致性**：分析只读物化的 `coverage` / `coverage_snapshot`，计时质控只读
物化覆盖与校时点（快照或当前表），都**不回读原始曝光明细**；`timing-qc` 的两条
SELECT 包在一个读事务里，保证「校时结果 + 本站覆盖」来自同一已提交状态。多组
门槛在一次请求内对同一份界限评估，换门槛不重读。响应带 `head_version` 与
`served_version`；传 `version=N` 即可固定在同一个已提交数据上复查——即使期间
有新的更正/校时批次提交也不受影响。

**并发查询不阻塞写入**：SQLite WAL + `busy_timeout=5000`；每个请求一个连接
（`check_same_thread=False`，连接仅被该请求串行使用），写事务短而集中。

**旧库迁移**：`init_db` 会为上一版数据库补齐 `data_versions.kind` 与
`calibration_point_count` 两列（`ALTER TABLE ... DEFAULT`，幂等），旧数据行自动
视为 `kind='exposures'`、校时点数 0。

---

## 7. 交付前自测与实测结果

所有命令均在本仓库实际执行（Python 3.11 + 项目虚拟环境，依赖为
FastAPI 0.165.1 / Pydantic 2.14.4 / uvicorn 0.55.0 / httpx 0.29 / pytest 9.2）：

1. **单元 + 集成测试：`python -m pytest -q` → `165 passed`。**
   覆盖：合并/相接/重叠/边界贴合、跨站不能接力、三站场景手算值、闭区间边界、
   变暗末端超出查询范围、120 组随机扫描 vs 暴力对拍、超大区间性能；
   校时几何：单点/两点钉死/矛盾不可行/500ppm 漂移界截断/小数界限精确值/
   时长不混参数集、**1500 组随机场景包络法 vs 顶点枚举暴力对拍**；
   API 覆盖报送/回读/覆盖、GET/POST/batch/别名、422/404、
   非法更正后旧数据不变、整份更正只改本站、清空本站、版本固定与未知版本；
   校时批次（补报/更正/撤回/整批退回/保留原结果/批次校验 422/撤回未知 404）、
   计时质控（界限数值、单组/多组门槛、撤点前后判定翻转、未校准标记、
   曝光更正后按新数据出数、版本固定复查、校时不影响原分析结果）。
2. **活体示例：** 用 uvicorn 启动最终代码后运行
   `python3 examples/demo_stdlib.py http://127.0.0.1:8011`
   → `✅ ALL 23 HTTP CHECKS PASSED`；分析数字与第 5 节表一致，校时部分验证了
   撤点 P2 前后段 `[1200,2300)` 的判定从可用翻转为不可用（5.2ms > 5ms 上限），
   以及固定旧版本可复现撤点前判定。
3. **curl 全流程：** `BASE_URL=http://127.0.0.1:8011 bash examples/try_requests.sh`
   → 退出码 0；步骤 5/6/7/10/11 的 `total_ms` 分别为 1803 / 202 / 501 / 2202 / 1803，
   非法更正返回 `HTTP 422`，不可行校时批返回 `HTTP 422 CALIBRATION_INFEASIBLE`，
   步骤 15/18/19 的 `usable` 判定为 `[true,true] → [true,false] → [true,true]（固定旧版本）`。
4. **并发浸泡：** `python3 scripts/concurrency_check.py http://127.0.0.1:8011 8`
   （3 个写线程反复整份替换 ST-A 两种数据形态，6 个读线程连续查询）
   → 8 秒内 **3100+ 次查询、数百个提交版本、0 个错误**；
   对读者观察到的每个版本回读 `?version=N` 比对，**快照不一致数 0**；
   所有 `total_ms` 仅落在两种合法形态的预期值 `{1803, 2401}`。
   另做校时并发浸泡（3 个校时写线程交替补点/撤点 + 4 个质控读线程，6 秒）：
   **1484 次质控查询、0 个错误**，所有响应界限自洽（`lo ≤ hi`、宽度一致）。
5. **Compose 配置校验：** 用 Docker Compose v2.32.4 独立二进制执行
   `docker compose -f docker-compose.yml config` → 退出码 0，端口/卷/健康检查渲染正确；
   `python -m compileall app scripts examples` 全部通过。
6. **旧库迁移：** 用上一版 schema 手工建库（含数据），`init_db` 后新列到位、
   旧行默认 `kind='exposures'`，分析/校时批次/质控查询均正常。

---

## 8. 未完成项与限制（如实说明）

- **本构建环境没有 `docker` CLI / Docker 守护进程**（`which docker` 无结果），
  因此未能在本机真正执行 `docker compose build/up`；已用等价方式完成验证：
  `compose config` 语法校验、与镜像内相同的 `requirements.txt` 在虚拟环境中
  运行 uvicorn 做活体测试、TestClient 全量测试。在装有 Docker 的机器上执行
  第 3 节命令即可做最终容器验收；Dockerfile 仅基于官方 `python:3.11-slim` 并
  在构建时安装锁定版本依赖。
- 按任务范围未实现鉴权、多用户、分页与速率限制；接口假定在可信内网/本地使用。
- 校时模型固定为线性 `UTC = a×本地 + b` 且漂移界固定 500 ppm（常量
  `DRIFT_PPM`，不在请求中配置）；不支持分段钟模型或跳秒。
- 界限在内部用 `Fraction` 精确计算，JSON 输出为 float64（毫秒级场景误差
  远小于 1µs）；判定用精确分数与调用方上限比较，不受浮点显示影响。
- 校时批次 `upsert`/`withdraw` 各限 1000 条、质控门槛每组请求限 50 组；
  校时点数在此规模下包络计算为毫秒级。
- 版本快照按「每次提交复制整场覆盖 + 校时点」实现，当前巡测数据规模下开销
  可忽略；若未来单场次提交极其频繁且快照巨大，可再加快照保留/增量策略。
- 时间按调用方给出的整数毫秒语义处理，服务不做时区或历法转换；示例使用相对
  毫秒，真实台账可直接传 Unix epoch 毫秒。
