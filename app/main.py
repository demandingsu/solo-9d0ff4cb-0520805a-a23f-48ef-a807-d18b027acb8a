"""计算题扣分复核服务。

流程：录题（满分/引用/扣分规则） -> 建判定（各步错误码） -> 改错误码/试算
-> 发布成绩单（单人 `POST /judgments/{id}/publish`，或同题全班一次
`POST /reports/batch` 整批一个写事务出单）；成绩单出单后不可变，旧单号永久可查。
"""

import sqlite3
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import RedirectResponse

import compute
import db
from models import BatchPublishIn, JudgmentCreate, ProblemCreate, ReviseIn, TrialIn


@asynccontextmanager
async def lifespan(app):
    db.init_db()
    yield


app = FastAPI(
    title="计算题扣分复核",
    version="1.1.0",
    description=(
        "沿步骤引用追同码错误：追得到则本步免扣并列出扣分出处（同一出处只列一次），"
        "追不到则本步扣分；每步最多扣满该步分值。判定版本化，成绩单出单后不可变。"
        "批量发分 `POST /reports/batch` 接收同题每位考生一份判定 ID，整批一个 SQLite "
        "写事务；任一判定不是各考生最后入库版本则整批退回并列出过期 ID；"
        "批内有误或写入失败时一张新单都不出。"
    ),
    lifespan=lifespan,
)


@app.get("/", include_in_schema=False)
def root():
    return RedirectResponse("/docs")


# ---------------- 题目 ----------------

@app.post("/problems", status_code=201, summary="录入题目（各步满分/引用/扣分规则）")
def create_problem(body: ProblemCreate):
    payload = {
        "steps": [s.model_dump() for s in body.steps],
        "refs": {str(k): v for k, v in body.refs.items()},
        "rules": body.rules,
    }
    err = compute.validate_problem(payload)
    if err:
        raise HTTPException(422, err)
    pid = db.insert_problem(body.name, payload)
    return {"id": pid, "name": body.name, **payload}


@app.get("/problems/{problem_id}", summary="查看题目")
def get_problem(problem_id: str):
    p = db.get_problem(problem_id)
    if not p:
        raise HTTPException(404, "题目不存在")
    return {"id": p["id"], "name": p["name"], "created_at": p["created_at"], **p["payload"]}


@app.post("/problems/{problem_id}/trial", summary="试算（不落库）")
def trial(problem_id: str, body: TrialIn):
    p = db.get_problem(problem_id)
    if not p:
        raise HTTPException(404, "题目不存在")
    err = compute.validate_entries(p["payload"], body.entries, body.refs_override)
    if err:
        raise HTTPException(422, err)
    return compute.compute(p["payload"], body.entries, body.refs_override)


# ---------------- 判定 ----------------

def _judgment_view(j, with_preview=True):
    out = {
        "id": j["id"],
        "problem_id": j["problem_id"],
        "examinee": j["examinee"],
        "version": j["version"],
        "entries": j["entries"],
        "refs_override": j["refs_override"],
        "note": j["note"],
        "created_at": j["created_at"],
    }
    if with_preview:
        p = db.get_problem(j["problem_id"])
        out["preview"] = compute.compute(p["payload"], j["entries"], j["refs_override"])
    return out


@app.post("/judgments", status_code=201, summary="建立判定 v1（录入各步错误码）")
def create_judgment(body: JudgmentCreate):
    p = db.get_problem(body.problem_id)
    if not p:
        raise HTTPException(404, "题目不存在")
    if db.latest_version(body.problem_id, body.examinee) > 0:
        raise HTTPException(409, "该考生此题已有判定，请用 /judgments/{id}/revise 改判")
    err = compute.validate_entries(p["payload"], body.entries, body.refs_override)
    if err:
        raise HTTPException(422, err)
    jid = db.insert_judgment(
        body.problem_id, body.examinee, 1, body.entries, body.refs_override, body.note
    )
    return _judgment_view(db.get_judgment(jid))


@app.get("/judgments/{judgment_id}", summary="查看某版判定（含试算预览）")
def get_judgment(judgment_id: str):
    j = db.get_judgment(judgment_id)
    if not j:
        raise HTTPException(404, "判定不存在")
    return _judgment_view(j)


