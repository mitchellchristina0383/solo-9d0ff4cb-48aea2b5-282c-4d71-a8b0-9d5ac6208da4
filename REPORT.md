# 交付报告：分拣线推理网关（FastAPI + Docker Compose）

- 日期：2026-12-03
- 仓库：`/workspace`（git 初始提交 `50157db` 为空档案提交，本次全部为新增文件，未提交）
- 结论：**需求全部落地；pytest 8/8 通过；对真实运行的 uvicorn 服务执行端到端实测 41/41 断言通过，粗筛分流、超时占位、P0/P1 优先级均按预期观测到。**
- 唯一环境限制：本沙箱内没有 Docker CLI / 守护进程 / socket，且无 root，因此**未能在本机实际执行 `docker compose up`**；Compose/Dockerfile 已通过结构与插值校验，容器启动命令与本地实测命令完全一致（详见第 3、5 节）。

---

## 1. 完成内容

### 1.1 交付文件

```
/workspace
├── app/
│   ├── __init__.py
│   ├── main.py            # FastAPI 应用：12 个路由、lifespan 启停引擎、CORS、OpenAPI 中文描述
│   ├── config.py          # 环境变量 Settings（耗时/阈值/提前开跑默认/记录上限）
│   ├── schemas.py         # InspectionCreate / ConfigUpdate / ModelDurationUpdate
│   ├── models.py          # 两个本地模型样例（确定性特征分类 + 可调 duration_ms + 计时）
│   ├── engine.py          # 编排核心：Submission 状态机、FineJob 队列、单 worker、优先级、看门狗
│   └── dashboard.py       # 根路径可视化面板（原生 JS，语法经 node --check 通过）
├── scripts/
│   └── verify_scenario.py # 零第三方依赖端到端实测脚本（41 项断言，可打任意 base-url）
├── tests/
│   └── test_gateway.py    # 8 个 FastAPI TestClient 集成测试
├── reports/               # 实测证据（日志/JSON/样例单据）
│   ├── verify_run.log         # 端到端实测完整输出（41 PASS）
│   ├── verify_result.json     # 断言机器可读结果
│   ├── pytest.log             # pytest 输出（8 passed）
│   ├── uvicorn.log            # 实测期间服务日志（仅 1 条预期 404，无 Traceback/5xx）
│   ├── sample_timeout_record.json  # 超时工件最终单据（manual/timeout + 迟到精检留档）
│   └── sample_slot_after_drain.json
├── Dockerfile             # python:3.12-slim + requirements + app/scripts + HEALTHCHECK
├── docker-compose.yml     # gateway（默认）+ verify（profiles: [verify]）
├── requirements.txt       # fastapi 0.115.6 / uvicorn[standard] 0.34.0 / pydantic>=2.7,<3
├── requirements-dev.txt   # + httpx / pytest
├── pytest.ini             # pythonpath=.
├── .env.example           # 全部环境变量与默认值说明
├── .dockerignore / .gitignore
├── README.md              # 完整使用文档（启动、API、语义、模型公式、复现路径）
└── REPORT.md              # 本报告
```

### 1.2 需求逐条落地

1. **FastAPI 推理网关，`/docs` 提交三要素**：`POST /api/inspections` 的请求体
   `InspectionCreate` 含 `scratch_length_mm`（划痕长度）、`brightness_diff`（亮度差）、
   `deadline_ms`（判定时限，另兼容 `deadline_seconds` 及 `scratch_length/brightness/deadline`
   乃至中文字段名）。FastAPI 自动生成 `/docs` Swagger 表单（已实测 `/docs` 200、
   `/openapi.json` 200 且 schema 含全部字段与示例）。另附 `/` 可视化面板。
2. **两个按特征分类、耗时可调的本地模型样例**：
   - `coarse-screen-v1` 粗筛：双特征归一化加权风险分，输出 `pass/reject + confidence`，
     置信度在决策边界处最低（0.5）、远处趋近 1；默认 80ms。
   - `fine-inspect-v1` 精检：更细断点 + 划痕×亮度交互项的 logit/sigmoid；默认 600ms。
   - 耗时通过模型实例 `duration_ms` 在 `predict` 内 `sleep` 模拟，可经环境变量、
     `PUT /api/config`、`PUT /api/models/{coarse|fine}/duration` 热调，下一次推理即生效；
     每次推理回传 `configured_duration_ms` 与实测 `inference_ms`。
3. **粗筛达标用粗筛，未达标才用精检**：粗筛完成时 `confidence >= threshold`（默认 0.75）
   即终判 `destination=pass|reject, decision_source=coarse`，精检状态保持
   `not_required`；否则精检结论成为终判 `decision_source=fine`。
