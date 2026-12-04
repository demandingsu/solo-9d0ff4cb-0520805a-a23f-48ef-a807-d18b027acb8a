# 计算题扣分复核服务

学生带着前一步算错的数继续做题时，同一处错误只在上游扣一次。本服务用 FastAPI + SQLite
实现扣分复核：录题、建判定、改错误码、试算、发布成绩单；成绩单出单后不可变，旧单号永久可查。

**本次新增"全班同题批量发分"**：`POST /reports/batch` 一次接收同题每位考生一份判定 ID，
整批只用 **1 个 SQLite 写事务**出单（逐人发 N 份要用 N 个）；正式出单时按每位考生**最后入库
的判定**核对，有新版先入库就**整批退回并列出过期 ID**；批内数据有误或写入失败时**一张新单都
不出**；发分期间旧单照查，整批新单在列表中一起出现；成功后返回各考生新单号，凭单号可查该版
分数与扣分依据；单人发分接口原样保留。

## 启动

```bash
docker compose up --build
# 打开 http://localhost:8000/docs 即可试算、单人发分、批量发分、查单
```

本地无 Docker 时（本交付环境即是如此，见文末"余项"）：

```bash
pip install -r requirements.txt
cd app && uvicorn main:app --host 0.0.0.0 --port 8000
```

SQLite 库文件默认在 `./data/review.db`（compose 已挂载该目录到 `/data`），可用环境变量
`DB_PATH` 改。仓库自带演示脚本会对已启动的服务走完整流程：

```bash
python3 scripts/demo_batch.py http://127.0.0.1:8000
```

## 批量发分（`POST /reports/batch`）

### 请求

```json
POST /reports/batch
Content-Type: application/json

{ "judgment_ids": ["判定ID-考生A", "判定ID-考生B", "判定ID-考生C"] }
```

约束（任一不满足整批拒绝、不写任何单）：

- 列表非空；批内**判定 ID 不重复**；
- 每个 ID 都存在；
- 所有判定属于**同一道题**；
- 每位考生在批内**恰好一份**（不能把同一考生的 v1/v2 都塞进一批）；
- 正式出单时，每个提交的判定必须仍是该 `(题目, 考生)` **最后入库的版本**。

### 成功响应（201，顺序与请求 ID 同序）

```json
{
  "ok": true,
  "problem_id": "bbce8eccaf60",
  "problem_name": "班级批量发分演示题（引用汇合）",
  "count": 5,
  "report_nos": ["RPT-000001", "RPT-000002", "RPT-000003", "RPT-000004", "RPT-000005"],
  "reports": [
    {"report_no": "RPT-000001", "problem_id": "bbce8eccaf60", "examinee": "S01",
     "judgment_id": "e7194a060674", "judgment_version": 1,
     "total_max": 15.0, "total_score": 13.0, "published_at": "2026-12-04T22:57:40+00:00"}
  ]
}
```

随后对每个单号调 `GET /reports/RPT-000001` 即得该版总分与**逐步扣分依据**
（含每个错误码是本步扣还是沿引用豁免、豁免时的扣分出处），快照内容与单人发分完全同构。

### 错误响应（均为整批拒绝）

| 状态 | `detail.error` | 关键字段 | 触发条件 |
| --- | --- | --- | --- |
| 404 | `judgment_not_found` | `missing_judgment_ids` | 有判定 ID 不存在 |
| 422 | `duplicate_judgment_ids` | `duplicate_judgment_ids` | 批内同一 ID 出现多次 |
| 422 | `mixed_problems` | `problem_ids` | 判定分属多道题 |
| 422 | `duplicate_examinee` | `duplicate_examinees[].judgment_ids` | 同一考生在批内有多份判定 |
| 422 | （FastAPI 校验） | 标准 validation 列表 | 空列表 / 缺 `judgment_ids` |
| **409** | **`stale_judgments`** | **`stale_judgment_ids`、`stale[]`** | **有考生的判定已被新版先入库取代** |
| 500 | `batch_write_failed` | `reason` | 事务内写入失败（已回滚） |

409 的 `stale[]` 逐项给出过期明细，便于老师换最新 ID 重发：

```json
{
  "detail": {
    "error": "stale_judgments",
    "message": "批次中存在不是各考生最后入库版本的判定：有新版已先入库，整批退回，未出任何新单。……",
    "stale_judgment_ids": ["42f2299e8471"],
    "stale": [
      {
        "submitted_judgment_id": "42f2299e8471",
        "problem_id": "b4fff94bd5b9",
        "examinee": "S03",
        "submitted_version": 1,
        "latest_judgment_id": "27e1d84fcf63",
        "latest_version": 2
      }
    ]
  }
}
```