@app.get("/judgments", summary="列出某考生某题的判定版本（改判历史）")
def list_judgments(problem_id: str = Query(...), examinee: str = Query(...)):
    return [_judgment_view(j, with_preview=False) for j in db.list_judgments(problem_id, examinee)]


@app.post("/judgments/{judgment_id}/revise", status_code=201, summary="改判：改错误码，生成新版本")
def revise_judgment(judgment_id: str, body: ReviseIn):
    old = db.get_judgment(judgment_id)
    if not old:
        raise HTTPException(404, "判定不存在")
    p = db.get_problem(old["problem_id"])
    err = compute.validate_entries(p["payload"], body.entries, old["refs_override"])
    if err:
        raise HTTPException(422, err)
    # 版本号在数据层锁内分配，并发改判不会撞版本
    new_j = db.insert_revision(
        old["problem_id"],
        old["examinee"],
        body.entries,
        old["refs_override"],
        body.note,
    )
    return _judgment_view(new_j)


@app.post("/judgments/{judgment_id}/trial", summary="按该版判定试算（不落库）")
def trial_judgment(judgment_id: str):
    j = db.get_judgment(judgment_id)
    if not j:
        raise HTTPException(404, "判定不存在")
    p = db.get_problem(j["problem_id"])
    return compute.compute(p["payload"], j["entries"], j["refs_override"])


@app.post("/judgments/{judgment_id}/publish", status_code=201, summary="发布成绩单（单人出单，照常使用）")
def publish_judgment(judgment_id: str):
    j = db.get_judgment(judgment_id)
    if not j:
        raise HTTPException(404, "判定不存在")
    p = db.get_problem(j["problem_id"])
    result = compute.compute(p["payload"], j["entries"], j["refs_override"])
    detail = _build_report_detail(p, j, result)
    report_no = db.insert_report(j, result, detail)
    return get_report(report_no)


# ---------------- 批量发分 ----------------

def _build_report_detail(p, j, result):
    """单人/批量共用的成绩单快照内容：判定 + 生效引用 + 规则 + 计算结果。"""
    return {
        "entries": j["entries"],
        "refs_effective": j["refs_override"]
        if j["refs_override"] is not None
        else p["payload"].get("refs", {}),
        "rules": p["payload"].get("rules", {}),
        **result,
    }


def _report_full(r):
    p = db.get_problem(r["problem_id"])
    return {
        "report_no": r["report_no"],
        "problem_id": r["problem_id"],
        "problem_name": p["name"] if p else None,
        "examinee": r["examinee"],
        "judgment_id": r["judgment_id"],
        "judgment_version": r["judgment_version"],
        "published_at": r["created_at"],
        **r["detail"],
    }


def _report_summary(r, problem_name=None):
    return {
        "report_no": r["report_no"],
        "problem_id": r["problem_id"],
        "problem_name": problem_name,
        "examinee": r["examinee"],
        "judgment_id": r["judgment_id"],
        "judgment_version": r["judgment_version"],
        "total_max": r["total_max"],
        "total_score": r["total_score"],
        "published_at": r["created_at"],
    }