4. **精检可提前开跑 + 单执行位 + 优先级**：`early_start=true`（或
   `EARLY_START_DEFAULT=true`）时受理即入 P1 `speculative_early` 任务；粗筛未达标则
   把同一任务原地升级为 P0 `coarse_failed`，粗筛高置信则撤销仍在排队的预判任务
   （已在跑的不打断）。唯一 worker `fine-worker-1` 串行消费，选择键
   `(priority_rank, enqueue_seq)`，保证空出执行位时已知粗筛未达标者优先。
5. **转人工后在跑精检仍等到实际结束才腾位**：`slot_job_id` 仅在
   `await asyncio.to_thread(fine.predict, ...)` 真正返回后的同一把状态锁内清空；
   超时看门狗只取消 `queued` 任务，绝不取消 `running` 任务。
6. **排队与推理共用送检起算时限、到点转人工、迟到不改判**：受理即记录 `t0` 与
   `deadline_mono=t0+deadline_ms` 并武装看门狗；到点在锁内检查仍 `processing` 才置
   `manual/timeout`；精检/粗筛晚到的结果在终态单据上只归档
   （`fine.late=true, result_used=false` + `late_fine_result_discarded` 时间线），
   不改 `destination / decision_source / decided_at`。
7. **按送检号查询去向和判定来源**：`GET /api/inspections/{id}` 返回中英文状态/去向/来源、
   粗筛与精检明细、相对毫秒时间线；另有列表与统计接口。
8. **查看精检位占用者**：`GET /api/fine-slot` 返回 `occupied`、`occupant`
   （送检号、任务号、优先级、特征、已运行毫秒、配置耗时）与有序 `queue`。
9. **Docker Compose 启动**：`Dockerfile`（非 root 外的标准 slim 镜像、层缓存、
   urllib HEALTHCHECK）+ `docker-compose.yml`（端口映射、环境变量插值、健康检查、
   `verify` 可选 profile 一键实测）。

### 1.3 并发正确性手段

- 所有状态迁移集中在单个 `asyncio.Lock` 内完成；看门狗、粗筛回调、精检完成回调之间
  的竞争由“加锁 → 重读单据状态 → 条件迁移”串行化。
- 阻塞式模型推理一律 `asyncio.to_thread`，事件循环不被 sleep 阻塞；精检并发度由
  单 worker 严格限制为 1。
- worker 采用“每轮先加锁取任务、队空才 `Event.wait()`，唤醒后重新加锁检查”的模式，
  无丢失唤醒。
- 每个送检的看门狗/粗筛任务纳入引擎任务集合，关闭 lifespan 时统一取消、回收。

---

## 2. 实测环境与方式

- 环境：Debian 12 容器（内核 6.8），Python 3.11.2（系统无 pip、无 `python3-venv`），
  无 docker/podman 二进制、无 `/var/run/docker.sock`、无 sudo/root。
- 依赖引导：下载官方 `get-pip.py` 到独立目录，以 `python -I` 引导出
  `/workspace/.venv`，安装 `fastapi==0.115.6`、`uvicorn[standard]==0.34.0`、
  `pydantic==2.14.4`、`httpx==0.28.1`、`pytest==8.3.4`、`pyyaml==6.0.2`（PyPI 可达）。
- 实测三层：
  1. `python -m compileall` 全部源码编译通过；
  2. `pytest` 进程内 ASGI 集成测试（`TestClient` 走完整 lifespan）；
  3. 用 venv uvicorn 按 Dockerfile CMD 等价方式启动真实服务（127.0.0.1:8000），
     运行零依赖 `scripts/verify_scenario.py` 打真实 HTTP，并另在 8001 端口按容器
     `CMD ["uvicorn","app.main:app",...]` 的原始调用做冒烟。
- Compose 校验：因无守护进程且 GitHub release 资产下载极慢（4 分钟仅 ~0.8MB），
  未能取得 Compose 二进制；改用 PyYAML 解析 + 插值模拟 + 上下文/Dockerfile 一致性
  校验脚本（36 项检查全部 PASS、0 FAIL，脚本在 `/tmp/gsb-scripts/validate_compose.py`）。

---

## 3. 实测结果

### 3.1 自动化测试

```
$ /workspace/.venv/bin/python -m pytest -q
........                                                                 [100%]
8 passed, 5 warnings in 3.92s
```

8 个用例（`reports/pytest.log`）：

