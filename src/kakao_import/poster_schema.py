# [변경사유]: 007 포스터 분류 스키마 — exact_sha_member 와 분리
"""포스터 분류 SQLite."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from kakao_import.config import PROJECT_ROOT
from kakao_import.logging_util import get_logger

log = get_logger(__name__)
SCHEMA_SQL_POSTER = PROJECT_ROOT / "sql" / "007_poster_classify.sql"
# [변경사유]: I6/B2 — dataset sync 이력
SCHEMA_SQL_POSTER_SYNC = PROJECT_ROOT / "sql" / "010_poster_sync_log.sql"
# [변경사유]: 이미 있으면 executescript(스키마 배타 잠금)를 다시 돌리지 않는다
_POSTER_SCHEMA_OBJECTS = (
    "poster_embedding",
    "poster_classify",
    "poster_model_meta",
    "idx_poster_classify_sha",
    "idx_poster_classify_excl",
)
_POSTER_SYNC_OBJECTS = (
    "poster_sync_log",
    "idx_poster_sync_log_sha",
    "idx_poster_sync_log_at",
)


def poster_tables_exist(conn: sqlite3.Connection) -> bool:
    """poster_classify 테이블 여부."""
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='poster_classify'"
    ).fetchone()
    return row is not None


def _schema_objects_exist(conn: sqlite3.Connection, names: tuple[str, ...]) -> bool:
    """sqlite_master 에 테이블·인덱스가 모두 있는지. 없으면 스키마 적용이 필요하다."""
    placeholders = ",".join("?" * len(names))
    rows = conn.execute(
        f"SELECT name FROM sqlite_master WHERE name IN ({placeholders})",
        names,
    ).fetchall()
    have = {str(r[0]) for r in rows}
    return set(names).issubset(have)


def ensure_poster_schema(conn: sqlite3.Connection) -> None:
    """007·010이 없을 때만 적용한다.

    [변경사유]: 매 라벨마다 executescript 하면 schema_meta 쓰기·DDL 배타 잠금으로
    database is locked 가 난다. 객체가 있으면 조회만 하고 끝낸다.
    """
    if not SCHEMA_SQL_POSTER.is_file():
        log.warning("poster schema missing path=%s", SCHEMA_SQL_POSTER)
        return
    need_007 = not _schema_objects_exist(conn, _POSTER_SCHEMA_OBJECTS)
    need_010 = SCHEMA_SQL_POSTER_SYNC.is_file() and not _schema_objects_exist(
        conn, _POSTER_SYNC_OBJECTS
    )
    log.info("poster schema check apply007=%s apply010=%s", need_007, need_010)
    if need_007:
        conn.executescript(SCHEMA_SQL_POSTER.read_text(encoding="utf-8"))
        log.info("init_schema sql=%s", SCHEMA_SQL_POSTER.name)
    # [변경사유]: B2 — sync 이력 테이블. 007과 따로, 없을 때만 적용
    if need_010:
        conn.executescript(SCHEMA_SQL_POSTER_SYNC.read_text(encoding="utf-8"))
        log.info("init_schema sql=%s", SCHEMA_SQL_POSTER_SYNC.name)


def excluded_poster_shas(conn: sqlite3.Connection) -> set[str]:
    """업로드에서 뺄 sha256 (human poster 가 있으면 그 sha 는 빼지 않음)."""
    if not poster_tables_exist(conn):
        return set()
    # [변경사유]: 사람 포스터 확정이 모델 제외보다 우선
    rows = conn.execute(
        """
        SELECT lower(sha256) AS sha
        FROM poster_classify
        WHERE IFNULL(excluded_from_upload, 0) = 1
          AND lower(sha256) NOT IN (
            SELECT lower(sha256) FROM poster_classify
            WHERE source = 'human' AND status = 'poster'
          )
        """
    ).fetchall()
    return {str(r["sha"]) for r in rows if r["sha"]}


def excluded_poster_photo_ids(conn: sqlite3.Connection) -> set[int]:
    """similar-detect 에서 빼 둘 photo_id."""
    if not poster_tables_exist(conn):
        return set()
    shas = excluded_poster_shas(conn)
    if not shas:
        return set()
    ids: set[int] = set()
    for sha in shas:
        for r in conn.execute(
            "SELECT id FROM photo_file WHERE lower(sha256) = ?", (sha,)
        ).fetchall():
            ids.add(int(r["id"]))
    log.info("poster similar-skip photos=%s shas=%s", len(ids), len(shas))
    return ids


def has_any_classify_for_sha(conn: sqlite3.Connection, sha256: str) -> bool:
    """해당 sha에 poster_classify 행이 하나라도 있으면 True."""
    if not poster_tables_exist(conn):
        return False
    row = conn.execute(
        "SELECT 1 FROM poster_classify WHERE lower(sha256) = ? LIMIT 1",
        (sha256.lower(),),
    ).fetchone()
    return row is not None


def classified_sha_set(conn: sqlite3.Connection) -> set[str]:
    """poster_classify 가 있는 sha256 전체. 업로드 루프 N회 조회 대신 1회."""
    if not poster_tables_exist(conn):
        return set()
    rows = conn.execute("SELECT DISTINCT lower(sha256) AS sha FROM poster_classify").fetchall()
    return {str(r["sha"]) for r in rows if r["sha"]}


def get_classify_row(
    conn: sqlite3.Connection, room_id: str, sha256: str
) -> dict[str, Any] | None:
    """단건 조회."""
    if not poster_tables_exist(conn):
        return None
    row = conn.execute(
        """
        SELECT * FROM poster_classify
        WHERE room_id = ? AND lower(sha256) = ?
        """,
        (room_id, sha256.lower()),
    ).fetchone()
    return dict(row) if row else None


def _classify_filters(
    *,
    room_id: str | None = None,
    status: str | None = None,
    source: str | None = None,
    excluded_only: bool = False,
) -> tuple[list[str], list[Any]]:
    """poster_classify 목록·집계가 같은 WHERE 를 쓰게 한다."""
    where: list[str] = []
    params: list[Any] = []
    if room_id:
        where.append("pc.room_id = ?")
        params.append(room_id)
    if status:
        where.append("pc.status = ?")
        params.append(status)
    if source:
        where.append("pc.source = ?")
        params.append(source)
    if excluded_only:
        where.append("IFNULL(pc.excluded_from_upload, 0) = 1")
    return where, params


def summarize_classify_rows(
    conn: sqlite3.Connection,
    *,
    room_id: str | None = None,
    status: str | None = None,
    source: str | None = None,
    excluded_only: bool = False,
) -> dict[str, int]:
    """필터에 맞는 건수. 페이지 목록과 별도로 집계한다."""
    empty = {
        "total": 0,
        "poster": 0,
        "uncertain": 0,
        "non_poster": 0,
        "excluded": 0,
        "human": 0,
    }
    if not poster_tables_exist(conn):
        return empty
    where, params = _classify_filters(
        room_id=room_id,
        status=status,
        source=source,
        excluded_only=excluded_only,
    )
    sql = """
        SELECT
          COUNT(*) AS total,
          IFNULL(SUM(CASE WHEN pc.status = 'poster' THEN 1 ELSE 0 END), 0) AS poster,
          IFNULL(SUM(CASE WHEN pc.status = 'uncertain' THEN 1 ELSE 0 END), 0) AS uncertain,
          IFNULL(SUM(CASE WHEN pc.status = 'non_poster' THEN 1 ELSE 0 END), 0) AS non_poster,
          IFNULL(SUM(CASE WHEN IFNULL(pc.excluded_from_upload, 0) = 1 THEN 1 ELSE 0 END), 0)
            AS excluded,
          IFNULL(SUM(CASE WHEN pc.source = 'human' THEN 1 ELSE 0 END), 0) AS human
        FROM poster_classify pc
    """
    if where:
        sql += "\nWHERE " + " AND ".join(where)
    log.info(
        "poster-classify summarize sql=%s params=%s",
        " ".join(sql.split()),
        params,
    )
    row = conn.execute(sql, tuple(params)).fetchone()
    if row is None:
        return empty
    return {
        "total": int(row["total"] or 0),
        "poster": int(row["poster"] or 0),
        "uncertain": int(row["uncertain"] or 0),
        "non_poster": int(row["non_poster"] or 0),
        "excluded": int(row["excluded"] or 0),
        "human": int(row["human"] or 0),
    }


def list_classify_rows(
    conn: sqlite3.Connection,
    *,
    room_id: str | None = None,
    status: str | None = None,
    source: str | None = None,
    excluded_only: bool = False,
    limit: int | None = None,
    offset: int | None = None,
) -> list[dict[str, Any]]:
    """포스터 분류 목록 조회 (브라우저 리뷰 UI용)."""
    if not poster_tables_exist(conn):
        return []
    where, params = _classify_filters(
        room_id=room_id,
        status=status,
        source=source,
        excluded_only=excluded_only,
    )
    sql = """
        SELECT
          pc.id,
          pc.room_id,
          pc.photo_id,
          pc.sha256,
          pc.rel_path,
          pc.file_name,
          pc.model_version,
          pc.poster_score,
          pc.status,
          pc.source,
          pc.excluded_from_upload,
          pc.classified_at
        FROM poster_classify pc
    """
    if where:
        sql += "\nWHERE " + " AND ".join(where)
    sql += "\nORDER BY pc.classified_at DESC, pc.id DESC"
    if limit is not None and limit > 0:
        sql += "\nLIMIT ?"
        params.append(limit)
        # [변경사유]: 리뷰 UI 20장 페이지. OFFSET 은 LIMIT 과 같이만 쓴다
        if offset is not None and offset > 0:
            sql += " OFFSET ?"
            params.append(offset)
    log.info(
        "poster-classify list sql=%s params=%s",
        " ".join(sql.split()),
        params,
    )
    rows = conn.execute(sql, tuple(params)).fetchall()
    return [dict(r) for r in rows]


# [변경사유]: prune 후 photo_id SET NULL 된 고아 판정이 리뷰 목록에 남아 "이미지 없음"으로 쌓임
# [변경사유]: lower() 양쪽에 걸면 idx_photo_sha 를 못 써서 /api/items 가 수십 초 걸림 → 저장 형식(소문자 hex) 그대로 조인
_ORPHAN_COUNT_SQL = """
    SELECT COUNT(*) AS n
    FROM poster_classify pc
    LEFT JOIN photo_file pf ON pf.sha256 = pc.sha256
    WHERE pc.photo_id IS NULL
      AND pf.id IS NULL
