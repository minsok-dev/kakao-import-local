# [변경사유]: local retention cleanup Phase1·2
"""cleanup dry-run / apply / tombstone / disk_purged."""

from __future__ import annotations

import os
import time
from pathlib import Path

from kakao_import.cleanup import CleanupConfig, cmd_cleanup, plan_chats, plan_download
from kakao_import.config import Settings
from kakao_import.db import connect, init_schema, prune_missing_photo_files
from kakao_import.ledger import record_uploaded_sha
from kakao_import.tombstone import append_tombstone, names_in_tombstone
from kakao_import.upload import classify_upload_requests


def _settings(tmp: Path, root: Path) -> Settings:
    return Settings(
        export_root=root,
        db_path=tmp / "t.db",
        log_level="WARNING",
        match_tolerance_seconds=60,
        group_text_max_gap_minutes=30,
        different_sender_grace_seconds=120,
        different_sender_max_chars=80,
        merge_mode="balanced",
    )


def _touch_old(path: Path, days: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    old = time.time() - days * 86400 - 60
    os.utime(path, (old, old))


def test_plan_chats_keeps_latest(tmp_path: Path) -> None:
    root = tmp_path / "raw"
    chats = root / "room_a" / "chats"
    old = chats / "old.txt"
    new = chats / "new.txt"
    _touch_old(old, 40)
    new.parent.mkdir(parents=True, exist_ok=True)
    new.write_text("new", encoding="utf-8")
    cfg = CleanupConfig(days_chats=30)
    items = plan_chats(cfg, root)
    assert len(items) == 1
    assert items[0].path.endswith("old.txt")


def test_plan_download_only_if_copied(tmp_path: Path) -> None:
    root = tmp_path / "raw"
    photos = root / "room_a" / "photos"
    photos.mkdir(parents=True)
    name = "KakaoTalk_20260101_120000001.png"
    (photos / name).write_bytes(b"img")
    dl = tmp_path / "download"
    copied = dl / name
    orphan = dl / "KakaoTalk_20260102_120000001.png"
    _touch_old(copied, 20)
    _touch_old(orphan, 20)
    cfg = CleanupConfig(days_download=14, download_dir=dl)
    items = plan_download(cfg, root)
    paths = {Path(i.path).name for i in items}
    assert name in paths
    assert orphan.name not in paths


def test_cleanup_chats_apply(tmp_path: Path) -> None:
    root = tmp_path / "raw"
    chats = root / "room_a" / "chats"
    old = chats / "old.txt"
    new = chats / "new.txt"
    _touch_old(old, 40)
    new.parent.mkdir(parents=True, exist_ok=True)
    new.write_text("keep", encoding="utf-8")
    settings = _settings(tmp_path, root)
    init_schema(settings.db_path)
    cfg = CleanupConfig(
        days_chats=30,
        days_download=14,
        days_runs=60,
        collect_data_dir=tmp_path / "collect_data",
        download_dir=tmp_path / "nodl",
    )
    dry = cmd_cleanup(
        settings, apply=False, only=["chats"], cfg=cfg
    )
    assert dry["counts"].get("chats") == 1
    assert old.is_file()
    out = cmd_cleanup(settings, apply=True, only=["chats"], cfg=cfg)
    assert out["item_count"] == 1
    assert not old.is_file()
    assert new.is_file()


def test_photos_cleanup_tombstone_and_disk_purged(tmp_path: Path) -> None:
    root = tmp_path / "raw"
    room = root / "room_a"
    photos = room / "photos"
    name = "KakaoTalk_20260101_120000001.png"
    f = photos / name
    _touch_old(f, 50)
    settings = _settings(tmp_path, root)
    init_schema(settings.db_path)
    sha = "a" * 64
    with connect(settings.db_path) as conn:
        conn.execute(
            """
            INSERT INTO photo_file (rel_path, file_name, ext, sha256, name_parse_ok)
            VALUES (?, ?, 'png', ?, 1)
            """,
            (f"room_a/photos/{name}", name, sha),
        )
        conn.commit()
    record_uploaded_sha(
        settings.db_path, source_sha256=sha, request_idx=1, next_val="ok"
    )
    cfg = CleanupConfig(
        days_photos=45,
        enable_photos=True,
        collect_data_dir=tmp_path / "cdata",
        download_dir=tmp_path / "nodl",
    )
    out = cmd_cleanup(settings, apply=True, only=["photos"], cfg=cfg)
    assert out["counts"].get("photos") == 1
    assert not f.is_file()
    assert name in names_in_tombstone(room)
    with connect(settings.db_path) as conn:
        row = conn.execute(
            "SELECT disk_purged_at, sha256 FROM photo_file WHERE rel_path = ?",
            (f"room_a/photos/{name}",),
        ).fetchone()
        assert row["disk_purged_at"]
        assert row["sha256"] == sha
        pruned = prune_missing_photo_files(conn, root)
        conn.commit()
    assert pruned["pruned"] == 0
    assert pruned.get("skipped_disk_purged", 0) >= 1


def test_photos_not_deleted_without_ledger(tmp_path: Path) -> None:
    root = tmp_path / "raw"
    photos = root / "room_a" / "photos"
    name = "KakaoTalk_20260101_120000002.png"
    f = photos / name
    _touch_old(f, 50)
    settings = _settings(tmp_path, root)
    init_schema(settings.db_path)
    with connect(settings.db_path) as conn:
        conn.execute(
            """
            INSERT INTO photo_file (rel_path, file_name, ext, sha256, name_parse_ok)
            VALUES (?, ?, 'png', ?, 1)
            """,
            (f"room_a/photos/{name}", name, "b" * 64),
        )
        conn.commit()
    cfg = CleanupConfig(
        days_photos=45,
        enable_photos=True,
        collect_data_dir=tmp_path / "cdata",
        download_dir=tmp_path / "nodl",
    )
    out = cmd_cleanup(settings, apply=True, only=["photos"], cfg=cfg)
    assert out["counts"].get("photos", 0) == 0
    assert f.is_file()


def test_classify_disk_purged_not_file_missing(tmp_path: Path) -> None:
    root = tmp_path / "raw"
    settings = _settings(tmp_path, root)
    init_schema(settings.db_path)
    rel = "room_a/photos/KakaoTalk_20260101_120000003.png"
    with connect(settings.db_path) as conn:
        conn.execute(
            """
            INSERT INTO photo_file (rel_path, file_name, ext, sha256, name_parse_ok, disk_purged_at)
            VALUES (?, 'KakaoTalk_20260101_120000003.png', 'png', ?, 1, datetime('now'))
            """,
            (rel, "c" * 64),
        )
        conn.commit()
    reqs = [
        {
            "file_rel": rel,
            "candidate_key": "media:" + "c" * 64,
            "item": {"local_item_id": "1", "sha256": "c" * 64},
            "matched_messages": [{"body": "hi"}],
        }
    ]
    classified = classify_upload_requests(reqs, root=root, db_path=settings.db_path)
    assert classified["disk_purged_count"] == 1
    assert classified["file_missing_count"] == 0


def test_append_tombstone_roundtrip(tmp_path: Path) -> None:
    room = tmp_path / "room_a"
    room.mkdir()
    append_tombstone(
        room,
        name="KakaoTalk_20260101_120000001.png",
        bucket="non_posters",
        sha256="d" * 64,
    )
    assert "KakaoTalk_20260101_120000001.png" in names_in_tombstone(room)