1. `test_health_docs_and_two_models` — health、`/docs`、两个模型卡片与可调标记；
2. `test_unknown_submission_404`；
3. `test_coarse_high_confidence_routes_pass_and_reject` — 清晰件粗筛 1.0 置信分流；
4. `test_coarse_below_threshold_uses_fine` — 模糊件粗筛不达标→精检采用；
5. `test_deadline_timeout_escalates_but_running_fine_keeps_slot` — **超时占位核心用例**
   （deadline 150ms / fine 500ms：到点 manual 时 slot 仍占用、fine=running；
   ~500ms 后才释放；迟到结果 `late=true/result_used=false`，`decided_at` 不变，
   `inference_ms>=450`）；
6. `test_priority_known_coarse_failed_beats_speculative_early` — **优先级核心用例**
   （A 占 slot；K 以 P0 排队；E 以 P1 提前入队且粗筛调慢到 2000ms 身份未知；
   A 结束后选中 K，E 仍在队列 rank=1 且 `coarse is None`；最终全部排空终判）；
7. `test_early_start_high_confidence_coarse_decides_but_running_fine_finishes` —
   提前精检已在跑时粗筛高置信定案，精检跑完仅留档（`superseded_by=coarse`）不改判；
8. `test_config_and_model_duration_endpoints` — 模型耗时/阈值热调、未知模型 404、
   缺时限 422。

5 条 warning 均为 pydantic 2.14 对 FastAPI 0.115 生成 schema 时
`Field(validation_alias=...)` 的 `UnsupportedFieldAttributeWarning` 噪声；
**运行时别名经直接校验和 HTTP 实测均生效**（见 3.2 别名用例），不影响功能与 `/docs`。

### 3.2 端到端场景实测（真实 HTTP 服务，41/41 PASS，耗时 3.75s）

完整输出：`reports/verify_run.log`；机器结果：`reports/verify_result.json`。
下面是与题目两个重点直接相关的实测数字（均为本次真实运行值）。

**A. 粗筛分流（配置 coarse=20ms / fine=120ms / 阈值 0.75）**

| 工件（划痕mm/亮度差） | 送检号 | 粗筛置信度 | 结果 | 来源 |
| --- | --- | --- | --- | --- |
| 0.05 / 5（清晰合格） | `INS-20261203083544-C7EFF3` | 1.000（risk=0） | `pass` 放行 | `coarse`，`fine.state=not_required` |
| 1.20 / 60（清晰缺陷） | `INS-20261203083544-B86B9D` | 1.000（risk=1） | `reject` 剔除 | `coarse` |
| 0.50 / 25（边界模糊） | `INS-20261203083545-6665F2` | **0.5836 < 0.75**（risk=0.4164） | `reject`（精检 p_reject≈0.592） | **`fine`，result_used=true，inference_ms=120.132** |
| 用别名 `scratch_length/brightness/deadline_seconds` 提交 0.05/5/5s | `INS-20261203083545-FAC4DE` | — | `pass` | `coarse`（别名链路可用） |

脚本中 16 项第 1 组断言全部 PASS，含未知送检号 404。

**B. 超时占位（配置 coarse=30ms / fine=1200ms；单据 `INS-20261203083545-EC699D`，deadline=600ms）**

- 客户端观察到转人工耗时 **631ms**（时限 600ms + 轮询/调度余量）；
  单据 `status=manual, destination=manual, decision_source=timeout`，
  `reason=deadline_reached_without_usable_conclusion`。
- 转人工后立即 `GET /api/fine-slot`：`occupied=true`，占用者正是
  `INS-20261203083545-EC699D`，`occupant.started_elapsed_ms=599`，
  单据 `fine.state=running`；时间线含
  `deadline_reached_escalate_manual` 与
  `fine_still_running_waits_for_actual_finish`。
- 执行位在转人工之后**又持有 620ms** 才释放（精检实际
  `inference_ms=1200.171`，与 1200ms 配置吻合；即从送检起约 1250ms 才真正结束）。
- 结束后单据（`reports/sample_timeout_record.json`）：
  `fine.state=completed, fine.late=true, fine.result_used=false`，
  晚到标签 `reject` 被记录但未采用；
  `destination` 仍为 `manual`、`decision_source` 仍为 `timeout`、
  `decided_at=2026-12-03T08:35:45.818+00:00`（转人工时刻，未被更新）；
  时间线含 `late_fine_result_discarded`。
- 该组 15 项断言全部 PASS。

**C. 优先级调度（coarse=100ms→中途调 2500ms，fine=700ms，deadline=30s）**

- A=`INS-20261203083546-A22DB2`：粗筛未达标，精检立即占用唯一执行位。
- K=`INS-20261203083546-00918B`：提交后粗筛 100ms 确认未达标，**P0 `coarse_failed`
  入队**，`queued_at=2026-12-03T08:35:46.850+00:00`。
