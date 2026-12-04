"""SQLite 数据层：题目、判定（版本化）、成绩单（不可变快照）。

写事务约定：
- 单人发分 ``insert_report``：一份判定的 INSERT+UPDATE 在一个写事务里，单次 commit。
- 批量发分 ``insert_reports_batch``：整批先在同一把锁内按"各考生最后入库的判定"核对，
  任一 ID 过期则抛 ``BatchStaleError`` 且一条都不写；全部有效后所有新单的
  INSERT+UPDATE 放在**同一个写事务**里，最后只 commit 一次；任何写入失败都 rollback，
  保证一张新单都不出。
"""

import json
import os
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_DB = Path(__file__).resolve().parent.parent / "data" / "review.db"
DB_PATH = os.environ.get("DB_PATH", str(DEFAULT_DB))

# RLock：批量事务内会复用本模块的查询函数；所有 DB 访问都经这把锁串行，
# 与"单库单连接"的部署形态匹配（读也不与写在同一连接上交错）。
_lock = threading.RLock()
_conn = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS problems (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    payload     TEXT NOT NULL,          -- JSON: steps / refs / rules
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS judgments (
    id            TEXT PRIMARY KEY,
    problem_id    TEXT NOT NULL REFERENCES problems(id),
    examinee      TEXT NOT NULL,
    version       INTEGER NOT NULL,     -- 同一 (problem_id, examinee) 下递增
    entries       TEXT NOT NULL,        -- JSON: {seq: [错误码]}
    refs_override TEXT,                 -- JSON 或 NULL：覆盖题目默认引用
    note          TEXT,
    created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_judgments_pe ON judgments(problem_id, examinee);
-- 同一 (题目, 考生) 的版本号唯一：版本分配在锁内完成，索引再兜底防并发撞版本
CREATE UNIQUE INDEX IF NOT EXISTS idx_judgments_pe_version
    ON judgments(problem_id, examinee, version);

CREATE TABLE IF NOT EXISTS reports (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    report_no        TEXT UNIQUE,       -- 单号，发布后不变
    judgment_id      TEXT NOT NULL REFERENCES judgments(id),
    problem_id       TEXT NOT NULL,
    examinee         TEXT NOT NULL,
    judgment_version INTEGER NOT NULL,
    total_max        REAL NOT NULL,
    total_score      REAL NOT NULL,
    detail           TEXT NOT NULL,     -- JSON 快照：判定内容 + 逐步扣分依据
    created_at       TEXT NOT NULL
);
"""


class BatchStaleError(Exception):
    """批量发分中存在已被更新版本取代的判定；``stale`` 为过期明细列表。"""

    def __init__(self, stale):
        self.stale = stale
        ids = ", ".join(s["submitted_judgment_id"] for s in stale)
        super().__init__(f"批量发分存在 {len(stale)} 个过期判定：{ids}")


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def get_conn():
    global _conn
    if _conn is None:
        path = Path(DB_PATH)
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), check_same_thread=False, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 30000")
        _conn = conn
    return _conn


def init_db():
    with _lock:
        get_conn().executescript(SCHEMA)
        get_conn().commit()


def reset_for_tests():
    """仅自测用：关闭并丢弃连接。"""
    global _conn
    with _lock:
        if _conn is not None:
            _conn.close()
            _conn = None


# ---------------- 题目 ----------------

def insert_problem(name, payload):
    pid = uuid.uuid4().hex[:12]
    with _lock:
        get_conn().execute(
            "INSERT INTO problems(id, name, payload, created_at) VALUES (?,?,?,?)",
            (pid, name, json.dumps(payload, ensure_ascii=False), now_iso()),
        )
        get_conn().commit()
    return pid


def get_problem(pid):
    with _lock:
        row = get_conn().execute("SELECT * FROM problems WHERE id=?", (pid,)).fetchone()
    if row is None:
        return None
    d = dict(row)
    d["payload"] = json.loads(d["payload"])
    return d


# ---------------- 判定 ----------------

def insert_judgment(problem_id, examinee, version, entries, refs_override, note):
    jid = uuid.uuid4().hex[:12]
    with _lock:
        get_conn().execute(
            """INSERT INTO judgments
               (id, problem_id, examinee, version, entries, refs_override, note, created_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (
                jid,
                problem_id,
                examinee,
                version,
                json.dumps(entries, ensure_ascii=False),
                json.dumps(refs_override, ensure_ascii=False)
                if refs_override is not None
                else None,
                note,
                now_iso(),
            ),
        )
        get_conn().commit()
    return jid


def insert_revision(problem_id, examinee, entries, refs_override, note):
    """改判专用：在同一把锁内取当前最大版本 +1 并插入，杜绝并发改判撞版本。

    返回新判定行（dict）。
    """
    with _lock:
        conn = get_conn()
        row = conn.execute(
            "SELECT MAX(version) AS v FROM judgments WHERE problem_id=? AND examinee=?",
            (problem_id, examinee),
        ).fetchone()
        version = (row["v"] or 0) + 1
        jid = uuid.uuid4().hex[:12]
        conn.execute(
            """INSERT INTO judgments
               (id, problem_id, examinee, version, entries, refs_override, note, created_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (
                jid,
                problem_id,
                examinee,
                version,
                json.dumps(entries, ensure_ascii=False),
                json.dumps(refs_override, ensure_ascii=False)
                if refs_override is not None
                else None,
                note,
                now_iso(),
            ),
        )
        conn.commit()
    return get_judgment(jid)


def _judgment_from_row(row):
    d = dict(row)
    d["entries"] = json.loads(d["entries"])
    d["refs_override"] = (
        json.loads(d["refs_override"]) if d["refs_override"] is not None else None
    )
    return d


def get_judgment(jid):
    with _lock:
        row = get_conn().execute("SELECT * FROM judgments WHERE id=?", (jid,)).fetchone()
    return _judgment_from_row(row) if row else None


def list_judgments(problem_id, examinee):
    with _lock:
        rows = get_conn().execute(
            "SELECT * FROM judgments WHERE problem_id=? AND examinee=? ORDER BY version DESC",
            (problem_id, examinee),
        ).fetchall()
    return [_judgment_from_row(r) for r in rows]


def latest_version(problem_id, examinee):
    with _lock:
        row = get_conn().execute(
            "SELECT MAX(version) AS v FROM judgments WHERE problem_id=? AND examinee=?",
            (problem_id, examinee),
        ).fetchone()
    return row["v"] or 0


def latest_judgment(problem_id, examinee):
    """该 (题目, 考生) 最后入库的判定（按 rowid 插入顺序取最新一行）。"""
    with _lock:
        row = get_conn().execute(
            """SELECT * FROM judgments
               WHERE problem_id=? AND examinee=?
               ORDER BY rowid DESC LIMIT 1""",
            (problem_id, examinee),
        ).fetchone()
    return _judgment_from_row(row) if row else None


# ---------------- 成绩单 ----------------

def insert_report(judgment, result, detail):
    """单人发分：按一整份判定出单。单号 RPT-000001 形式，同事务生成。"""
    with _lock:
        conn = get_conn()
        cur = conn.execute(
            """INSERT INTO reports
               (report_no, judgment_id, problem_id, examinee, judgment_version,
                total_max, total_score, detail, created_at)
               VALUES (NULL,?,?,?,?,?,?,?,?)""",
            (
                judgment["id"],
                judgment["problem_id"],
                judgment["examinee"],
                judgment["version"],
                result["total_max"],
                result["total_score"],
                json.dumps(detail, ensure_ascii=False),
                now_iso(),
            ),
        )
        rid = cur.lastrowid
        report_no = f"RPT-{rid:06d}"
        conn.execute("UPDATE reports SET report_no=? WHERE id=?", (report_no, rid))
        conn.commit()
    return report_no


def insert_reports_batch(items):
    """批量发分：整批一个写事务，返回与 ``items`` 同序的新单号列表。

    ``items`` 元素为 ``{"judgment": 判定行, "result": compute 结果, "detail": 快照}``。

    流程（全程持有 ``_lock``，与改判/单人发分互斥）：
    1. 逐份核对提交的判定是否仍是该考生该题**最后入库**的版本；
       有任何过期 -> 收集明细抛 ``BatchStaleError``，此时尚未执行任何 INSERT；
    2. 全部有效 -> 依次 INSERT 报告 + 回填单号，最后一次 ``commit``；
    3. 任意异常 -> ``rollback`` 后抛出，整批一张单都不会留下。
    """
    if not items:
        return []

    conn = get_conn()
    ts = now_iso()
    with _lock:
        # ---- 1) 正式出单核对：每位考生按最后入库的判定为准 ----
        stale = []
        for it in items:
            j = it["judgment"]
            latest = latest_judgment(j["problem_id"], j["examinee"])
            if (
                latest is None
                or latest["id"] != j["id"]
                or latest["version"] != j["version"]
            ):
                stale.append(
                    {
                        "submitted_judgment_id": j["id"],
                        "problem_id": j["problem_id"],
                        "examinee": j["examinee"],
                        "submitted_version": j["version"],
                        "latest_judgment_id": latest["id"] if latest else None,
                        "latest_version": latest["version"] if latest else None,
                    }
                )
        if stale:
            raise BatchStaleError(stale)

        # ---- 2) 整批一个写事务写入 ----
        report_nos = []
        try:
            for it in items:
                j = it["judgment"]
                cur = conn.execute(
                    """INSERT INTO reports
                       (report_no, judgment_id, problem_id, examinee, judgment_version,
                        total_max, total_score, detail, created_at)
                       VALUES (NULL,?,?,?,?,?,?,?,?)""",
                    (
                        j["id"],
                        j["problem_id"],
                        j["examinee"],
                        j["version"],
                        it["result"]["total_max"],
                        it["result"]["total_score"],
                        json.dumps(it["detail"], ensure_ascii=False),
                        ts,
                    ),
                )
                rid = cur.lastrowid
                report_no = f"RPT-{rid:06d}"
                conn.execute(
                    "UPDATE reports SET report_no=? WHERE id=?", (report_no, rid)
                )
                report_nos.append(report_no)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return report_nos


def _report_from_row(row):
    d = dict(row)
    d["detail"] = json.loads(d["detail"])
    return d


def get_report(report_no):
    with _lock:
        row = get_conn().execute(
            "SELECT * FROM reports WHERE report_no=?", (report_no,)
        ).fetchone()
    return _report_from_row(row) if row else None


def list_reports(problem_id=None, examinee=None):
    sql = "SELECT * FROM reports WHERE 1=1"
    args = []
    if problem_id:
        sql += " AND problem_id=?"
        args.append(problem_id)
    if examinee:
        sql += " AND examinee=?"
        args.append(examinee)
    sql += " ORDER BY id"
    with _lock:
        rows = get_conn().execute(sql, args).fetchall()
    return [_report_from_row(r) for r in rows]


def count_reports(problem_id=None):
    """自测用：统计成绩单数量（可按题目过滤）。"""
    sql = "SELECT COUNT(*) AS c FROM reports"
    args = []
    if problem_id:
        sql += " WHERE problem_id=?"
        args.append(problem_id)
    with _lock:
        row = get_conn().execute(sql, args).fetchone()
    return row["c"]
