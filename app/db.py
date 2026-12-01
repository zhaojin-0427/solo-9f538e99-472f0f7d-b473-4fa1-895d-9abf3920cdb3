"""SQLite persistence for manuscripts, charts, proofs and sign-off freezes."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager

MAX_CHARTS = 4
MAX_SERIES = 10
MIN_POINTS = 2
MAX_POINTS = 40

SCHEMA = """
CREATE TABLE IF NOT EXISTS manuscript (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    n_points    INTEGER NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS series (
    id             INTEGER PRIMARY KEY,
    manuscript_id  INTEGER NOT NULL REFERENCES manuscript(id) ON DELETE CASCADE,
    name           TEXT NOT NULL,
    UNIQUE(manuscript_id, name)
);

CREATE TABLE IF NOT EXISTS chart (
    id             INTEGER PRIMARY KEY,
    manuscript_id  INTEGER NOT NULL REFERENCES manuscript(id) ON DELETE CASCADE,
    name           TEXT NOT NULL,
    created_at     TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at     TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(manuscript_id, name)
);

CREATE TABLE IF NOT EXISTS chart_series (
    chart_id   INTEGER NOT NULL REFERENCES chart(id) ON DELETE CASCADE,
    series_id  INTEGER NOT NULL REFERENCES series(id) ON DELETE CASCADE,
    y_values   TEXT NOT NULL,
    PRIMARY KEY (chart_id, series_id)
);

CREATE TABLE IF NOT EXISTS proof (
    id             INTEGER PRIMARY KEY,
    manuscript_id  INTEGER NOT NULL REFERENCES manuscript(id) ON DELETE CASCADE,
    created_at     TEXT NOT NULL DEFAULT (datetime('now')),
    is_current     INTEGER NOT NULL DEFAULT 0,
    payload        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS proof_conflict (
    id             INTEGER PRIMARY KEY,
    manuscript_id  INTEGER NOT NULL REFERENCES manuscript(id) ON DELETE CASCADE,
    created_at     TEXT NOT NULL DEFAULT (datetime('now')),
    is_active      INTEGER NOT NULL DEFAULT 1,
    payload        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chart_freeze (
    chart_id    INTEGER NOT NULL REFERENCES chart(id) ON DELETE CASCADE,
    series_id   INTEGER NOT NULL REFERENCES series(id) ON DELETE CASCADE,
    proof_id    INTEGER NOT NULL REFERENCES proof(id),
    extracted   INTEGER NOT NULL,
    style       TEXT,
    signed_at   TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (chart_id, series_id)
);

-- 在线读图题：一条 quiz 对应一个稳定的学生链接，换题只追加 publication。
CREATE TABLE IF NOT EXISTS quiz (
    id             INTEGER PRIMARY KEY,
    manuscript_id  INTEGER NOT NULL REFERENCES manuscript(id) ON DELETE CASCADE,
    token          TEXT NOT NULL UNIQUE,
    title          TEXT NOT NULL DEFAULT '',
    created_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 每次发布/换题一行；payload 冻结题目快照（主图各线数据、横点、标准答案），
-- 之后改图、重新校样或服务重启都不影响已发布的题目。
CREATE TABLE IF NOT EXISTS quiz_publication (
    id          INTEGER PRIMARY KEY,
    quiz_id     INTEGER NOT NULL REFERENCES quiz(id) ON DELETE CASCADE,
    is_current  INTEGER NOT NULL DEFAULT 0,
    payload     TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 一个学号在一条链接上只领一次题（UNIQUE + INSERT OR IGNORE 原子领题），
-- 领题时记下当时的 publication，之后换题不影响已领的学生。
CREATE TABLE IF NOT EXISTS quiz_claim (
    id             INTEGER PRIMARY KEY,
    quiz_id        INTEGER NOT NULL REFERENCES quiz(id) ON DELETE CASCADE,
    student_id     TEXT NOT NULL,
    publication_id INTEGER NOT NULL REFERENCES quiz_publication(id) ON DELETE CASCADE,
    claimed_at     TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(quiz_id, student_id)
);

-- 只记首次有效提交：UNIQUE(claim_id) + INSERT OR IGNORE，重交返回原判分。
CREATE TABLE IF NOT EXISTS quiz_submission (
    id           INTEGER PRIMARY KEY,
    claim_id     INTEGER NOT NULL REFERENCES quiz_claim(id) ON DELETE CASCADE,
    choice       TEXT NOT NULL,
    correct      INTEGER NOT NULL,
    submitted_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(claim_id)
);
"""

QUIZ_CHOICES = ("a", "b", "equal")


_DEFAULT_PATH = None


def set_default_path(path):
    """Override the database path process-wide (used by the app factory)."""
    global _DEFAULT_PATH
    _DEFAULT_PATH = path


def db_path():
    if _DEFAULT_PATH:
        return _DEFAULT_PATH
    return os.environ.get(
        "PROOF_DB", os.path.join(os.getcwd(), "data", "proofs.db")
    )


def init_db(path=None):
    path = path or db_path()
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    with sqlite3.connect(path) as conn:
        # CREATE TABLE IF NOT EXISTS is idempotent: running the schema on every
        # startup both initialises a fresh (possibly zero-byte) file and adds
        # newly introduced tables to databases created by older versions.
        conn.executescript(SCHEMA)
        conn.commit()


@contextmanager
def get_conn(path=None, immediate=False):
    """Open a connection; commit on success, roll back on error.

    ``immediate=True`` starts the transaction with BEGIN IMMEDIATE, taking the
    write lock up front. Use it for read-then-write request handlers (claim,
    submit, publish): otherwise two concurrent deferred transactions can each
    hold a read lock and then deadlock upgrading to the write lock, until one
    of them fails with "database is locked" after the busy timeout.
    """
    path = path or db_path()
    # Generous busy timeout: with several gunicorn workers a writer briefly
    # holds the SQLite write lock, and concurrent claims/submissions should
    # wait for it instead of failing with "database is locked".
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    if immediate:
        conn.isolation_level = None  # manual transaction control
        conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ---------- queries ----------

def get_manuscript(conn, manuscript_id):
    return conn.execute(
        "SELECT * FROM manuscript WHERE id = ?", (manuscript_id,)
    ).fetchone()


def list_manuscripts(conn):
    return conn.execute(
        "SELECT * FROM manuscript ORDER BY id"
    ).fetchall()


def list_series(conn, manuscript_id):
    return conn.execute(
        "SELECT * FROM series WHERE manuscript_id = ? ORDER BY id",
        (manuscript_id,),
    ).fetchall()


def list_charts(conn, manuscript_id):
    return conn.execute(
        "SELECT * FROM chart WHERE manuscript_id = ? ORDER BY id",
        (manuscript_id,),
    ).fetchall()


def get_chart(conn, chart_id):
    return conn.execute(
        "SELECT * FROM chart WHERE id = ?", (chart_id,)
    ).fetchone()


def chart_rows(conn, chart_id):
    return conn.execute(
        """SELECT cs.series_id, s.name AS series_name, cs.y_values
           FROM chart_series cs JOIN series s ON s.id = cs.series_id
           WHERE cs.chart_id = ? ORDER BY cs.series_id""",
        (chart_id,),
    ).fetchall()


def chart_values(conn, chart_id):
    """{series_id: [int y]} for one chart."""
    return {
        row["series_id"]: json.loads(row["y_values"])
        for row in chart_rows(conn, chart_id)
    }


def manuscript_chart_values(conn, manuscript_id):
    """{chart_id: {series_id: [int y]}} for the whole manuscript."""
    out = {}
    for chart in list_charts(conn, manuscript_id):
        out[chart["id"]] = chart_values(conn, chart["id"])
    return out


def current_proof(conn, manuscript_id):
    row = conn.execute(
        "SELECT * FROM proof WHERE manuscript_id = ? AND is_current = 1",
        (manuscript_id,),
    ).fetchone()
    if row is None:
        return None
    payload = json.loads(row["payload"])
    payload["id"] = row["id"]
    payload["created_at"] = row["created_at"]
    return payload


def freeze_map(conn, manuscript_id):
    """series_id -> {"extracted": bool, "style": name|None, "charts": [ids]}

    A series may be frozen via several approved charts; by construction the
    current proof kept them consistent, and we merge defensively.
    """
    rows = conn.execute(
        """SELECT cf.series_id, cf.extracted, cf.style, cf.chart_id
           FROM chart_freeze cf
           JOIN chart c ON c.id = cf.chart_id
           WHERE c.manuscript_id = ?
           ORDER BY cf.series_id, cf.chart_id""",
        (manuscript_id,),
    ).fetchall()
    frozen = {}
    for row in rows:
        sid = row["series_id"]
        entry = frozen.setdefault(
            sid, {"extracted": bool(row["extracted"]),
                  "style": row["style"], "charts": []}
        )
        entry["charts"].append(row["chart_id"])
        if entry["style"] is None and row["style"] is not None:
            entry["style"] = row["style"]
    return frozen


def approved_chart_ids(conn, manuscript_id):
    return [
        row["chart_id"]
        for row in conn.execute(
            """SELECT DISTINCT cf.chart_id FROM chart_freeze cf
               JOIN chart c ON c.id = cf.chart_id
               WHERE c.manuscript_id = ?""",
            (manuscript_id,),
        ).fetchall()
    ]


def is_chart_approved(conn, chart_id):
    return conn.execute(
        "SELECT 1 FROM chart_freeze WHERE chart_id = ? LIMIT 1", (chart_id,)
    ).fetchone() is not None


def latest_conflict(conn, manuscript_id):
    row = conn.execute(
        """SELECT * FROM proof_conflict WHERE manuscript_id = ?
           AND is_active = 1 ORDER BY id DESC LIMIT 1""",
        (manuscript_id,),
    ).fetchone()
    if row is None:
        return None
    payload = json.loads(row["payload"])
    payload["created_at"] = row["created_at"]
    return payload


def save_proof(conn, manuscript_id, payload):
    # A new successful proof supersedes any previously reported conflict.
    conn.execute(
        "UPDATE proof_conflict SET is_active = 0 WHERE manuscript_id = ?",
        (manuscript_id,),
    )
    conn.execute(
        "UPDATE proof SET is_current = 0 WHERE manuscript_id = ?",
        (manuscript_id,),
    )
    cur = conn.execute(
        "INSERT INTO proof (manuscript_id, is_current, payload) VALUES (?, 1, ?)",
        (manuscript_id, json.dumps(payload, ensure_ascii=False)),
    )
    return cur.lastrowid


def save_conflict(conn, manuscript_id, payload):
    conn.execute(
        "INSERT INTO proof_conflict (manuscript_id, payload) VALUES (?, ?)",
        (manuscript_id, json.dumps(payload, ensure_ascii=False)),
    )


def write_freeze(conn, chart_id, proof_id, styles, extracted):
    conn.execute("DELETE FROM chart_freeze WHERE chart_id = ?", (chart_id,))
    for sid, style in styles.items():
        conn.execute(
            """INSERT INTO chart_freeze
               (chart_id, series_id, proof_id, extracted, style)
               VALUES (?, ?, ?, ?, ?)""",
            (chart_id, sid, proof_id, 1 if sid in extracted else 0, style),
        )


# ---------- quiz queries ----------

def create_quiz(conn, manuscript_id, token, title=""):
    cur = conn.execute(
        "INSERT INTO quiz (manuscript_id, token, title) VALUES (?, ?, ?)",
        (manuscript_id, token, title),
    )
    return cur.lastrowid


def get_quiz(conn, quiz_id):
    return conn.execute(
        "SELECT * FROM quiz WHERE id = ?", (quiz_id,)
    ).fetchone()


def get_quiz_by_token(conn, token):
    return conn.execute(
        "SELECT * FROM quiz WHERE token = ?", (token,)
    ).fetchone()


def list_quizzes(conn, manuscript_id):
    return conn.execute(
        "SELECT * FROM quiz WHERE manuscript_id = ? ORDER BY id",
        (manuscript_id,),
    ).fetchall()


def save_publication(conn, quiz_id, payload):
    """Publish a new question on a quiz link; supersedes the current one.

    Old publications are kept: claims already handed out still point at them,
    so students who claimed earlier keep answering the original question.
    """
    conn.execute(
        "UPDATE quiz_publication SET is_current = 0 WHERE quiz_id = ?",
        (quiz_id,),
    )
    cur = conn.execute(
        "INSERT INTO quiz_publication (quiz_id, is_current, payload) "
        "VALUES (?, 1, ?)",
        (quiz_id, json.dumps(payload, ensure_ascii=False)),
    )
    return cur.lastrowid


def _publication_from_row(row):
    if row is None:
        return None
    return {
        "id": row["id"],
        "quiz_id": row["quiz_id"],
        "is_current": bool(row["is_current"]),
        "created_at": row["created_at"],
        "payload": json.loads(row["payload"]),
    }


def get_publication(conn, publication_id):
    return _publication_from_row(conn.execute(
        "SELECT * FROM quiz_publication WHERE id = ?", (publication_id,)
    ).fetchone())


def current_publication(conn, quiz_id):
    return _publication_from_row(conn.execute(
        "SELECT * FROM quiz_publication WHERE quiz_id = ? AND is_current = 1",
        (quiz_id,),
    ).fetchone())


def list_publications(conn, quiz_id):
    rows = conn.execute(
        "SELECT * FROM quiz_publication WHERE quiz_id = ? ORDER BY id DESC",
        (quiz_id,),
    ).fetchall()
    return [_publication_from_row(row) for row in rows]


def claim_for_student(conn, quiz_id, student_id):
    """Atomic get-or-create of the claim for (quiz, student).

    The INSERT ... SELECT takes the currently published question in the same
    statement, and UNIQUE(quiz_id, student_id) makes concurrent claims from
    two pages collapse onto one row: both then read back the same publication.
    Returns the claim row, or None if nothing has been published yet.
    """
    conn.execute(
        """INSERT OR IGNORE INTO quiz_claim (quiz_id, student_id, publication_id)
           SELECT ?, ?, id FROM quiz_publication
           WHERE quiz_id = ? AND is_current = 1""",
        (quiz_id, student_id, quiz_id),
    )
    return conn.execute(
        "SELECT * FROM quiz_claim WHERE quiz_id = ? AND student_id = ?",
        (quiz_id, student_id),
    ).fetchone()


def get_claim(conn, claim_id):
    return conn.execute(
        "SELECT * FROM quiz_claim WHERE id = ?", (claim_id,)
    ).fetchone()


def record_submission(conn, claim_id, choice, correct):
    """Store the first valid submission; later ones are ignored.

    Returns the stored submission row (the original one on resubmission).
    """
    conn.execute(
        """INSERT OR IGNORE INTO quiz_submission (claim_id, choice, correct)
           VALUES (?, ?, ?)""",
        (claim_id, choice, 1 if correct else 0),
    )
    return conn.execute(
        "SELECT * FROM quiz_submission WHERE claim_id = ?", (claim_id,)
    ).fetchone()


def get_submission(conn, claim_id):
    return conn.execute(
        "SELECT * FROM quiz_submission WHERE claim_id = ?", (claim_id,)
    ).fetchone()


def publication_stats(conn, quiz_id):
    """Per-publication tallies for the TA: claims and per-choice counts."""
    stats = []
    for pub in list_publications(conn, quiz_id):
        claims = conn.execute(
            "SELECT COUNT(*) AS c FROM quiz_claim WHERE publication_id = ?",
            (pub["id"],),
        ).fetchone()["c"]
        counts = {choice: 0 for choice in QUIZ_CHOICES}
        for row in conn.execute(
            """SELECT s.choice AS choice, COUNT(*) AS c
               FROM quiz_submission s
               JOIN quiz_claim cl ON cl.id = s.claim_id
               WHERE cl.publication_id = ? GROUP BY s.choice""",
            (pub["id"],),
        ).fetchall():
            counts[row["choice"]] = row["c"]
        correct = conn.execute(
            """SELECT COUNT(*) AS c FROM quiz_submission s
               JOIN quiz_claim cl ON cl.id = s.claim_id
               WHERE cl.publication_id = ? AND s.correct = 1""",
            (pub["id"],),
        ).fetchone()["c"]
        stats.append({
            "publication": pub,
            "claims": claims,
            "submissions": sum(counts.values()),
            "counts": counts,
            "correct": correct,
        })
    return stats