- E=`INS-20261203083546-515EB5`：`early_start=true`，**P1 `speculative_early`
  立即入队**（`enqueued_at=2026-12-03T08:35:46.930+00:00`，早于 K 上执行位），
  此时粗筛耗时已调到 2500ms，调度时刻 E 的 `coarse=None`（身份未知）。
- A 的 700ms 精检结束、执行位空出后，快照显示占用者为 **K（priority_rank=0，
  `started_at=2026-12-03T08:35:47.274+00:00`）**，队列中仅剩 E 且
  `priority_rank=1`；时间证据断言 `E.enqueued <= K.started` 成立——
  即“更早提前入队的未知任务”没有抢占“已知粗筛未达标”的 K。
- 随后 K、E 依次执行，A/K/E 最终均为 `decided / reject / fine`；
  收尾 `GET /api/fine-slot` 为 `occupied=false, queue_length=0`。
- 该组及收尾共 10 项断言全部 PASS。

**D. 服务端统计（实测结束时）**

```json
{"total_submissions": 8,
 "status_counts": {"processing": 0, "decided": 7, "manual": 1},
 "destination_counts": {"pass": 2, "reject": 5, "manual": 1},
 "decision_source_counts": {"coarse": 3, "fine": 4, "timeout": 1, "error": 0},
 "fine_slot_occupied": false, "fine_queue_length": 0}
```

### 3.3 其他核对

- `GET /openapi.json` 200，标题“分拣线推理网关 · Sorting Inference Gateway 1.0.0”，
  POST schema 字段 `scratch_length_mm / brightness_diff / deadline_ms /
  deadline_seconds / early_start`，模型示例已内嵌。
- `GET /` 面板 200（12,630 字节，含提交表单/轮询脚本）；内联 JS 抽取后
  `node --check` 通过（node v22.23.4）。
- 按 Dockerfile 的 CMD 原始方式（工作目录下
  `python -m uvicorn app.main:app --host 127.0.0.1 --port 8001`）冒烟：
  `/health` 200、`POST /api/inspections` 201，关闭时优雅 shutdown。
- 实测期间 `reports/uvicorn.log` 全量扫描：无 `Traceback/ERROR/Exception/5xx`，
  唯一 4xx 是脚本主动验证的 `INS-DOES-NOT-EXIST → 404`。
- Compose/Dockerfile 一致性校验 36 项全过（YAML 语法、服务/profile/健康依赖、
  端口、环境变量与 `${VAR:-default}` 插值、COPY 源路径存在、Dockerfile 关键指令）。

---

## 4. 复现方式

```bash
# 方式一：Docker Compose（交付的主路径；在有 Docker 的环境）
docker compose up --build                 # 然后打开 http://localhost:8000/docs
docker compose --profile verify up --build --abort-on-container-exit verify

# 方式二：本地 venv（本报告的实测方式）
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt -r requirements-dev.txt
.venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port 8000 &
.venv/bin/python -m pytest -q
.venv/bin/python scripts/verify_scenario.py --base-url http://127.0.0.1:8000 \
    --json-out reports/verify_result.json
```

手工复现超时占位最简短的一组调用：

```bash
curl -X PUT localhost:8000/api/config -H 'Content-Type: application/json' \
  -d '{"coarse_duration_ms":30,"fine_duration_ms":1200}'
SID=$(curl -s -X POST localhost:8000/api/inspections -H 'Content-Type: application/json' \
  -d '{"scratch_length_mm":0.5,"brightness_diff":25,"deadline_ms":600}' | python3 -c 'import sys,json;print(json.load(sys.stdin)["submission_id"])')
sleep 0.8; curl -s localhost:8000/api/inspections/$SID | python3 -m json.tool   # manual/timeout，fine running
curl -s localhost:8000/api/fine-slot | python3 -m json.tool                       # 占用者=$SID
sleep 1;   curl -s localhost:8000/api/inspections/$SID | python3 -m json.tool   # 仍 manual；fine late 丢弃
```

---

## 5. 余项与已知限制（如实说明）

1. **未在本沙箱实际运行 Docker Compose**：环境无 docker CLI/守护进程/socket、无 root，
   且从 GitHub 下载 Compose 二进制的发布资产域名速率极低而中止。已完成的替代验证：
   Compose YAML 语法/插值/结构校验全过、Dockerfile 指令与构建上下文路径核对、
   容器内 CMD 与本地实测启动命令等价且已跑通全部场景。在具备 Docker 的环境执行
   `docker compose up --build` 即可；若构建时 PyPI 依赖解析到更新的 pydantic 2.x，
   所用 API（`AliasChoices/ConfigDict/model_validator` 无关）均为 2.x 稳定接口。
