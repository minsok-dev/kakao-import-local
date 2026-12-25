# [변경사유]: BUNDLE_SUBS_INCOMPLETE 로 멈춘 묶음만 재큐. 장부에 있는 SHA 는 다시 올리지 않음
"""failed_terminal BUNDLE_SUBS_INCOMPLETE 후보를 조건부로만 new 로 되돌린다.

기본은 dry-run. --apply 일 때만 DB를 바꾼다.
멤버 SHA가 모두 장부에 있으면 재전송하지 않고 uploaded 로 맞춘다.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = ROOT / "data" / "kakao_local.db"


def _ledger_shas(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        """
        SELECT lower(source_sha256)
        FROM uploaded_sha_ledger
        WHERE IFNULL(rejected, 0) = 0
          AND length(IFNULL(source_sha256, '')) = 64
        """
    ).fetchall()
    return {str(r[0]) for r in rows if r[0]}


def classify_bundle_failures(conn: sqlite3.Connection) -> dict[str, list[dict]]:
    """재큐 대상과, 이미 올라간 묶음을 나눈다."""
    ledger = _ledger_shas(conn)
    rows = conn.execute(
        """
        SELECT id, candidate_key, state, attempt_count, last_error_code
        FROM upload_candidate
        WHERE state = 'failed_terminal'
          AND last_error_code = 'BUNDLE_SUBS_INCOMPLETE'
        ORDER BY id
        """
    ).fetchall()
    requeue: list[dict] = []
    already_uploaded: list[dict] = []
    skipped: list[dict] = []
    for row in rows:
        cid = int(row[0])
        members = conn.execute(
            """
            SELECT lower(IFNULL(sha256, '')), rel_path, member_role
            FROM upload_candidate_member
            WHERE candidate_id = ?
            ORDER BY sort_order
            """,
            (cid,),
        ).fetchall()
        shas = [str(m[0]) for m in members if m[0] and len(str(m[0])) == 64]
        item = {
            "id": cid,
            "candidate_key": str(row[1]),
            "attempt_count": int(row[3] or 0),
            "member_count": len(members),
            "rels": [str(m[1] or "") for m in members],
            "ledger_hit": sum(1 for sha in shas if sha in ledger),
        }
        if not shas:
            skipped.append({**item, "reason": "no_member_sha"})
            continue
        if all(sha in ledger for sha in shas):
            already_uploaded.append(item)
            continue
        requeue.append(item)
    return {
        "requeue": requeue,
        "already_uploaded": already_uploaded,
        "skipped": skipped,
    }


def apply_requeue(conn: sqlite3.Connection, plan: dict[str, list[dict]]) -> dict[str, int]:
    """재큐와, 이미 장부에 있는 묶음의 uploaded 보정."""
    requeued = 0
    marked_uploaded = 0
    for item in plan["requeue"]:
        cur = conn.execute(
            """
            UPDATE upload_candidate
            SET needs_rebuild = 1,
                state = 'new',
                state_reason = 'manual_requeue_bundle_subs',
                attempt_count = 0,
                next_retry_at = NULL,
                last_error_code = NULL,
                last_error = NULL,
                updated_at = datetime('now')
            WHERE id = ?
              AND state = 'failed_terminal'
              AND last_error_code = 'BUNDLE_SUBS_INCOMPLETE'
            """,
            (int(item["id"]),),
        )
        requeued += int(cur.rowcount or 0)
    for item in plan["already_uploaded"]:
        # [변경사유]: 멤버 SHA가 이미 장부에 있으면 재전송하지 않고 후보만 uploaded 로 맞춤
        cur = conn.execute(
            """
            UPDATE upload_candidate
            SET state = 'uploaded',
                state_reason = 'ledger_members_already_uploaded',
                needs_rebuild = 0,
                next_retry_at = NULL,
                updated_at = datetime('now'),
                uploaded_at = COALESCE(uploaded_at, datetime('now'))
            WHERE id = ?
              AND state = 'failed_terminal'
              AND last_error_code = 'BUNDLE_SUBS_INCOMPLETE'
            """,
            (int(item["id"]),),
        )
        marked_uploaded += int(cur.rowcount or 0)
    return {"requeued": requeued, "marked_uploaded": marked_uploaded}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="실제 DB 반영. 없으면 dry-run",
    )
    args = parser.parse_args()
    db = Path(args.db)
    if not db.is_file():
        print(f"db 없음: {db}", file=sys.stderr)
        return 1
    conn = sqlite3.connect(str(db))
    try:
        plan = classify_bundle_failures(conn)
        print(
            "requeue=%s already_uploaded=%s skipped=%s apply=%s"
            % (
                len(plan["requeue"]),
                len(plan["already_uploaded"]),
                len(plan["skipped"]),
                bool(args.apply),
            )
        )
        for item in plan["requeue"]:
            print("REQUEUE", item["candidate_key"], item["rels"])
        for item in plan["already_uploaded"]:
            print("SKIP_ALREADY_UPLOADED", item["candidate_key"], item["rels"])
        for item in plan["skipped"]:
            print("SKIP", item.get("reason"), item["candidate_key"], item["rels"])
        if not args.apply:
            return 0
        out = apply_requeue(conn, plan)
        conn.commit()
        print("applied requeued=%s marked_uploaded=%s" % (out["requeued"], out["marked_uploaded"]))
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
