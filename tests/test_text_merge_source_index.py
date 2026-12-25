# [변경사유]: prune DELETE 가 text_merge_source 풀스캔하지 않도록 photo_id 인덱스 고정
"""text_merge_source photo_id index."""

from __future__ import annotations

from pathlib import Path

from kakao_import.db import (
    connect,
    ensure_text_merge_source_photo_index,
    init_schema,
    prune_missing_photo_files,
)


def _plan(conn, sql: str) -> str:
    rows = conn.execute(f"EXPLAIN QUERY PLAN {sql}").fetchall()
    return " ".join(str(r[-1]) for r in rows)


def test_init_schema_creates_text_merge_source_photo_index(tmp_path: Path) -> None:
    db = tmp_path / "t.db"
    init_schema(db)
    with connect(db) as conn:
        idx = conn.execute(
            """
            SELECT name FROM sqlite_master
            WHERE type = 'index' AND name = 'idx_text_merge_source_photo'
            """
        ).fetchone()
        assert idx is not None
        plan = _plan(conn, "DELETE FROM text_merge_source WHERE photo_id = 1")
        assert "idx_text_merge_source_photo" in plan
        assert "SCAN text_merge_source" not in plan


def test_ensure_creates_index_on_existing_db_missing_index(tmp_path: Path) -> None:
    db = tmp_path / "t.db"
    init_schema(db)
    with connect(db) as conn:
        conn.execute("DROP INDEX IF EXISTS idx_text_merge_source_photo")
        conn.commit()
        gone = conn.execute(
            """
            SELECT name FROM sqlite_master
            WHERE type = 'index' AND name = 'idx_text_merge_source_photo'
            """
        ).fetchone()
        assert gone is None
        # [변경사유]: 기존 운영 DB처럼 인덱스 없는 상태에서 ensure 가 다시 만든다
        ensure_text_merge_source_photo_index(conn)
        conn.commit()
        idx = conn.execute(
            """
            SELECT name FROM sqlite_master
            WHERE type = 'index' AND name = 'idx_text_merge_source_photo'
            """
        ).fetchone()
        assert idx is not None
        plan = _plan(conn, "DELETE FROM text_merge_source WHERE photo_id = 1")
        assert "idx_text_merge_source_photo" in plan


def test_prune_creates_missing_photo_index_then_deletes(tmp_path: Path) -> None:
    db = tmp_path / "t.db"
    init_schema(db)
    root = tmp_path / "raw"
    photos = root / "photos"
    photos.mkdir(parents=True)
    (photos / "ok.jpg").write_bytes(b"1")
    with connect(db) as conn:
        conn.execute("DROP INDEX IF EXISTS idx_text_merge_source_photo")
        conn.execute(
            """
            INSERT INTO photo_file (rel_path, file_name, name_parse_ok)
            VALUES ('photos/ok.jpg', 'ok.jpg', 1)
            """
        )
        miss_id = conn.execute(
            """
            INSERT INTO photo_file (rel_path, file_name, name_parse_ok, sha256)
            VALUES ('photos/missing.jpg', 'missing.jpg', 1, 'deadbeef')
            """
        ).lastrowid
        merge_id = conn.execute(
            """
            INSERT INTO text_merge (sha256, mode, decision, before_json)
            VALUES ('deadbeef', 'safe', 'collapse', '{}')
            """
        ).lastrowid
        conn.execute(
            """
            INSERT INTO text_merge_source (merge_id, photo_id, body_raw)
            VALUES (?, ?, 'caption')
            """,
            (merge_id, miss_id),
        )
        conn.commit()
        r = prune_missing_photo_files(conn, root)
        conn.commit()
        assert r["pruned"] == 1
        idx = conn.execute(
            """
            SELECT name FROM sqlite_master
            WHERE type = 'index' AND name = 'idx_text_merge_source_photo'
            """
        ).fetchone()
        assert idx is not None
        left_src = conn.execute(
            "SELECT COUNT(*) c FROM text_merge_source WHERE photo_id = ?",
            (miss_id,),
        ).fetchone()["c"]
        assert left_src == 0
        left_photo = conn.execute("SELECT COUNT(*) c FROM photo_file").fetchone()["c"]
        assert left_photo == 1