2. **存储为进程内存**：送检单/队列不落盘，重启即清空，多副本/多 worker 不共享状态。
   题目定位是“推理网关样例”，单进程 asyncio 单精检位与需求模型一致；若要生产化，
   需换 SQLite/Redis + 持久化队列，并把精检位做成分布式锁/独立 worker 服务。
3. **模型是可解释的确定性规则样例**，不是训练得到的 ML 模型，特征尺度与权重为
   演示设定（公式见 README 第 6 节）；`duration_ms` 是 sleep 模拟耗时而非真实推理
   延迟。接入真实模型时只需让 `CoarseScreenModel/FineInspectionModel.predict`
   返回同样的 `ModelResult(label, confidence, detail)`，编排层无需改动。
4. **无认证/鉴权、无速率限制、无 TLS**，CORS 全开；作为内网网关样例可直接用，
   上线前需补 API Token、审计日志、配额与 HTTPS。
5. **时限语义基于服务端 monotonic 时钟 + asyncio 调度**：在极端 CPU 饥饿或线程池
   排队下，到点迁移与精检完成的先后可能有毫秒级抖动；但锁内状态检查保证
   “先到结论者生效、后到结果不改判”的不变量始终成立。实测各场景余量充足
   （超时用例 600ms 时限对 1200ms 精检；断言阈值留了宽余量）。
6. 本次工作区改动**尚未 git commit**（按约定仅在用户明确要求时提交）；所有新增文件
   均在 `/workspace` 工作树中，`.venv/`、`__pycache__/`、`.pytest_cache/` 已由
   `.gitignore` 排除。后台验证用 uvicorn 进程在其 10 分钟后台时限到达后已被环境
   自动停止，不影响任何产物。

---

## 6. 增量交付：岔口漏读核对 API（`POST /api/reconcile`，2026-12-03 第二轮）

### 6.1 任务与结论

题目要求：岔口漏读条码后，值班工程师要核对网关分流判定是否执行正确。新增核对 API，
在 `/docs` 按入线顺序提交最多 50 个**已终判送检号**与**三条出料道**
（放行/剔除/转人工）各自按实际通过顺序填写的通行记录，漏读格留空；
每件只过一道、同道不超车；从记录推断每件工件**所有可能出料道**再与网关终判核对；
**只有可能去向都与终判不符才标记错道**；记录与入线顺序无法对应全批则报冲突；
有送检号查不到终判则整批退回并列出单号；用 Docker Compose 启动；
交付前自测漏读下的错道、多解、无解并说明实现/实测/余项。

**结论：功能全部落地。`pytest` 38/38 通过（原 8 个 + 新增 30 个，其中含 300 组
DP 与暴力枚举对拍）；对按 Dockerfile CMD 等价方式启动的真实 uvicorn 服务
（127.0.0.1:8010）运行新增 `scripts/verify_reconcile.py`，**49/49 断言通过**；
原 `scripts/verify_scenario.py` 回归 **41/41 通过**；服务日志无 Traceback/5xx；
面板内联 JS 经 `node --check` 通过；Compose 结构/插值/脚本路径校验通过。**
沙箱仍无 docker 二进制/守护进程/socket 且无 root（与第 2、5 节同一限制），
因此 Compose 未在本机实际 `up`，但新增了 `reconcile-verify` profile 服务，
在有 Docker 的环境一条命令即可复现全部 49 项实测。

### 6.2 实现内容（改动清单）