"""

_ORPHAN_DELETE_SQL = """
    DELETE FROM poster_classify
    WHERE id IN (
      SELECT pc.id
      FROM poster_classify pc
      LEFT JOIN photo_file pf ON pf.sha256 = pc.sha256
      WHERE pc.photo_id IS NULL
        AND pf.id IS NULL
    )
"""


def count_orphan_classify_rows(conn: sqlite3.Connection) -> int:
    """photo_file 이 없는 poster_classify 고아 건수."""
    if not poster_tables_exist(conn):
        return 0
    row = conn.execute(_ORPHAN_COUNT_SQL).fetchone()
    return int(row["n"] or 0) if row else 0


def purge_orphan_classify_rows(conn: sqlite3.Connection) -> dict[str, int]:
    """파일·photo_file 이 없는 고아 판정만 삭제. 같은 sha 파일이 있으면 유지.

    [변경사유]: 사람 non_poster 로 찍지 않고 목록만 정리. 재수집 시 모델이 다시 판정한다.
    """
    if not poster_tables_exist(conn):
        return {"deleted": 0}
    before = count_orphan_classify_rows(conn)
    conn.execute(_ORPHAN_DELETE_SQL)
    deleted = before
    log.info("poster-classify purge orphans deleted=%s", deleted)
    return {"deleted": deleted}
