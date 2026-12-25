# [변경사유]: Phase1 — SQLite 연결·스키마·멱등 upsert
"""로컬 DB."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from kakao_import.config import PROJECT_ROOT
from kakao_import.logging_util import get_logger
from kakao_import.poster_schema import ensure_poster_schema

log = get_logger(__name__)
SCHEMA_SQL = PROJECT_ROOT / "sql" / "001_init_schema.sql"
SCHEMA_SQL_P2 = PROJECT_ROOT / "sql" / "002_phase2_text_merge.sql"
SCHEMA_SQL_P2B = PROJECT_ROOT / "sql" / "003_phase2_manual_undo.sql"
SCHEMA_SQL_P4 = PROJECT_ROOT / "sql" / "004_phase4_similar_group.sql"
SCHEMA_SQL_P41 = PROJECT_ROOT / "sql" / "005_phase41_partial_subgroup.sql"
SCHEMA_SQL_LEDGER = PROJECT_ROOT / "sql" / "006_uploaded_sha_ledger.sql"
# [변경사유]: 장부 fingerprint/ocr_idx/거부 캐시
SCHEMA_SQL_LEDGER_FP = PROJECT_ROOT / "sql" / "007_ledger_fingerprint.sql"
SCHEMA_SQL_UPLOAD_STATE = PROJECT_ROOT / "sql" / "008_upload_candidate_state.sql"
# [변경사유]: 캡션 SQL 풀스캔 방지 — 기존 DB에도 인덱스
SCHEMA_SQL_CAPTION_IDX = PROJECT_ROOT / "sql" / "011_caption_query_indexes.sql"
# [변경사유]: prune DELETE text_merge_source WHERE photo_id 풀스캔 방지 — 기존 DB에도 인덱스
SCHEMA_SQL_MERGE_SRC_IDX = PROJECT_ROOT / "sql" / "014_text_merge_source_photo_index.sql"
# [변경사유]: retention cleanup — 의도적 디스크 삭제 표시
SCHEMA_SQL_DISK_PURGED = PROJECT_ROOT / "sql" / "013_photo_file_disk_purged.sql"


def connect(db_path: Path, *, check_same_thread: bool = True) -> sqlite3.Connection:
    """연결. timeout/WAL로 동시 읽기·쓰기 잠금 완화."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    log.info("sqlite connect db=%s", db_path.name)
    # [변경사유]: similar-review 멀티스레드 동시 요청 시 database is locked 완화
    # [변경사유]: 리뷰 서버는 스레드마다 연결을 열지 않고 check_same_thread=False 로 1개를 재사용한다
    conn = sqlite3.connect(
        str(db_path), timeout=30.0, check_same_thread=check_same_thread
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    # [변경사유]: 이미 WAL이면 journal_mode 재설정(배타 잠금)을 하지 않는다
    _ensure_wal(conn, db_path)
    return conn


def _ensure_wal(conn: sqlite3.Connection, db_path: Path) -> None:
    """저널이 WAL이 아닐 때만 전환한다. 조회는 잠금을 잡지 않는다."""
    try:
        row = conn.execute("PRAGMA journal_mode").fetchone()
        mode = str(row[0]).lower() if row else ""
        if mode == "wal":
            return
        conn.execute("PRAGMA journal_mode = WAL")
        log.info("sqlite journal_mode=WAL db=%s prev=%s", db_path.name, mode or "-")
    except sqlite3.Error:
        log.warning("sqlite journal_mode wal skipped db=%s", db_path.name)


@contextmanager
def session(db_path: Path) -> Iterator[sqlite3.Connection]:
    """연결을 열고, 성공 시 커밋·실패 시 롤백한 뒤 닫는다.

    [변경사유]: with connect()는 커밋만 하고 연결을 닫지 않아 파일 잠금이 남는다.
    """
    conn = connect(db_path)
    try:
        yield conn
    except Exception:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        raise
    else:
        conn.commit()
    finally:
        conn.close()


def _apply_phase2b_columns(conn: sqlite3.Connection) -> None:
    """003: decision_source / manual_note (이미 있으면 skip)."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(text_merge)").fetchall()}
    if not cols:
        return
    if "decision_source" not in cols:
        conn.execute(
            "ALTER TABLE text_merge ADD COLUMN decision_source TEXT NOT NULL DEFAULT 'auto'"
        )
        log.info("schema add column decision_source")
    if "manual_note" not in cols:
        conn.execute("ALTER TABLE text_merge ADD COLUMN manual_note TEXT")
        log.info("schema add column manual_note")
    conn.execute(
        "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('schema_version', '4')"
    )


def _apply_phase41_partial_columns(conn: sqlite3.Connection) -> None:
    """005: subgroup_key / is_subgroup_rep (이미 있으면 skip)."""
    cols = {
        r[1] for r in conn.execute("PRAGMA table_info(similar_image_member)").fetchall()
    }
    if not cols:
        return
    if "subgroup_key" not in cols:
        conn.execute("ALTER TABLE similar_image_member ADD COLUMN subgroup_key TEXT")
        log.info("schema add column subgroup_key")
    if "is_subgroup_rep" not in cols:
        conn.execute(
            "ALTER TABLE similar_image_member ADD COLUMN is_subgroup_rep "
            "INTEGER NOT NULL DEFAULT 0"
        )
        log.info("schema add column is_subgroup_rep")
        conn.execute(
            "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('schema_version', '6')"
        )


def _apply_ledger_fingerprint_columns(conn: sqlite3.Connection) -> None:
    """007: caption/ocr/거부 컬럼 (이미 있으면 skip)."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(uploaded_sha_ledger)").fetchall()}
    if not cols:
        return
    wanted = (
        ("media_fingerprint", "TEXT"),
        ("caption_fingerprint", "TEXT"),
        ("ocr_idx", "INTEGER"),
        ("result_type", "TEXT"),
        ("rejected", "INTEGER NOT NULL DEFAULT 0"),
        ("rejected_at", "TEXT"),
        ("asset_ids", "TEXT"),
    )
    for name, decl in wanted:
        if name in cols:
            continue
        conn.execute(f"ALTER TABLE uploaded_sha_ledger ADD COLUMN {name} {decl}")
        log.info("schema add column uploaded_sha_ledger.%s", name)
    conn.execute(
        "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('schema_version', '8')"
    )