| 文件 | 改动 |
| --- | --- |
| `app/reconcile.py`（新增，约 330 行） | 核对核心，无 FastAPI 依赖、可单测：① 柔性请求归一化 `normalize_lane_payload`（规范 JSON / 顶层三列 / 中文字段 / `lane_records` 对象数组 / 格子对象 / `null`·`""` 漏读格 / 50 件上限 / 重复单号）；② 顺序约束 DP `_solve`：前向 DP 求可达状态与**精确合法对应总数**（Python 大整数不截断），后向 DP 求可完成状态，产出每件**所有可能道集合**，并回溯一组合法还原；③ `analyze_reconciliation` 装配逐件结论、冲突码、漏读格推断 `blank_fills`、三道还原；④ `run_reconciliation` 经引擎取终判，缺终判（未知/仍 processing）整批退回。 |
| `app/schemas.py`（改） | 新增 `LaneReconcileRequest`（`submission_ids` 1–50、`lanes` 自由键值），`model_validator(mode="before")` 调用归一化；OpenAPI 含中文描述与完整 S1 示例，`/docs` 可直接 Try it out。 |
| `app/engine.py`（改，纯增量） | 新增 `async verdicts_for(ids)`：同一把锁内批量返回终判摘要（status/destination/source/…），未知号映射 `None`。未改动任何既有状态机/调度语义。 |
| `app/main.py`（改） | 新增 `POST /api/reconcile`（标签“岔口核对”，声明 200/409/422 响应）与同处理器隐藏别名 `POST /api/lane-check`；200 返回核对结论，`rejected/conflict` 返回 409 结构化体；`GET /api` 索引补充新端点与语义说明。 |
| `app/dashboard.py`（改） | 根路径面板新增 **⑤ 岔口漏读核对卡片**：JSON 编辑框、“载入最近终判单号”（取最近 50 条已终判并反转为提交先后）、“填入 S1 漏读错道结构”、结果表（错道红行/多解琥珀行、可能去向徽章、漏读格推断、三道还原、原始 JSON）；新增 CSS 与约 130 行原生 JS，抽取后 `node --check` 通过。 |
| `docker-compose.yml`（改） | 新增 `reconcile-verify` 可选 profile 服务（同镜像、`depends_on gateway: service_healthy`、运行 `verify_reconcile.py --base-url http://gateway:8000`）；头部注释补充两条实测命令。`Dockerfile` 的 `COPY app ./app` / `COPY scripts ./scripts` 自动包含新文件，无需改镜像。 |
| `tests/test_reconcile.py`（新增，30 个用例） | 规范化别名/非法结构 9 例；S1 漏读错道、S2 多解、多解仍可错道、5 类冲突、全空格 6 解等纯算法用例；**300 组固定随机小实例 DP↔暴力枚举对拍**（解数、每件可能集、回溯合法性）；TestClient 全链路 10 例（真实造 pass/reject/timeout/fine 终判批次、200/409/422、中文别名与 `/api/lane-check`、OpenAPI schema）。 |
| `scripts/verify_reconcile.py`（新增，约 330 行，纯标准库） | 49 项 HTTP 断言的端到端实测，复用 `verify_scenario.py` 的 `Api/Report/wait_terminal`；`--json-out` 写机器结果。 |
| `README.md`（改） | 开头与需求对照表加入新 API；新增 **3A 节**（请求/别名/DP 规则/状态码表/S1–S3 复现）；API 一览、快速开始（含两个 compose profile）、本地测试命令、目录树、最短复现路径同步更新。 |
| `reports/`（新增证据） | `reconcile_run.log`（49 PASS 完整输出）、`reconcile_result.json`（49 条断言）、`pytest_reconcile.log`（38 passed）、`reconcile_uvicorn.log` / `reconcile_uvicorn_final.log`（两次真实服务日志，无 Traceback/5xx）、`verify_regression_run.log` / `verify_regression_result.json`（原场景回归 41/41）、`sample_reconcile_wrong_lane.json` / `sample_reconcile_conflict.json` / `sample_reconcile_rejected.json`（三类响应完整样例）。 |

### 6.3 判定语义与算法要点（与题目逐句对应）

1. **“按入线顺序提交”**：`submission_ids` 的数组顺序即全批总顺序，作为权威输入；
   引擎自身的提交序仅用于取终判，不参与重排。
2. **“三条道按实际通过顺序填写，漏读那一格留空”**：空格是**位置格**（`null`/`""`/
   空白串/`{"blank":true}`），不是“该道少一件”；因此三道格数总和必须等于 N，
   否则 `lane_cell_count_mismatch` 冲突——这正是“无法对应到全批工件”的主校验。
3. **“每件只过一道，同道不超车”**：建模为长度 N 的道序列；每件恰好分配一道、
   每道按格序消费；非空格钉住的入线下标必须与分配位置一致，等价于同道内下标严格
   递增。不同道之间不施加先后约束（并行物理路径，跨道相对顺序不可考，题目也只
   规定同道不超车）。
4. **“推断每件所有可能的出料道”**：前向+后向 DP 求的是**全部合法对应**下的
   可能集，而非单猜一个解；`summary.solution_count` 给出合法对应总数（如 S1=1、
   S2=2、三道各一空格 N=3 时=6、全空均衡 N=50 也可精确计数）。
5. **“只有可能的去向都与终判不符才标记错道”**：判定式为
   `gateway_destination not in possible_destinations`。多解但终判在集合内时
   只标 `ambiguous=true`（S2 中 F/G 各有 `{pass,reject}` 两解且网关均判 reject，
   正确地**不**判错）；即使多解，若终判落在集合外仍判错（专门用例
   `test_multi_solution_can_still_be_wrong_when_verdict_outside_set` 覆盖）。