@app.post(
    "/reports/batch",
    status_code=201,
    summary="批量发分：同题每位考生一份判定 ID，整批一个写事务出单",
)
@app.post(
    "/judgments/batch-publish",
    status_code=201,
    summary="批量发分别名：同题判定 ID 列表一次出单（同 /reports/batch）",
)
def batch_publish(body: BatchPublishIn):
    """全班同题一次发分。

    - 入参 `judgment_ids`：同一题目下的判定 ID，每位考生恰好一份，顺序即返回单号顺序。
    - 正式出单时在数据层锁内按每位考生**最后入库**的判定核对；任一 ID 已被新版
      取代 -> 409 且 `stale_judgment_ids`/`stale` 列出全部过期 ID，整批不写。
    - 批内 ID 缺失/跨题/同考生多份/ID 重复 -> 404/422，整批不写。
    - 写入失败 -> 事务回滚，一张新单都不出（500）。
    - 成功 -> 201，返回各考生新单号；凭单号走 `GET /reports/{report_no}` 查该版
      分数与逐步扣分依据；整批新单在 `GET /reports` 列表中按 id 连续一起出现。
    """
    ids = body.judgment_ids

    # 批内判定 ID 不得重复
    duplicate_ids: list[str] = []
    seen_ids: set[str] = set()
    for jid in ids:
        if jid in seen_ids and jid not in duplicate_ids:
            duplicate_ids.append(jid)
        seen_ids.add(jid)
    if duplicate_ids:
        raise HTTPException(
            422,
            {
                "error": "duplicate_judgment_ids",
                "message": "批次内判定 ID 重复；每位考生只能有一份判定",
                "duplicate_judgment_ids": duplicate_ids,
            },
        )

    # 判定必须都存在
    judgments: list[dict] = []
    missing: list[str] = []
    for jid in ids:
        j = db.get_judgment(jid)
        if j is None:
            missing.append(jid)
        else:
            judgments.append(j)
    if missing:
        raise HTTPException(
            404,
            {
                "error": "judgment_not_found",
                "message": "批次中存在不存在的判定 ID，整批未发分",
                "missing_judgment_ids": missing,
            },
        )

    # 必须同题
    problem_ids: list[str] = []
    for j in judgments:
        if j["problem_id"] not in problem_ids:
            problem_ids.append(j["problem_id"])
    if len(problem_ids) != 1:
        raise HTTPException(
            422,
            {
                "error": "mixed_problems",
                "message": "批量发分只接受同一道题的判定 ID",
                "problem_ids": problem_ids,
            },
        )
    pid = problem_ids[0]

    # 每位考生恰好一份
    first_by_examinee: dict[str, str] = {}
    duplicate_examinees: list[dict] = []
    for j in judgments:
        if j["examinee"] in first_by_examinee:
            duplicate_examinees.append(
                {
                    "examinee": j["examinee"],
                    "judgment_ids": [first_by_examinee[j["examinee"]], j["id"]],
                }
            )
        else:
            first_by_examinee[j["examinee"]] = j["id"]
    if duplicate_examinees:
        raise HTTPException(
            422,
            {
                "error": "duplicate_examinee",
                "message": "批次中同一考生出现了多份判定；批量发分要求每位考生一份",
                "duplicate_examinees": duplicate_examinees,
            },
        )

    p = db.get_problem(pid)
    if p is None:  # 外键约束下不会发生，兜底
        raise HTTPException(404, "题目不存在")

    # 与单人发分完全相同的快照构造（纯计算，在事务外完成）
    prepared = []
    for j in judgments:
        result = compute.compute(p["payload"], j["entries"], j["refs_override"])
        prepared.append(
            {"judgment": j, "result": result, "detail": _build_report_detail(p, j, result)}
        )

    try:
        report_nos = db.insert_reports_batch(prepared)
    except db.BatchStaleError as exc:
        raise HTTPException(
            409,
            {
                "error": "stale_judgments",
                "message": (
                    "批次中存在不是各考生最后入库版本的判定：有新版已先入库，"
                    "整批退回，未出任何新单。请改用 stale.latest_judgment_id "
                    "对应的最新判定重新发批。"
                ),
                "stale_judgment_ids": [s["submitted_judgment_id"] for s in exc.stale],
                "stale": exc.stale,
            },
        )
    except sqlite3.Error as exc:
        # 数据层已 rollback；这里转成 500，保证调用方知道整批未出单
        raise HTTPException(
            500,
            {
                "error": "batch_write_failed",
                "message": "批量写入失败，整批已回滚，未出任何新单；可重试或改用单人发分",
                "reason": str(exc),
            },
        )

    rows = [db.get_report(no) for no in report_nos]
    return {
        "ok": True,
        "problem_id": pid,
        "problem_name": p["name"],
        "count": len(rows),
        "report_nos": report_nos,
        "reports": [_report_summary(r, p["name"]) for r in rows],
    }


# ---------------- 成绩单 ----------------

@app.get("/reports/{report_no}", summary="按单号查成绩单（旧单号仍查得到当时的分数和依据）")
def get_report(report_no: str):
    r = db.get_report(report_no)
    if not r:
        raise HTTPException(404, "成绩单不存在")
    return _report_full(r)


@app.get("/reports", summary="列出成绩单（可按题目/考生过滤；批量新单整批连续出现）")
def list_reports(problem_id: str = None, examinee: str = None):
    rows = db.list_reports(problem_id, examinee)
    return [_report_summary(r) for r in rows]


@app.get("/health", include_in_schema=False)
def health():
    return {"status": "ok"}
