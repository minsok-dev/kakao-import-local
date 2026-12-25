# [변경사유]: 묶음 실패 재큐가 이미 올라간 SHA 를 다시 열지 않는지 고정
"""requeue_bundle_subs_incomplete."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from kakao_import.db import init_schema

import importlib.util

_SCRIPT = (
    Path(__file__).resolve().parents[1] / "scripts" / "requeue_bundle_subs_incomplete.py"
)
_SPEC = importlib.util.spec_from_file_location("requeue_bundle_subs_incomplete", _SCRIPT)
assert _SPEC and _SPEC.loader
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)


def _insert_candidate(
    conn: sqlite3.Connection,
    *,
    key: str,
    sha_main: str,
    sha_sub: str,
    rel_main: str,
    rel_sub: str,
) -> int:
    cur = conn.execute(
        """
        INSERT INTO upload_candidate (
          candidate_key, media_fingerprint, state, last_error_code, attempt_count
        ) VALUES (?, ?, 'failed_terminal', 'BUNDLE_SUBS_INCOMPLETE', 5)
        """,
        (key, sha_main),
    )
    cid = int(cur.lastrowid)
    conn.execute(
        """
        INSERT INTO upload_candidate_member (
          candidate_id, photo_id, sha256, member_role, sort_order, rel_path
        ) VALUES (?, 1, ?, 'main', 0, ?)
        """,
        (cid, sha_main, rel_main),
    )
    conn.execute(
        """
        INSERT INTO upload_candidate_member (
          candidate_id, photo_id, sha256, member_role, sort_order, rel_path
        ) VALUES (?, 2, ?, 'sub', 1, ?)
        """,
        (cid, sha_sub, rel_sub),
    )
    return cid


def test_requeue_skips_fully_ledgered_bundle(tmp_path: Path) -> None:
    db = tmp_path / "t.db"
    init_schema(db)
    conn = sqlite3.connect(str(db))
    try:
        miss = _insert_candidate(
            conn,
            key="media:miss",
            sha_main="a" * 64,
            sha_sub="b" * 64,
            rel_main="photos/miss_01.jpg",
            rel_sub="photos/miss_03.jpg",
        )
        done = _insert_candidate(
            conn,
            key="media:done",
            sha_main="c" * 64,
            sha_sub="d" * 64,
            rel_main="photos/done_11.png",
            rel_sub="photos/done_12.jpg",
        )
        conn.execute(
            "INSERT INTO uploaded_sha_ledger (source_sha256, next) VALUES (?, 'ocr_queued')",
            ("c" * 64,),
        )
        conn.execute(
            "INSERT INTO uploaded_sha_ledger (source_sha256, next) VALUES (?, 'dup_review')",
            ("d" * 64,),
        )
        conn.commit()
        plan = _MOD.classify_bundle_failures(conn)
        assert [x["id"] for x in plan["requeue"]] == [miss]
        assert [x["id"] for x in plan["already_uploaded"]] == [done]
        out = _MOD.apply_requeue(conn, plan)
        conn.commit()
        assert out == {"requeued": 1, "marked_uploaded": 1}
        miss_state = conn.execute(
            "SELECT state FROM upload_candidate WHERE id = ?", (miss,)
        ).fetchone()[0]
        done_state = conn.execute(
            "SELECT state FROM upload_candidate WHERE id = ?", (done,)
        ).fetchone()[0]
        assert miss_state == "new"
        assert done_state == "uploaded"
    finally:
        conn.close()