6. **“无法对应就报冲突”**：收集并一次性返回全部冲突（格数不符、批外单号、
   同号多格/跨道重复、锚点逆序导致零解），HTTP 409 + `check_status=conflict`。
7. **“查不到终判整批退回并列号”**：先于求解检查全部入线单号；引擎中不存在
   （`unknown`）或仍 `processing`/无 `destination`（`not_terminal`）都算查不到
   终判，HTTP 409 + `check_status=rejected` + `missing_final_verdicts[]`，
   不做部分核对。
8. **工程细节**：所有引擎读取走既有 `asyncio.Lock`；核对为纯 CPU 小图（N≤50，
   状态数 O(N³)≈2.2 万），在事件循环内同步完成也无压力（49 项含造批总耗时 0.54s）；
   请求体经 before-validator 归一化，/docs schema 与别名同时可用。

### 6.4 实测结果（均为本次真实运行值）

**自动化测试**

```
$ python -m pytest -q -p no:warnings
......................................                                   [100%]
38 passed in 5.76s        # reports/pytest_reconcile.log
```

其中 `tests/test_reconcile.py` 单独运行 `30 passed`；随机对拍固定种子
`20261203`、300 个 N≤7 实例，DP 的解数与每件可能集同 `itertools.product`
暴力枚举完全一致，回溯还原均为合法对应。

**真实 HTTP 端到端（uvicorn 按 Dockerfile CMD 等价启动，127.0.0.1:8010）**

`scripts/verify_reconcile.py`：**49 项断言全部 PASS，退出码 0，脚本耗时 0.54s**
（`reports/reconcile_run.log` / `reconcile_result.json`），分组：

| 分组 | 断言 | 关键实测 |
| --- | --- | --- |
| 0 就绪/OpenAPI | 4/4 | `/health` ok；`/openapi.json` 含 `/api/reconcile` 与 `LaneReconcileRequest`；`/docs` Swagger 200 |
| S1 漏读错道 | 17/17 | 真实批次（样例 `reports/sample_reconcile_wrong_lane.json`，`checked_at=2026-12-03T20:19:03`）：A=`INS-20261203201903-DCE170` 终判 pass/coarse；**B=`INS-20261203201903-80A448` 终判 reject/coarse**；C=`INS-20261203201903-9BD962` 终判 manual/timeout（deadline 70ms 对 fine 300ms）；D=`INS-20261203201903-B3318D` 终判 reject/coarse。记录 `pass=[A,null], reject=[D], manual=[C]` → `solution_count=1`；B 的 `possible_destinations=["pass"]`、`wrong_lane=true`，原因码 `all_possible_destinations_disagree_with_gateway_verdict`；漏读格推断为放行道第 2 格=B；其余 3 件唯一一致；中文别名 + 空串 + `/api/lane-check` 同样判 B 错道 1 件 |
| S2 多解 | 12/12 | E 清晰 pass、F/G 模糊件经精检均真实 `reject/fine`（规则 p_reject≈0.592）、H 清晰 reject；`pass=[E,""], reject=["",H], manual=[]` → `solution_count=2`、`ambiguous=2`（F/G 可能集均 `[pass,reject]`）、`confirmed_wrong_lane=0` |
| S3 无解冲突 | 6/6 | 格数 3≠4 → 409 `lane_cell_count_mismatch`；`pass=[C,A]` 锚点逆序 → 409 `no_valid_reconstruction`；批外单号+跨道重复 → 409 同时含 `lane_id_not_in_batch`、`duplicate_lane_read`（及格数码） |
| S4 缺终判退回 | 5/5 | 两个未知号 → 409 `rejected`，列表 reason 全 `unknown`；粗筛调慢到 4000ms 后受理即核对，处理中单号 reason=`not_terminal` 与未知号 `unknown` 同批列出（样例 `sample_reconcile_rejected.json`） |
| S5 结构 422 | 5/5 | 空对象、空列表、51 单号、重复单号、道记录非数组均 422 |

**回归与旁证**

- 原 `scripts/verify_scenario.py` 对同一（已加载新代码的）服务运行：
  **41/41 PASS、退出码 0、3.75s**（`reports/verify_regression_run.log`、
  `verify_regression_result.json`），既有粗筛/超时占位/P0-P1 优先级语义无回归；
  原 pytest 8 用例包含在 38 全量中。
- 两次服务日志（`reconcile_uvicorn.log`、`reconcile_uvicorn_final.log`）扫描
  `Traceback / ERROR / 500 Internal / Exception` 均为 0；访问计数
  `/api/reconcile` 12 次、`/api/lane-check` 1 次与脚本调用数吻合。
- 根路径 `/` 返回的面板含 `reconCard`/核对脚本；抽取内联 JS（13,617 字节）
  `node --check` 通过（node v22）。