def ensure_caption_query_indexes(conn: sqlite3.Connection) -> None:
    """캡션 조회용 인덱스. 이미 있으면 no-op. 운영 DB는 최초 1회 생성 비용만."""
    row = conn.execute(
        """
        SELECT 1 FROM sqlite_master
        WHERE type = 'table' AND name = 'photo_message_assignment'
        """
    ).fetchone()
    if not row:
        return
    needed = ("idx_assign_photo", "idx_assign_group", "idx_exact_member_group")
    have = {
        str(r[0])
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND name IN (?, ?, ?)",
            needed,
        )
    }
    if have.issuperset(needed):
        return
    if not SCHEMA_SQL_CAPTION_IDX.is_file():
        log.warning("caption index sql missing path=%s", SCHEMA_SQL_CAPTION_IDX)
        return
    log.info("caption indexes creating sql=%s missing=%s", SCHEMA_SQL_CAPTION_IDX.name, sorted(set(needed) - have))
    conn.executescript(SCHEMA_SQL_CAPTION_IDX.read_text(encoding="utf-8"))
    log.info("caption indexes ready")


def ensure_text_merge_source_photo_index(conn: sqlite3.Connection) -> None:
    """prune용 photo_id 인덱스. 이미 있으면 no-op. 운영 DB는 최초 1회 생성 비용만."""
    row = conn.execute(
        """
        SELECT 1 FROM sqlite_master
        WHERE type = 'table' AND name = 'text_merge_source'
        """
    ).fetchone()
    if not row:
        return
    have = conn.execute(
        """
        SELECT 1 FROM sqlite_master
        WHERE type = 'index' AND name = 'idx_text_merge_source_photo'
        """
    ).fetchone()
    if have:
        return
    if not SCHEMA_SQL_MERGE_SRC_IDX.is_file():
        log.warning(
            "text_merge_source photo index sql missing path=%s",
            SCHEMA_SQL_MERGE_SRC_IDX,
        )
        return
    # [변경사유]: 기존 DB는 002를 다시 안 타므로 014 IF NOT EXISTS 로 생성
    log.info(
        "text_merge_source photo index creating sql=%s",
        SCHEMA_SQL_MERGE_SRC_IDX.name,
    )
    conn.executescript(SCHEMA_SQL_MERGE_SRC_IDX.read_text(encoding="utf-8"))
    log.info("text_merge_source photo index ready")