另有别名路由 `POST /judgments/batch-publish`，请求/响应/错误与 `/reports/batch` 完全一致，
方便沿用"判定域"路径的调用方。

### 事务、原子性与并发核对（实现要点）

- 所有入参校验和扣分计算都在事务外完成；数据层 `db.insert_reports_batch` 在全局
  `threading.RLock` 内完成两件事：① 用 `SELECT ... ORDER BY rowid DESC` 取每位考生
  **最后入库**的判定并与提交 ID/版本核对，任一过期即抛 `BatchStaleError`（此时尚未执行
  任何 INSERT）；② 全部有效后，把每单的 `INSERT reports` + 回填 `RPT-xxxxxx` 的 UPDATE
  放入**同一个 SQLite 写事务**，最后只 `commit()` 一次；任意异常 `rollback()` 后抛出。
- 改判 `db.insert_revision` 也在同一把锁内分配 `MAX(version)+1` 并插入，judgments 上另有
  `UNIQUE(problem_id, examinee, version)` 兜底；因此"批量核对 + 整批写入"与"并发改判"
  不会交错出半批或同版本。
- 进程内单连接 + 锁串行化所有读写；批量事务极短且原子提交：提交前旧单照常可查，提交后
  整批新单在 `GET /reports`（按 id 排序）中连续一起出现。
- 单人 `POST /judgments/{id}/publish` 代码路径与响应保持不变（仍是一单一个写事务）。

### 在 /docs 里演示

1. `docker compose up --build`（或本地 `uvicorn main:app`）后开 `http://localhost:8000/docs`；
2. 先 `POST /problems` 录题，再对全班每位考生 `POST /judgments` 建判定（也可直接跑
   `python3 scripts/demo_batch.py` 自动完成 0–8 步）；
3. 展开 **POST /reports/batch** → Try it out → 填入 `{"judgment_ids": [...]}` → Execute，
   看到 201 与各考生 `RPT-` 单号；
4. 用 **GET /reports/{report_no}** 查该版分数和逐步依据；用 **GET /reports?problem_id=**
   看到整批连续出现；
5. 对其中一人 `POST /judgments/{id}/revise` 改判，再用旧 ID 调一次批量接口，即见 409 与
   过期 ID 列表；换成响应里的 `latest_judgment_id` 重发即成功。

curl 速览：

```bash
curl -s http://localhost:8000/reports/batch \
  -H 'Content-Type: application/json' \
  -d '{"judgment_ids":["<jid1>","<jid2>","<jid3>"]}' | python3 -m json.tool
curl -s http://localhost:8000/reports/RPT-000001 | python3 -m json.tool
curl -s 'http://localhost:8000/reports?problem_id=<pid>' | python3 -m json.tool
```

## 扣分规则（app/compute.py）

- 一道题录入：各步满分 `steps`、默认引用关系 `refs`（步骤 → 实际引用的前序步骤）、
  扣分规则 `rules`（错误码 → 扣分值）。引用只能指向前序步骤，天然无环。
- 一份判定录入：考生标识 + 各步错误码 `entries`；可选 `refs_override` 覆盖默认引用
  （学生实际引用与标准结构不同的时候用）。
- 逐步判定每个错误码：
  - 沿引用（可传递）**找不到**上游同码错误 → 在本步按码扣分；
  - **找得到** → 本步免扣这笔，并列出能追到的各个**扣分出处**——即上游中同码且自身
    未被豁免的步骤（这笔分真正被扣的地方）。引用汇合时多条路径追到同一出处只列一次；
    两条独立支路各自起源同码错误时，两个出处都列出。
- 每步合计扣分封顶该步满分；总分 = Σ(步骤满分 − 步骤扣分)。

## 接口（/docs 可全部试算、发分）

| 方法/路径 | 说明 |
| --- | --- |
| `POST /problems` | 录题（满分/引用/扣分规则） |
| `GET /problems/{id}` | 看题 |
| `POST /problems/{id}/trial` | 试算，不落库 |
| `POST /judgments` | 建判定 v1（录各步错误码） |
| `POST /judgments/{id}/revise` | 改判：改错误码，生成新版本（引用沿用 v1；版本号锁内分配） |
| `GET /judgments?problem_id=&examinee=` | 改判历史（各版本） |
| `GET /judgments/{id}` | 看某版判定（含试算预览） |
| `POST /judgments/{id}/trial` | 按该版判定试算 |
| `POST /judgments/{id}/publish` | **单人发分**：按当时生效的一整份判定快照出单（照常使用） |
| **`POST /reports/batch`** | **批量发分：同题判定 ID 列表（每位考生一份），整批一个写事务；过期整批退回并列 ID** |
| `POST /judgments/batch-publish` | 批量发分别名，契约同 `/reports/batch` |
| `GET /reports/{report_no}` | 凭单号查成绩（含逐步扣分依据，旧单号照查） |
| `GET /reports?problem_id=&examinee=` | 成绩单列表（按出单 id 排序；批量新单整批连续出现） |
| `GET /health` | 健康检查 |