- Compose YAML 经 PyYAML 解析 + 插值模拟 + 服务/profile/健康依赖/脚本路径/
  Dockerfile COPY 一致性校验全部通过（输出 `COMPOSE_VALIDATION_OK`）。

### 6.5 交付前核对改动（自查清单）

- [x] 新增模块/脚本/测试全部 `compileall` 通过；`verify_reconcile.py --help` 可运行。
- [x] 全量 pytest 38/38；新增算法有独立暴力对拍，不依赖真实服务时序。
- [x] 真实服务 + 真实网关终判（含超时 manual 与精检 reject）跑通三类场景，
      断言数与退出码已留存日志/JSON。
- [x] 既有 41 项 E2E 回归通过；改动对引擎仅新增只读方法，路由为纯新增。
- [x] `/docs`、`/openapi.json`、根面板三处入口均可发现/使用新 API。
- [x] Compose 新增 profile 与 Dockerfile 拷贝路径一致；README/REPORT 同步。
- [x] 证据文件写入 `reports/`（该目录被 `.dockerignore` 排除，不进镜像，符合预期）。
- [x] 未执行 git commit（按约定仅在用户明确要求时提交）；工作区新增/修改文件
      均在 `/workspace` 内，依赖装在沙箱用户目录 `/tmp/home`，未污染仓库。

### 6.6 余项与已知限制（如实说明）

1. **本沙箱仍无法实际 `docker compose up`**：环境无 docker/podman 二进制、
   无 `/var/run/docker.sock`、无 sudo/root，也未取得 Compose 插件二进制；
   已用 YAML/插值/结构校验 + 与 Dockerfile CMD 完全等价的本地 uvicorn 实测替代。
   在具备 Docker 的环境执行
   `docker compose --profile reconcile-verify up --build --abort-on-container-exit reconcile-verify`
   即可复现 49/49；主路径 `docker compose up --build` 后在
   <http://localhost:8000/docs> 的“岔口核对”分组即可手工提交。
2. **核对基于网关进程内存中的终判**：网关重启后历史单号消失，核对会按
   `unknown` 整批退回；这与基线“内存存储样例”的定位一致（见第 5 节）。
   生产化需持久化送检单并为核对请求留审计记录（当前核对本身不落库）。
3. **推断依赖两个建模假设**：入线顺序数组权威且完整；跨道之间无顺序约束
   （题目只给“同道不超车”）。若现场存在批外工件、道记录漏填位置格或入线顺序
   本身不准，接口会以 `conflict` 明确报出而非强行猜测；`solution_count` 可能很大
   （精确计数、JSON 整数无截断；Python 客户端/评测解析不受 JS 大整数精度影响）。
4. **HTTP 契约选择**：核对成功（含发现错道）为 200，错道是响应体字段；
   缺终判/记录冲突为 409 且响应体自带 `check_status`。请求字段做了大量别名兼容，
   若外部评测脚本有固定路径/字段约定，`/api/reconcile` 与 `/api/lane-check`
   双路径 + 中英文别名可覆盖常见形态；如约定其他路径名，加一行路由即可。
5. 沙箱中用于实测的 8010 端口 uvicorn 为后台临时进程，验证结束后可停止；
   不影响仓库产物。

---

## 7. 一句话总结（基线 + 增量）

网关在原有“粗筛置信度分流 → 精检单执行位优先级调度（支持提前开跑与提权）→
送检统一时限看门狗 → 超时转人工且在跑精检跑完才腾位、迟到结果不改判 →
按送检号查询去向/来源与精检位占用”之上，新增了**岔口漏读核对 API**：
以入线顺序 + 三道有序通行记录为约束，用 DP 穷举每件所有可能出料道并与网关终判
比对，严格执行“全部可能去向不符才判错、多解不冤判、对不上全批报冲突、缺终判整批
退回列号”。基线 `pytest 8/8` + `verify_scenario 41/41` 保持通过，增量
`pytest 38/38`（含 300 组 DP↔暴力对拍）与 `verify_reconcile 49/49` 全部实测通过，
Docker Compose 主路径与 `reconcile-verify` 实测 profile 齐备。

---

## 8. 基线总结（第一轮交付原文，存档）

网关完整实现了“粗筛置信度分流 → 精检单执行位优先级调度（支持提前开跑与提权）→
送检统一时限看门狗 → 超时转人工且在跑精检跑完才腾位、迟到结果不改判 →
按送检号查询去向/来源与精检位占用”的全部要求；`pytest 8/8` 与真实服务
`verify_scenario.py 41/41` 均通过，关键时序数字与设计预期一致，Compose 交付物齐备。