def _apply_upload_candidate_schema(conn: sqlite3.Connection) -> None:
    """008: upload candidate state tables."""
    if not SCHEMA_SQL_UPLOAD_STATE.is_file():
        log.warning("upload state schema missing path=%s", SCHEMA_SQL_UPLOAD_STATE)
        return
    conn.executescript(SCHEMA_SQL_UPLOAD_STATE.read_text(encoding="utf-8"))
    log.info("init_schema sql=%s", SCHEMA_SQL_UPLOAD_STATE.name)


def init_schema(db_path: Path, *, reset: bool = False) -> None:
    """스키마 적용 (001 + Phase2 002/003). reset=True면 파일 삭제 후 재생성."""
    if reset and db_path.exists():
        db_path.unlink()
    sql = SCHEMA_SQL.read_text(encoding="utf-8")
    log.info("init_schema sql=%s", SCHEMA_SQL.name)
    with connect(db_path) as conn:
        conn.executescript(sql)
        if SCHEMA_SQL_P2.is_file():
            log.info("init_schema sql=%s", SCHEMA_SQL_P2.name)
            conn.executescript(SCHEMA_SQL_P2.read_text(encoding="utf-8"))
        # [변경사유]: 003은 ALTER라 executescript 전체 실패 가능 — 컬럼 가드로 적용
        if SCHEMA_SQL_P2B.is_file():
            log.info("init_schema sql=%s (guarded)", SCHEMA_SQL_P2B.name)
            _apply_phase2b_columns(conn)
        # [변경사유]: Phase 4.0 similar 그룹 테이블
        if SCHEMA_SQL_P4.is_file():
            log.info("init_schema sql=%s", SCHEMA_SQL_P4.name)
            conn.executescript(SCHEMA_SQL_P4.read_text(encoding="utf-8"))
        # [변경사유]: Phase 4.1 partial 서브그룹 컬럼 (기존 DB ALTER)
        log.info("init_schema sql=%s (guarded)", SCHEMA_SQL_P41.name)
        _apply_phase41_partial_columns(conn)
        # [변경사유]: caption-only uploaded_sha_ledger
        if SCHEMA_SQL_LEDGER.is_file():
            log.info("init_schema sql=%s", SCHEMA_SQL_LEDGER.name)
            conn.executescript(SCHEMA_SQL_LEDGER.read_text(encoding="utf-8"))
        # [변경사유]: 장부 fingerprint/ocr_idx/거부 캐시
        log.info("init_schema sql=%s (guarded)", SCHEMA_SQL_LEDGER_FP.name)
        _apply_ledger_fingerprint_columns(conn)
        # [변경사유]: 증분 업로드/스케줄러 상태 테이블
        _apply_upload_candidate_schema(conn)
        # [변경사유]: 캡션 조회 인덱스 (기존 DB IF NOT EXISTS)
        ensure_caption_query_indexes(conn)
        # [변경사유]: prune 조회 인덱스 (기존 DB IF NOT EXISTS)
        ensure_text_merge_source_photo_index(conn)
        # [변경사유]: I3 — similar decided_by/at (similar 테이블이 있을 때만)
        from kakao_import.similar_detect import (
            _apply_similar_decision_audit_columns,
            _apply_similar_sha_memory,
        )

        _apply_similar_decision_audit_columns(conn)
        # [변경사유]: similar SHA 결정 장부 — 멤버가 바뀌어도 리뷰 설정 유지
        _apply_similar_sha_memory(conn)
        # [변경사유]: 포스터 분류 테이블 — exact_sha_member 와 분리
        ensure_poster_schema(conn)
        # [변경사유]: cleanup disk_purged_at (가드 ALTER)
        ensure_disk_purged_column_conn(conn)
        conn.commit()