判定按 `(题目, 考生)` 版本化，改判只新增版本不改旧版；单人/批量发分都把该版判定的 entries、
生效引用、扣分规则和计算结果整体快照进 `reports.detail`，之后改判、再发分都不影响旧单。

## 数据模型（SQLite）

- `problems(id, name, payload JSON, created_at)` — 题目结构。
- `judgments(id, problem_id, examinee, version, entries JSON, refs_override JSON?, note, created_at)` — 版本化判定；
  索引 `(problem_id, examinee)` 与唯一索引 `(problem_id, examinee, version)`。
- `reports(id INTEGER AUTOINCREMENT, report_no UNIQUE, judgment_id, problem_id, examinee,
  judgment_version, total_max, total_score, detail JSON, created_at)` — 不可变成绩单，
  单号 `RPT-000001` 按自增 id 生成；批量的 N 行在同一事务内连续插入，故同批单号连续、
  列表中相邻。

## 自测与实测结果

测试脚本：

```bash
python3 scripts/selftest.py                       # 基线 32 项：计算引擎/改判/快照/校验（进程内临时库）
python3 scripts/selftest.py http://127.0.0.1:8000 # 同上，打实起的服务
python3 scripts/batch_selftest.py                 # 批量专项 116 项（进程内；含事务计数与故障注入）
python3 scripts/batch_selftest.py http://127.0.0.1:8000  # 批量专项 95 项（黑盒 + 线程竞态）
python3 scripts/demo_batch.py http://127.0.0.1:8000        # /docs 同款端到端演示
```

本环境用独立 venv（Python 3.11.2，fastapi 0.165.1 / pydantic 2.14.4 / httpx 0.29.0）实测，
结果如下（均为本次交付时真实运行输出）：

- **基线无回归**：`scripts/selftest.py` 进程内 **32/32 通过**；对实起 uvicorn
  （`uvicorn main:app --host 127.0.0.1 --port 8621`，临时库）URL 模式 **32/32 通过**。
  原场景 A–E（引用汇合出处去重、独立双出处+封顶、改判重发与旧单逐字不变、refs_override、
  422/409/404 校验）全部保持。
- **批量专项全过**：`scripts/batch_selftest.py` 进程内 **116 项断言全过**；同一脚本 URL 模式
  打实起服务 **95 项全过**（URL 模式不含仅进程内可做的 trace 计数与故障代理注入）。
- **写事务次数（本次新增的核心核对）**：脚本用 SQLite `set_trace_callback` 统计真实事务
  边界，在同一库上测 4 位考生——逐人 `POST /judgments/{id}/publish` 4 次，窗口内
  **COMMIT=4（4 个写事务）**；随后 `POST /reports/batch` 一次发 4 人，窗口内
  **COMMIT=1（1 个写事务）**。进程内整轮 trace 汇总 `BEGIN=105 COMMIT=104 ROLLBACK=1`，
  唯一一次 ROLLBACK 来自下面的故障注入用例，边界账吻合。
- **批内写入失败零出单**：用连接代理在 3 人批次的**第 2 条 `INSERT INTO reports`** 注入
  `sqlite3.OperationalError("injected failure: disk I/O error")`：接口返回 **500
  `batch_write_failed`**；trace 记录 **ROLLBACK**；该题 `reports` 列表与
  `SELECT COUNT(*)` 均为 **0**；恢复真实连接后单人发分 F1 → 201（13 分），批量发 F2/F3
  → 201（2 单），该题最终恰 3 单、单号唯一无残留。
- **并发改判**：专项脚本起真实线程，在同一栅栏释放后让"批量发 4 个 v1 ID"与"把第 1 位考生
  改判为 v2"并发；用 100ms 先发偏移稳定覆盖两种锁顺序，共 **8 轮（进程内与 URL 模式各跑
  一轮 8 次）**：4 轮批量先持锁完成 → **201**，且第 1 位考生的新单严格按提交的 v1 ID
  出单、列表恰为旧单+本批 4 单（DB 直查 5 张）；4 轮改判先入库 → **409 `stale_judgments`**，
  `stale_judgment_ids` 恰为被改考生的 v1 ID、明细指向并发写入的 v2，列表只剩竞态前的旧单
  （DB 直查 1 张，无半批）。另有 reader 线程在每轮竞态期间反复 `GET` 那张旧单号：
  **全部 200 且分数始终不变（13.0）**。