def ensure_disk_purged_column_conn(conn: sqlite3.Connection) -> None:
    """photo_file.disk_purged_at 없으면 추가."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(photo_file)").fetchall()}
    if not cols or "disk_purged_at" in cols:
        return
    conn.execute("ALTER TABLE photo_file ADD COLUMN disk_purged_at TEXT")
    log.info("schema add column photo_file.disk_purged_at")


def ensure_disk_purged_column(db_path: Path) -> None:
    """연결 열어 disk_purged_at 보장."""
    with connect(db_path) as conn:
        ensure_disk_purged_column_conn(conn)
        conn.commit()


def start_batch(conn: sqlite3.Connection, root_rel: str) -> int:
    """배치 시작."""
    cur = conn.execute(
        "INSERT INTO import_batch (root_rel, started_at, status) VALUES (?, datetime('now'), 'running')",
        (root_rel,),
    )
    return int(cur.lastrowid)


def finish_batch(conn: sqlite3.Connection, batch_id: int, summary: dict[str, Any]) -> None:
    """배치 종료."""
    conn.execute(
        """
        UPDATE import_batch
        SET finished_at = datetime('now'), status = 'done', summary_json = ?
        WHERE id = ?
        """,
        (json.dumps(summary, ensure_ascii=False), batch_id),
    )


def upsert_chat_source(
    conn: sqlite3.Connection,
    *,
    rel_path: str,
    room_title: str | None,
    file_size: int,
    mtime_ns: int,
    content_sha256: str,
    encoding: str,
    batch_id: int,
) -> int:
    """채팅 소스 upsert → id."""
    conn.execute(
        """
        INSERT INTO chat_source (
          rel_path, room_title, file_size, mtime_ns, content_sha256, encoding, last_batch_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(rel_path) DO UPDATE SET
          room_title = excluded.room_title,
          file_size = excluded.file_size,
          mtime_ns = excluded.mtime_ns,
          content_sha256 = excluded.content_sha256,
          encoding = excluded.encoding,
          last_batch_id = excluded.last_batch_id,
          updated_at = datetime('now')
        """,
        (rel_path, room_title, file_size, mtime_ns, content_sha256, encoding, batch_id),
    )
    row = conn.execute("SELECT id FROM chat_source WHERE rel_path = ?", (rel_path,)).fetchone()
    return int(row["id"])


def update_chat_source_file(
    conn: sqlite3.Connection,
    chat_id: int,
    *,
    rel_path: str,
    room_title: str | None,
    file_size: int,
    mtime_ns: int,
    content_sha256: str,
    encoding: str | None,
    batch_id: int,
) -> None:
    """같은 대화 행의 파일 경로·해시만 갱신. 메시지는 지우지 않는다."""
    # [변경사유]: 새 export 파일명마다 chat_source 를 지우면 CASCADE 가 방마다 수십 분
    log.info(
        "sql update chat_source id=%s rel=%s sha=%s",
        chat_id,
        rel_path,
        content_sha256[:12],
    )
    conn.execute(
        """
        UPDATE chat_source
        SET rel_path = ?,
            room_title = COALESCE(?, room_title),
            file_size = ?,
            mtime_ns = ?,
            content_sha256 = ?,
            encoding = COALESCE(?, encoding),
            last_batch_id = ?,
            updated_at = datetime('now')
        WHERE id = ?
        """,
        (
            rel_path,
            room_title,
            file_size,
            mtime_ns,
            content_sha256,
            encoding,
            batch_id,
            chat_id,
        ),
    )


def append_messages(
    conn: sqlite3.Connection, chat_id: int, messages: list[dict[str, Any]]
) -> int:
    """없는 메시지만 seq 뒤에 추가. 기존 행은 삭제하지 않는다."""
    if not messages:
        return 0
    log.info(
        "sql select parsed_message max seq chat_id=%s",
        chat_id,
    )
    row = conn.execute(
        "SELECT COALESCE(MAX(seq), 0) AS s FROM parsed_message WHERE chat_id = ?",
        (chat_id,),
    ).fetchone()
    seq = int(row["s"] if row else 0)
    log.info(
        "sql insert parsed_message chat_id=%s rows=%s seq_from=%s",
        chat_id,
        len(messages),
        seq + 1,
    )
    for m in messages:
        seq += 1
        conn.execute(
            """
            INSERT INTO parsed_message (
              chat_id, seq, msg_kind, sender, abs_time, body_raw, body_norm, photo_count, line_no
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                chat_id,
                seq,
                m["msg_kind"],
                m.get("sender"),
                m.get("abs_time"),
                m["body_raw"],
                m.get("body_norm"),
                m.get("photo_count"),
                m.get("line_no"),
            ),
        )
    return len(messages)


def replace_messages(
    conn: sqlite3.Connection, chat_id: int, messages: list[dict[str, Any]]
) -> None:
    """해당 chat 메시지 전량 교체 (멱등). 첫 적재에만 사용."""
    log.info("sql delete parsed_message chat_id=%s replace=1", chat_id)
    conn.execute("DELETE FROM parsed_message WHERE chat_id = ?", (chat_id,))
    for m in messages:
        conn.execute(
            """
            INSERT INTO parsed_message (
              chat_id, seq, msg_kind, sender, abs_time, body_raw, body_norm, photo_count, line_no
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                chat_id,
                m["seq"],
                m["msg_kind"],
                m.get("sender"),
                m.get("abs_time"),
                m["body_raw"],
                m.get("body_norm"),
                m.get("photo_count"),
                m.get("line_no"),
            ),
        )


def upsert_photo(
    conn: sqlite3.Connection,
    *,
    rel_path: str,
    file_name: str,
    ext: str | None,
    byte_size: int,
    mtime_ns: int,
    name_time: str | None,
    name_parse_ok: int,
    batch_id: int,
) -> int:
    """사진 upsert."""
    conn.execute(
        """
        INSERT INTO photo_file (
          rel_path, file_name, ext, byte_size, mtime_ns, name_time, name_parse_ok, last_batch_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(rel_path) DO UPDATE SET
          file_name = excluded.file_name,
          ext = excluded.ext,
          byte_size = excluded.byte_size,
          mtime_ns = excluded.mtime_ns,
          name_time = excluded.name_time,
          name_parse_ok = excluded.name_parse_ok,
          last_batch_id = excluded.last_batch_id,
          updated_at = datetime('now')
        """,
        (rel_path, file_name, ext, byte_size, mtime_ns, name_time, name_parse_ok, batch_id),
    )
    row = conn.execute("SELECT id FROM photo_file WHERE rel_path = ?", (rel_path,)).fetchone()
    return int(row["id"])


def ensure_photo_sha_mtime_column(conn: sqlite3.Connection) -> None:
    """해시 시각 컬럼. 이미 있으면 no-op.

    [변경사유]: 매 수집마다 사진 파일을 다시 읽지 않도록, 해시 계산 당시 mtime 을 남긴다.
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(photo_file)").fetchall()}
    if not cols or "sha_mtime_ns" in cols:
        return
    conn.execute("ALTER TABLE photo_file ADD COLUMN sha_mtime_ns INTEGER")
    log.info("schema add column photo_file.sha_mtime_ns")


def stamp_sha_mtime_from_stored(conn: sqlite3.Connection) -> int:
    """SHA가 있고 스탬프가 없는 행에, 현재 저장된 mtime 을 해시 시각으로 찍는다.

    [변경사유]: scan 이 mtime 을 덮어쓰기 전에 호출해야 한다.
    마지막으로 해시된 파일과 같은 mtime 이면 다음 hash 가 파일 바이트를 다시 읽지 않는다.
    """
    ensure_photo_sha_mtime_column(conn)
    cur = conn.execute(
        """
        UPDATE photo_file
        SET sha_mtime_ns = mtime_ns
        WHERE sha256 IS NOT NULL AND sha256 != ''
          AND sha_mtime_ns IS NULL
          AND mtime_ns IS NOT NULL
        """
    )
    stamped = int(cur.rowcount if cur.rowcount is not None else 0)
    log.info("sql sha_mtime stamp rows=%s", stamped)
    return stamped


def update_photo_sha(
    conn: sqlite3.Connection,
    photo_id: int,
    sha256: str,
    sha_mtime_ns: int | None = None,
) -> None:
    """SHA 갱신. sha_mtime_ns 가 있으면 그 파일 시각에 해시한 것으로 기록."""
    if sha_mtime_ns is None:
        log.info("sql update photo_file.sha256 photo_id=%s", photo_id)
        conn.execute(
            "UPDATE photo_file SET sha256 = ? WHERE id = ?",
            (sha256, photo_id),
        )
        return
    log.info(
        "sql update photo_file.sha256+sha_mtime_ns photo_id=%s",
        photo_id,
    )
    conn.execute(
        "UPDATE photo_file SET sha256 = ?, sha_mtime_ns = ? WHERE id = ?",
        (sha256, int(sha_mtime_ns), photo_id),
    )


def exact_group_totals(conn: sqlite3.Connection) -> dict[str, int]:
    """현재 exact 그룹·업로드 제외 장 수."""
    log.info("sql count exact_sha_group + excluded members")
    groups = conn.execute("SELECT COUNT(*) c FROM exact_sha_group").fetchone()["c"]
    excluded = conn.execute(
        "SELECT COUNT(*) c FROM exact_sha_member WHERE excluded_from_upload = 1"
    ).fetchone()["c"]
    return {"exact_groups": int(groups), "excluded_from_upload": int(excluded)}


def refresh_exact_groups_for_shas(
    conn: sqlite3.Connection,
    shas: set[str],
) -> dict[str, int]:
    """바뀐 SHA 만 exact 그룹을 다시 만든다. 대표는 photo id 가 가장 작은 장.

    [변경사유]: 전체 DELETE 후 재삽입은 사진이 늘수록 쓰기 잠금이 길어진다.
    """
    log.info("exact refresh shas=%s", len(shas))
    for sha in sorted(s for s in shas if s):
        gids = conn.execute(
            "SELECT id FROM exact_sha_group WHERE sha256 = ?",
            (sha,),
        ).fetchall()
        for g in gids:
            gid = int(g["id"])
            conn.execute("DELETE FROM exact_sha_member WHERE group_id = ?", (gid,))
            conn.execute("DELETE FROM exact_sha_group WHERE id = ?", (gid,))
        ids = [
            int(r["id"])
            for r in conn.execute(
                "SELECT id FROM photo_file WHERE sha256 = ? ORDER BY id",
                (sha,),
            )
        ]
        log.info("sql exact refresh sha=%s members=%s", sha[:12], len(ids))
        if not ids:
            continue
        cur = conn.execute(
            """
            INSERT INTO exact_sha_group (sha256, representative_photo_id, member_count)
            VALUES (?, ?, ?)
            """,
            (sha, ids[0], len(ids)),
        )
        gid = int(cur.lastrowid)
        for i, pid in enumerate(ids):
            conn.execute(
                """
                INSERT INTO exact_sha_member (
                  group_id, photo_id, is_representative, excluded_from_upload
                ) VALUES (?, ?, ?, ?)
                """,
                (gid, pid, 1 if i == 0 else 0, 0 if i == 0 else 1),
            )
    return exact_group_totals(conn)


def _detach_photo_file_refs(conn: sqlite3.Connection, photo_id: int) -> None:
    """photo_file 삭제 전 FK 차단 해제.

    [변경사유]: exact_sha_group.representative_photo_id 에 ON DELETE 없어 prune IntegrityError
    """
    pid = int(photo_id)
    # ON DELETE 없는 대표 포인터부터 해제
    conn.execute(
        "UPDATE exact_sha_group SET representative_photo_id = NULL "
        "WHERE representative_photo_id = ?",
        (pid,),
    )
    # similar 그룹 대표 (스키마상 SET NULL 이지만 명시)
    try:
        conn.execute(
            "UPDATE similar_image_group SET representative_photo_id = NULL "
            "WHERE representative_photo_id = ?",
            (pid,),
        )
    except sqlite3.Error:
        pass
    # CASCADE 미적용·구 DB 대비 자식 행 선삭제
    for sql in (
        "DELETE FROM exact_sha_member WHERE photo_id = ?",
        "DELETE FROM photo_message_assignment WHERE photo_id = ?",
        "DELETE FROM text_merge_source WHERE photo_id = ?",
        "DELETE FROM photo_signature WHERE photo_id = ?",
        "DELETE FROM similar_image_member WHERE photo_id = ?",
    ):
        try:
            conn.execute(sql, (pid,))
        except sqlite3.Error:
            # 테이블 미존재(구 스키마) 무시
            pass


def prune_missing_photo_files(
    conn: sqlite3.Connection, root: Path
) -> dict[str, int]:
    """
    디스크에 없는 photo_file 행 삭제 후 exact 그룹 재구성.
    [변경사유]: Phase 3.5 P3 — file_missing 잔존으로 fail 누적 방지 (마이그 없음)
    [변경사유]: FK(exact 대표 등) 선해제 후 삭제 — IntegrityError 방지
    [변경사유]: disk_purged_at 있으면 의도적 cleanup — 행 유지
    """
    ensure_disk_purged_column_conn(conn)
    # [변경사유]: 기존 DB는 cmd_run 이 init_schema 를 건너뛰므로 prune 직전에 인덱스 보장
    ensure_text_merge_source_photo_index(conn)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(photo_file)").fetchall()}
    has_purged = "disk_purged_at" in cols
    if has_purged:
        rows = conn.execute(
            "SELECT id, rel_path, disk_purged_at FROM photo_file"
        ).fetchall()
    else:
        rows = conn.execute("SELECT id, rel_path FROM photo_file").fetchall()
    pruned = 0
    skipped_purged = 0
    for r in rows:
        rel = str(r["rel_path"] or "").replace("\\", "/")
        path = root / rel
        if path.is_file():
            continue
        if has_purged and r["disk_purged_at"]:
            skipped_purged += 1
            continue
        pid = int(r["id"])
        log.warning("prune file_missing photo_id=%s rel=%s", pid, rel)
        _detach_photo_file_refs(conn, pid)
        conn.execute("DELETE FROM photo_file WHERE id = ?", (pid,))
        pruned += 1
    exact: dict[str, int] = {"exact_groups": 0, "excluded_from_upload": 0}
    if pruned > 0:
        exact = rebuild_exact_groups(conn)
    return {"pruned": pruned, "skipped_disk_purged": skipped_purged, **exact}


def clear_batch_match_data(conn: sqlite3.Connection, batch_id: int) -> None:
    """배치 매칭 결과 삭제 후 재기록용."""
    conn.execute("DELETE FROM group_text WHERE group_id IN (SELECT id FROM image_group WHERE batch_id=?)", (batch_id,))
    conn.execute("DELETE FROM photo_message_assignment WHERE batch_id = ?", (batch_id,))
    conn.execute("DELETE FROM image_group WHERE batch_id = ?", (batch_id,))
    conn.execute("DELETE FROM review_item WHERE batch_id = ?", (batch_id,))
    conn.execute("DELETE FROM parse_error WHERE batch_id = ?", (batch_id,))


def insert_parse_error(
    conn: sqlite3.Connection,
    *,
    batch_id: int,
    source_rel: str | None,
    line_no: int | None,
    raw_excerpt: str | None,
    error_code: str,
    detail: str | None,
) -> None:
    """오류 upsert."""
    conn.execute(
        """
        INSERT INTO parse_error (batch_id, source_rel, line_no, raw_excerpt, error_code, detail)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(batch_id, source_rel, line_no, error_code) DO UPDATE SET
          raw_excerpt = excluded.raw_excerpt,
          detail = excluded.detail
        """,
        (batch_id, source_rel, line_no, raw_excerpt, error_code, detail),
    )


def rebuild_exact_groups(conn: sqlite3.Connection) -> dict[str, int]:
    """전체 photo_file SHA로 exact 그룹 재구성."""
    conn.execute("DELETE FROM exact_sha_member")
    conn.execute("DELETE FROM exact_sha_group")
    rows = conn.execute(
        "SELECT id, sha256 FROM photo_file WHERE sha256 IS NOT NULL AND sha256 != ''"
    ).fetchall()
    by_sha: dict[str, list[int]] = {}
    for r in rows:
        by_sha.setdefault(r["sha256"], []).append(int(r["id"]))
    groups = 0
    excluded = 0
    for sha, ids in by_sha.items():
        if len(ids) < 1:
            continue
        ids_sorted = sorted(ids)
        rep = ids_sorted[0]
        cur = conn.execute(
            "INSERT INTO exact_sha_group (sha256, representative_photo_id, member_count) VALUES (?, ?, ?)",
            (sha, rep, len(ids_sorted)),
        )
        gid = int(cur.lastrowid)
        groups += 1
        for i, pid in enumerate(ids_sorted):
            excl = 0 if i == 0 else 1
            if excl:
                excluded += 1
            conn.execute(
                """
                INSERT INTO exact_sha_member (group_id, photo_id, is_representative, excluded_from_upload)
                VALUES (?, ?, ?, ?)
                """,
                (gid, pid, 1 if i == 0 else 0, excl),
            )
    return {"exact_groups": groups, "excluded_from_upload": excluded}


def supersede_text_merges(conn: sqlite3.Connection, sha256: str | None = None) -> None:
    """active merge를 superseded로 (되돌리기 이력 보존)."""
    if sha256:
        conn.execute(
            "UPDATE text_merge SET status='superseded' WHERE sha256=? AND status='active'",
            (sha256,),
        )
    else:
        conn.execute("UPDATE text_merge SET status='superseded' WHERE status='active'")


def status_counts(db_path: Path) -> dict[str, int]:
    """건수."""
    if not db_path.is_file():
        return {"db_exists": 0}
    with connect(db_path) as conn:
        out: dict[str, int] = {"db_exists": 1}
        tables = [
            "import_batch",
            "chat_source",
            "parsed_message",
            "photo_file",
            "image_group",
            "photo_message_assignment",
            "exact_sha_group",
            "review_item",
            "parse_error",
        ]
        # Phase2 테이블은 있을 때만
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='text_merge'"
        ).fetchone()
        if row:
            tables.extend(["text_merge", "text_merge_source", "text_merge_conflict"])
        for t in tables:
            r = conn.execute(f"SELECT COUNT(*) AS c FROM {t}").fetchone()
            out[t] = int(r["c"])
            log.info("status table=%s count=%s", t, out[t])
        return out