- **/docs 与端到端演示**：在 8000 端口以 Dockerfile 同款入口 `uvicorn main:app
  --host 0.0.0.0 --port 8000`、`DB_PATH=/workspace/data/review.db`（等价 compose 的
  `./data:/data` 挂载）实起服务；`GET /docs` → **200**，`/openapi.json` 版本 **1.1.0**，
  含 `POST /reports/batch` 与 `/judgments/batch-publish` 及 `BatchPublishIn`
  （`judgment_ids` minItems=1）模型。`scripts/demo_batch.py` 全程退出码 0，关键实测：
  - 全班 5 人一批 → **201**，返回 `RPT-000001..RPT-000005` 且与请求 ID 同序，客户端实测
    往返约 **14.3 ms**；五人分数 13/15、13/15、12/15、13/15、14/15。
  - `GET RPT-000004`（S04 四步全错码 X）依据正确：步骤1 X 本步扣 2；步骤2/3/4 的 X
    全部 exempt、出处汇合去重后均为 `[1]`，总分 13/15。
  - 列表中本批 5 单下标 `[0,1,2,3,4]` 连续一起出现，`published_at` 同秒。
  - 把 S03 改判 v2（`27e1d84fcf63`）后用全班 5 个旧 v1 ID 发批 → **409**，
    `stale_judgment_ids=['42f2299e8471']`，明细 `S03 提交 v1 42f2299e8471 已被 v2
    27e1d84fcf63 取代`；退回后列表仍是原来 5 单。
  - 改用最新 ID 重发 → **201** `RPT-000006..RPT-000010`（S03 为 `RPT-000008` v2=12）；
    旧单 `RPT-000003`（v1）仍可查、快照不变；单人 `POST /judgments/{S01-id}/publish`
    照常出 `RPT-000011`。
  - 直接查 SQLite：演示库 `reports` 11 行 / `judgments` 6 行，`journal_mode=delete`，
    各单 `detail` JSON 含 `entries/refs_effective/rules/total_max/total_score/steps`。

## 交付前核对

- 改动文件：`app/models.py`（新增 `BatchPublishIn`）、`app/db.py`（批量单事务写入、
  锁内最后版本核对、`BatchStaleError`、原子改判版本分配、唯一版本索引、读串行化与
  busy_timeout）、`app/main.py`（`POST /reports/batch` + 别名、共用快照/视图构造、
  改判走原子版本分配、OpenAPI 1.1.0）、`README.md`（本文件）。
- 新增文件：`scripts/batch_selftest.py`（批量专项自测，进程内/URL 双模式）、
  `scripts/demo_batch.py`（/docs 同款端到端演示）。
- 未改动：`app/compute.py`（扣分引擎纯函数不变）、`scripts/selftest.py`（原 32 项）、
  `Dockerfile`、`docker-compose.yml`、`requirements.txt`、`.gitignore`、`.dockerignore`。
- 所有测试均在临时库或 `/tmp` 验证库运行；仓库内仅 `data/review.db`（服务默认数据目录、
  已被 `.gitignore` 忽略，内容为上面的演示数据）与运行时 `__pycache__`（同样被忽略，
  交付前已清理过一轮）；依赖装在 `/tmp/review-venv`，未写入仓库。
- 未执行 git commit（按约定留待确认）；改动均在工作区。

## 未完成项 / 说明

- **本沙箱没有 Docker/Podman/containerd，也没有 `/var/run/docker.sock`，
  `docker compose up` 未能实际执行**；`docker-compose.yml` 已通过 YAML 解析与
  构建上下文/Dockerfile 路径核对，且 Dockerfile 的启动命令
  `uvicorn main:app --host 0.0.0.0 --port 8000`（WORKDIR `/app`、`DB_PATH=/data/review.db`）
  已用同一入口在本机实起并跑完两套自测与演示。建议在有 Docker 的机器上执行
  `docker compose up --build` 后照 README"/docs 里演示"一节复验一次。
- 无鉴权：复核员身份、操作审计未做，公网部署需自行加网关/认证。
- 题目录入后不可改（改动会影响已发成绩的语义）；如需改题请新建题目。
- 改判只能改错误码，引用覆盖沿首次判定；若要改"实际引用"，目前需换考生标识重建判定。
- 单库单连接 + 进程内锁，适合单实例/单容器；多 uvicorn worker 或多实例下写互斥主要靠
  SQLite 锁（已加 `busy_timeout` 与版本唯一索引），高并发场景建议换 WAL 或外部数据库。
- 列表接口未分页；批量接口未设硬性条数上限（按一个班的规模设计，超大批次建议调用方分段）。
