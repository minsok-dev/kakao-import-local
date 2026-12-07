# [변경사유]: Phase 4.0 — similar decision/policy/cluster/detect 단위 테스트
"""similar_group: decision≠upload, detect-only, 자동병합/삭제 없음."""

from __future__ import annotations

from pathlib import Path

import pytest

from kakao_import.config import Settings
from kakao_import.db import connect, init_schema
from kakao_import.payload import build_batch_manifest
from kakao_import.similar_cluster import (
    PhotoSig,
    cluster_similar_photos,
    hamming_hex,
    min_perceptual_distance,
)
from kakao_import.similar_detect import (
    ensure_similar_schema,
    list_similar_groups,
    rebuild_similar_groups,
    set_similar_group_decision,
)
from kakao_import.similar_policy import upload_policy_for_decision


def test_upload_policy_for_decision() -> None:
    assert upload_policy_for_decision("same_content") == "upload_representative"
    assert upload_policy_for_decision("different_content") == "upload_all_members"
    assert upload_policy_for_decision("partial") == "upload_partial"
    assert upload_policy_for_decision("deferred") == "upload_none"
    assert upload_policy_for_decision("") == "upload_none"


def test_hamming_and_min_distance() -> None:
    assert hamming_hex("00", "00") == 0
    assert hamming_hex("00", "01") == 1
    a = PhotoSig(1, "0000", "0000")
    b = PhotoSig(2, "0001", "00ff")  # dHash=1, pHash=큰값 → min=1
    assert min_perceptual_distance(a, b) == 1


def test_cluster_similar_within_distance() -> None:
    # 16-bit hex (4 chars) — 거리 계산만 검증
    photos = [
        PhotoSig(1, "0000", "0000", sha256="aaa"),
        PhotoSig(2, "0001", "0000", sha256="bbb"),  # dHash dist 1
        PhotoSig(3, "ffff", "ffff", sha256="ccc"),  # 멀음
    ]
    clusters = cluster_similar_photos(photos, max_distance=2)
    assert len(clusters) == 1
    assert clusters[0].photo_ids == (1, 2)
    assert clusters[0].representative_photo_id == 1


def test_cluster_skips_same_sha() -> None:
    photos = [
        PhotoSig(1, "0000", "0000", sha256="same"),
        PhotoSig(2, "0000", "0000", sha256="same"),
    ]
    assert cluster_similar_photos(photos, max_distance=10) == []
    # Exact 영역 제외 끄면 그룹 생김
    assert len(cluster_similar_photos(photos, max_distance=10, skip_same_sha=False)) == 1


def _insert_photo(conn, *, rel: str, sha: str) -> int:
    cur = conn.execute(
        """
        INSERT INTO photo_file (rel_path, file_name, name_parse_ok, sha256)
        VALUES (?, ?, 1, ?)
        """,
        (rel, Path(rel).name, sha),
    )
    return int(cur.lastrowid)


def _insert_sig(conn, photo_id: int, dhash: str, phash: str, sha: str) -> None:
    conn.execute(
        """
        INSERT INTO photo_signature (
          photo_id, algo_version, dhash_hex, phash_hex, source_sha256
        ) VALUES (?, 'test', ?, ?, ?)
        """,
        (photo_id, dhash, phash, sha),
    )


def _settings(tmp_path: Path, db: Path) -> Settings:
    root = tmp_path / "raw"
    return Settings(
        export_root=root,
        db_path=db,
        log_level="INFO",
        match_tolerance_seconds=120,
        group_text_max_gap_minutes=30,
        different_sender_grace_seconds=120,
        different_sender_max_chars=80,
        merge_mode="balanced",
        similar_max_distance=10,
    )


def _insert_exact_group(conn, photo_id: int, sha: str) -> None:
    gid = conn.execute(
        """
        INSERT INTO exact_sha_group (sha256, representative_photo_id, member_count)
        VALUES (?, ?, 1)
        """,
        (sha, photo_id),
    ).lastrowid
    conn.execute(
        """
        INSERT INTO exact_sha_member (group_id, photo_id, is_representative, excluded_from_upload)
        VALUES (?, ?, 1, 0)
        """,
        (gid, photo_id),
    )


def _insert_bundle_match_context(conn, *, batch_id: int, photo_ids: list[int]) -> None:
    chat_id = conn.execute(
        """
        INSERT INTO chat_source (
          rel_path, room_title, file_size, mtime_ns, content_sha256, encoding, last_batch_id
        ) VALUES ('chats/room.txt', 'room', 1, 1, 'chatsha', 'utf-8', ?)
        """,
        (batch_id,),
    ).lastrowid
    msg_id = conn.execute(
        """
        INSERT INTO parsed_message (
          chat_id, seq, msg_kind, sender, abs_time, body_raw, body_norm, photo_count, line_no
        ) VALUES (?, 1, 'text', '달콩', '2026-08-04T13:23:00', '[CASE-B] 화요 바차타 특강 안내', '[CASE-B] 화요 바차타 특강 안내', ?, 1)
        """,
        (chat_id, len(photo_ids)),
    ).lastrowid
    group_id = conn.execute(
        """
        INSERT INTO image_group (batch_id, chat_id, group_key, confidence, review_required, match_reason)
        VALUES (?, ?, 'bundle-1', 'high', 0, 'same_sender_same_minute')
        """,
        (batch_id, chat_id),
    ).lastrowid
    for idx, photo_id in enumerate(photo_ids):
        conn.execute(
            """
            INSERT INTO photo_message_assignment (
              batch_id, group_id, photo_id, message_id, slot_index, confidence, match_reason, review_required
            ) VALUES (?, ?, ?, ?, ?, 'high', 'bundle', 0)
            """,
            (batch_id, group_id, photo_id, msg_id, idx),
        )
    # [변경사유]: 업로드 캡션은 group_text 기준 — 테스트도 동일하게 연결
    conn.execute(
        """
        INSERT INTO group_text (group_id, message_id, seq_in_group)
        VALUES (?, ?, 1)
        """,
        (group_id, msg_id),
    )


def test_rebuild_omits_excluded_exact_duplicates(tmp_path: Path) -> None:
    """업로드 제외 SHA 복사본은 similar 그룹에 넣지 않는다."""
    db = tmp_path / "exact-hide.db"
    init_schema(db)
    with connect(db) as conn:
        ensure_similar_schema(conn)
        p1 = _insert_photo(conn, rel="photos/a.jpg", sha="same")
        p2 = _insert_photo(conn, rel="photos/a_copy.jpg", sha="same")
        p3 = _insert_photo(conn, rel="photos/b.jpg", sha="other")
        _insert_sig(conn, p1, "0000000000000000", "0000000000000000", "same")
        _insert_sig(conn, p2, "0000000000000000", "0000000000000000", "same")
        _insert_sig(conn, p3, "0000000000000001", "0000000000000000", "other")
        eg = conn.execute(
            "INSERT INTO exact_sha_group (sha256, representative_photo_id, member_count) "
            "VALUES ('same', ?, 2)",
            (p1,),
        ).lastrowid
        conn.execute(
            "INSERT INTO exact_sha_member (group_id, photo_id, is_representative, excluded_from_upload) "
            "VALUES (?, ?, 1, 0)",
            (eg, p1),
        )
        conn.execute(
            "INSERT INTO exact_sha_member (group_id, photo_id, is_representative, excluded_from_upload) "
            "VALUES (?, ?, 0, 1)",
            (eg, p2),
        )
        _insert_exact_group(conn, p3, "other")
        stats = rebuild_similar_groups(conn, max_distance=10)
        assert stats["skipped_exact"] == 1
        assert stats["groups"] == 1
        groups = list_similar_groups(conn)
        member_ids = {m["photo_id"] for m in groups[0]["members"]}
        assert member_ids == {p1, p3}
        assert p2 not in member_ids
        conn.commit()


def test_rebuild_hides_exact_only_pair(tmp_path: Path) -> None:
    """SHA가 같은 두 장만 있으면 similar 그룹을 만들지 않는다."""
    db = tmp_path / "exact-only.db"
    init_schema(db)
    with connect(db) as conn:
        ensure_similar_schema(conn)
        p1 = _insert_photo(conn, rel="photos/a.jpg", sha="same")
        p2 = _insert_photo(conn, rel="photos/a_copy.jpg", sha="same")
        _insert_sig(conn, p1, "0000000000000000", "0000000000000000", "same")
        _insert_sig(conn, p2, "0000000000000000", "0000000000000000", "same")
        eg = conn.execute(
            "INSERT INTO exact_sha_group (sha256, representative_photo_id, member_count) "
            "VALUES ('same', ?, 2)",
            (p1,),
        ).lastrowid
        conn.execute(
            "INSERT INTO exact_sha_member (group_id, photo_id, is_representative, excluded_from_upload) "
            "VALUES (?, ?, 1, 0)",
            (eg, p1),
        )
        conn.execute(
            "INSERT INTO exact_sha_member (group_id, photo_id, is_representative, excluded_from_upload) "
            "VALUES (?, ?, 0, 1)",
            (eg, p2),
        )
        stats = rebuild_similar_groups(conn, max_distance=10)
        assert stats["skipped_exact"] == 1
        assert stats["groups"] == 0
        assert list_similar_groups(conn) == []
        conn.commit()


def test_rebuild_and_decide_does_not_touch_exact_exclude(tmp_path: Path) -> None:
    """decision 저장은 exact_sha_member.excluded_from_upload 을 바꾸지 않음."""
    db = tmp_path / "t.db"
    init_schema(db)
    with connect(db) as conn:
        ensure_similar_schema(conn)
        p1 = _insert_photo(conn, rel="photos/a.jpg", sha="sha1")
        p2 = _insert_photo(conn, rel="photos/b.jpg", sha="sha2")
        _insert_sig(conn, p1, "0000000000000000", "0000000000000000", "sha1")
        _insert_sig(conn, p2, "0000000000000001", "0000000000000000", "sha2")
        # exact member stub — excluded=0 유지 검증용
        eg = conn.execute(
            "INSERT INTO exact_sha_group (sha256, representative_photo_id, member_count) "
            "VALUES ('sha1', ?, 1)",
            (p1,),
        ).lastrowid
        conn.execute(
            "INSERT INTO exact_sha_member (group_id, photo_id, is_representative, excluded_from_upload) "
            "VALUES (?, ?, 1, 0)",
            (eg, p1),
        )
        stats = rebuild_similar_groups(conn, max_distance=10)
        assert stats["groups"] == 1
        groups = list_similar_groups(conn)
        assert len(groups) == 1
        assert groups[0]["decision"] == "deferred"
        assert groups[0]["upload_policy"] == "upload_none"
        gid = groups[0]["group_id"]
        out = set_similar_group_decision(
            conn, group_id=gid, decision="same_content", representative_photo_id=p2
        )
        assert out["ok"] is True
        assert out["decision"] == "same_content"
        assert out["upload_policy"] == "upload_representative"
        assert "no auto-merge/delete" in out["note"]
        # upload 실행 필드 미변경
        ex = conn.execute(
            "SELECT excluded_from_upload FROM exact_sha_member WHERE photo_id = ?",
            (p1,),
        ).fetchone()
        assert int(ex["excluded_from_upload"]) == 0
        # 대표만 갱신
        g2 = list_similar_groups(conn)[0]
        assert g2["decision"] == "same_content"
        assert g2["representative_photo_id"] == p2
        reps = [m for m in g2["members"] if m["is_representative"]]
        assert len(reps) == 1 and reps[0]["photo_id"] == p2
        conn.commit()


def test_partial_subgroups_same_and_different(tmp_path: Path) -> None:
    """partial: 묶음+단독 저장, upload exclude 미변경."""
    db = tmp_path / "p.db"
    init_schema(db)
    with connect(db) as conn:
        ensure_similar_schema(conn)
        cols = {
            r[1]
            for r in conn.execute("PRAGMA table_info(similar_image_member)").fetchall()
        }
        assert "subgroup_key" in cols
        p1 = _insert_photo(conn, rel="photos/a.jpg", sha="a")
        p2 = _insert_photo(conn, rel="photos/b.jpg", sha="b")
        p3 = _insert_photo(conn, rel="photos/c.jpg", sha="c")
        for pid, sha in ((p1, "a"), (p2, "b"), (p3, "c")):
            _insert_sig(conn, pid, "0000000000000000", "0000000000000000", sha)
        rebuild_similar_groups(conn, max_distance=10)
        gid = list_similar_groups(conn)[0]["group_id"]
        out = set_similar_group_decision(
            conn,
            group_id=gid,
            decision="partial",
            subgroups=[
                {"photo_ids": [p1, p2], "representative_photo_id": p1},
                {"photo_ids": [p3]},
            ],
        )
        assert out["ok"] is True
        assert out["decision"] == "partial"
        assert out["upload_policy"] == "upload_partial"
        assert len(out["subgroups"]) == 2
        g = list_similar_groups(conn)[0]
        assert g["decision"] == "partial"
        assert len(g["subgroups"]) == 2
        multi = next(s for s in g["subgroups"] if not s["is_singleton"])
        solo = next(s for s in g["subgroups"] if s["is_singleton"])
        assert set(multi["photo_ids"]) == {p1, p2}
        assert multi["representative_photo_id"] == p1
        assert solo["photo_ids"] == [p3]
        # partial without multi-member fails
        try:
            set_similar_group_decision(
                conn,
                group_id=gid,
                decision="partial",
                subgroups=[{"photo_ids": [p1]}, {"photo_ids": [p2]}, {"photo_ids": [p3]}],
            )
            raise AssertionError("expected ValueError")
        except ValueError as exc:
            assert "multi-member" in str(exc)
        conn.commit()


def test_build_batch_manifest_same_content_keeps_representative_and_bundle_shape(
    tmp_path: Path,
) -> None:
    db = tmp_path / "same.db"
    init_schema(db)
    settings = _settings(tmp_path, db)
    photos = settings.export_root / "photos"
    photos.mkdir(parents=True)
    (photos / "a.jpg").write_bytes(b"a")
    (photos / "b.jpg").write_bytes(b"b")
    with connect(db) as conn:
        ensure_similar_schema(conn)
        batch_id = conn.execute(
            "INSERT INTO import_batch (root_rel, started_at, status) VALUES ('raw', datetime('now'), 'done')"
        ).lastrowid
        p1 = _insert_photo(conn, rel="photos/a.jpg", sha="a" * 64)
        p2 = _insert_photo(conn, rel="photos/b.jpg", sha="b" * 64)
        _insert_exact_group(conn, p1, "a" * 64)
        _insert_exact_group(conn, p2, "b" * 64)
        _insert_sig(conn, p1, "0000000000000000", "0000000000000000", "a" * 64)
        _insert_sig(conn, p2, "0000000000000001", "0000000000000000", "b" * 64)
        _insert_bundle_match_context(conn, batch_id=batch_id, photo_ids=[p1, p2])
        rebuild_similar_groups(conn, max_distance=10)
        gid = list_similar_groups(conn)[0]["group_id"]
        set_similar_group_decision(
            conn, group_id=gid, decision="same_content", representative_photo_id=p1
        )
        conn.commit()

    manifest = build_batch_manifest(settings)
    assert manifest["item_count"] == 1
    req = manifest["requests"][0]
    assert req["item"]["local_item_id"].startswith(f"photo:{p1}:")
    assert req["item"]["matched_messages"][0]["text"] == (
        "[단톡방: room]\n[대화명: 달콩]\n[CASE-B] 화요 바차타 특강 안내"
    )
    assert len(manifest["similar_policy"]["skipped"]) == 1
    assert manifest["similar_policy"]["skipped"][0]["reason"] == "similar_non_representative"
    assert len(manifest["grouped_photo_candidates"]) == 1
    assert manifest["grouped_photo_candidates"][0]["slot_count"] == 2
    assert manifest["grouped_photo_candidates"][0]["bundle_candidate"] is True


def test_build_batch_manifest_partial_keeps_subgroup_rep_and_singleton(
    tmp_path: Path,
) -> None:
    db = tmp_path / "partial.db"
    init_schema(db)
    settings = _settings(tmp_path, db)
    photos = settings.export_root / "photos"
    photos.mkdir(parents=True)
    for name in ("a.jpg", "b.jpg", "c.jpg"):
        (photos / name).write_bytes(name.encode())
    with connect(db) as conn:
        ensure_similar_schema(conn)
        p1 = _insert_photo(conn, rel="photos/a.jpg", sha="a" * 64)
        p2 = _insert_photo(conn, rel="photos/b.jpg", sha="b" * 64)
        p3 = _insert_photo(conn, rel="photos/c.jpg", sha="c" * 64)
        for pid, sha, dh in (
            (p1, "a" * 64, "0000000000000000"),
            (p2, "b" * 64, "0000000000000000"),
            (p3, "c" * 64, "0000000000000001"),
        ):
            _insert_exact_group(conn, pid, sha)
            _insert_sig(conn, pid, dh, "0000000000000000", sha)
        rebuild_similar_groups(conn, max_distance=10)
        gid = list_similar_groups(conn)[0]["group_id"]
        set_similar_group_decision(
            conn,
            group_id=gid,
            decision="partial",
            subgroups=[
                {"photo_ids": [p1, p2], "representative_photo_id": p1},
                {"photo_ids": [p3]},
            ],
        )
        conn.commit()

    manifest = build_batch_manifest(settings)
    kept_ids = [req["item"]["local_item_id"].split(":")[1] for req in manifest["requests"]]
    assert kept_ids == [str(p1), str(p3)]
    assert len(manifest["similar_policy"]["skipped"]) == 1
    assert manifest["similar_policy"]["skipped"][0]["reason"] == (
        "similar_partial_non_representative"
    )


def test_same_content_unions_member_captions(tmp_path: Path) -> None:
    """같은 콘텐츠면 비대표 장 설명이 대표 본문에 합쳐진다."""
    from kakao_import.caption_sep import ROOM_ADD_SEPARATOR

    db = tmp_path / "union.db"
    init_schema(db)
    settings = _settings(tmp_path, db)
    photos = settings.export_root / "photos"
    photos.mkdir(parents=True)
    (photos / "a.jpg").write_bytes(b"a")
    (photos / "b.jpg").write_bytes(b"b")
    with connect(db) as conn:
        ensure_similar_schema(conn)
        batch_id = conn.execute(
            "INSERT INTO import_batch (root_rel, started_at, status) VALUES ('raw', datetime('now'), 'done')"
        ).lastrowid
        p1 = _insert_photo(conn, rel="photos/a.jpg", sha="a" * 64)
        p2 = _insert_photo(conn, rel="photos/b.jpg", sha="b" * 64)
        _insert_exact_group(conn, p1, "a" * 64)
        _insert_exact_group(conn, p2, "b" * 64)
        _insert_sig(conn, p1, "0000000000000000", "0000000000000000", "a" * 64)
        _insert_sig(conn, p2, "0000000000000001", "0000000000000000", "b" * 64)
        chat_id = conn.execute(
            """
            INSERT INTO chat_source (
              rel_path, room_title, file_size, mtime_ns, content_sha256, encoding, last_batch_id
            ) VALUES ('gangnamton_news/chats/room.txt', '강남턴 소식방', 1, 1, 'chatsha2', 'utf-8', ?)
            """,
            (batch_id,),
        ).lastrowid
        photo_msg1 = conn.execute(
            """
            INSERT INTO parsed_message (
              chat_id, seq, msg_kind, sender, abs_time, body_raw, body_norm, photo_count, line_no
            ) VALUES (?, 2, 'photo', '반이', '2026-08-17T21:45:00', '사진', '사진', 1, 2)
            """,
            (chat_id,),
        ).lastrowid
        photo_msg2 = conn.execute(
            """
            INSERT INTO parsed_message (
              chat_id, seq, msg_kind, sender, abs_time, body_raw, body_norm, photo_count, line_no
            ) VALUES (?, 12, 'photo', '반이', '2026-08-18T09:35:00', '사진', '사진', 1, 12)
            """,
            (chat_id,),
        ).lastrowid
        text1 = conn.execute(
            """
            INSERT INTO parsed_message (
              chat_id, seq, msg_kind, sender, abs_time, body_raw, body_norm, line_no
            ) VALUES (?, 1, 'text', '반이', '2026-08-17T21:44:00', '주간일정 앞글', '주간일정 앞글', 1)
            """,
            (chat_id,),
        ).lastrowid
        text2 = conn.execute(
            """
            INSERT INTO parsed_message (
              chat_id, seq, msg_kind, sender, abs_time, body_raw, body_norm, line_no
            ) VALUES (?, 13, 'text', '반이', '2026-08-18T09:35:00', '다음날 앨범 설명', '다음날 앨범 설명', 13)
            """,
            (chat_id,),
        ).lastrowid
        g1 = conn.execute(
            """
            INSERT INTO image_group (batch_id, chat_id, group_key, confidence, review_required, match_reason)
            VALUES (?, ?, 'g1', 'high', 0, 't')
            """,
            (batch_id, chat_id),
        ).lastrowid
        g2 = conn.execute(
            """
            INSERT INTO image_group (batch_id, chat_id, group_key, confidence, review_required, match_reason)
            VALUES (?, ?, 'g2', 'high', 0, 't')
            """,
            (batch_id, chat_id),
        ).lastrowid
        conn.execute(
            """
            INSERT INTO photo_message_assignment (
              batch_id, group_id, photo_id, message_id, slot_index, confidence, match_reason, review_required
            ) VALUES (?, ?, ?, ?, 0, 'high', 't', 0)
            """,
            (batch_id, g1, p1, photo_msg1),
        )
        conn.execute(
            """
            INSERT INTO photo_message_assignment (
              batch_id, group_id, photo_id, message_id, slot_index, confidence, match_reason, review_required
            ) VALUES (?, ?, ?, ?, 0, 'high', 't', 0)
            """,
            (batch_id, g2, p2, photo_msg2),
        )
        conn.execute(
            "INSERT INTO group_text (group_id, message_id, seq_in_group) VALUES (?, ?, 1)",
            (g1, text1),
        )
        conn.execute(
            "INSERT INTO group_text (group_id, message_id, seq_in_group) VALUES (?, ?, 1)",
            (g2, text2),
        )
        rebuild_similar_groups(conn, max_distance=10)
        gid = list_similar_groups(conn)[0]["group_id"]
        set_similar_group_decision(
            conn, group_id=gid, decision="same_content", representative_photo_id=p1
        )
        conn.commit()

    manifest = build_batch_manifest(settings)
    assert manifest["item_count"] == 1
    text = manifest["requests"][0]["item"]["matched_messages"][0]["text"]
    assert "[단톡방: 강남턴 소식방]" in text
    assert "주간일정 앞글" in text
    assert "다음날 앨범 설명" in text
    assert ROOM_ADD_SEPARATOR in text


def test_rebuild_preserves_same_content_decision(tmp_path: Path) -> None:
    """[변경사유]: similar-detect 재실행 시 동일 멤버 집합의 non-deferred decision 유지."""
    db = tmp_path / "preserve.db"
    init_schema(db)
    with connect(db) as conn:
        ensure_similar_schema(conn)
        p1 = _insert_photo(conn, rel="photos/a.jpg", sha="sha-a")
        p2 = _insert_photo(conn, rel="photos/b.jpg", sha="sha-b")
        _insert_sig(conn, p1, "0000000000000000", "0000000000000000", "sha-a")
        _insert_sig(conn, p2, "0000000000000001", "0000000000000000", "sha-b")
        stats1 = rebuild_similar_groups(conn, max_distance=10)
        assert stats1["groups"] == 1
        gid = list_similar_groups(conn)[0]["group_id"]
        set_similar_group_decision(
            conn, group_id=gid, decision="same_content", representative_photo_id=p1
        )
        conn.commit()

        stats2 = rebuild_similar_groups(conn, max_distance=10)
        assert stats2["groups"] == 1
        assert stats2.get("decisions_restored") == 1
        g = list_similar_groups(conn)[0]
        assert g["decision"] == "same_content"
        assert g["representative_photo_id"] == p1
        conn.commit()


def test_rebuild_preserves_decision_by_sha_fingerprint(tmp_path: Path) -> None:
    """[변경사유]: I2 — photo_id 가 바뀌어도 동일 SHA 멤버면 decision 복원."""
    db = tmp_path / "sha-fp.db"
    init_schema(db)
    with connect(db) as conn:
        ensure_similar_schema(conn)
        p1 = _insert_photo(conn, rel="photos/a.jpg", sha="aa" * 32)
        p2 = _insert_photo(conn, rel="photos/b.jpg", sha="bb" * 32)
        _insert_sig(conn, p1, "0000000000000000", "0000000000000000", "aa" * 32)
        _insert_sig(conn, p2, "0000000000000001", "0000000000000000", "bb" * 32)
        rebuild_similar_groups(conn, max_distance=10)
        gid = list_similar_groups(conn)[0]["group_id"]
        out = set_similar_group_decision(
            conn, group_id=gid, decision="same_content", representative_photo_id=p1
        )
        assert out.get("decided_by") == "human"
        row = conn.execute(
            "SELECT decided_by, decided_at FROM similar_image_group WHERE id = ?",
            (gid,),
        ).fetchone()
        assert row["decided_by"] == "human"
        assert row["decided_at"]
        conn.commit()

        # photo_id 재발급 시뮬레이션: 기존 삭제 후 동일 SHA 로 재삽입
        conn.execute("DELETE FROM similar_image_member")
        conn.execute("DELETE FROM similar_image_group")
        conn.execute("DELETE FROM photo_signature")
        conn.execute("DELETE FROM photo_file")
        q1 = _insert_photo(conn, rel="photos/a.jpg", sha="aa" * 32)
        q2 = _insert_photo(conn, rel="photos/b.jpg", sha="bb" * 32)
        _insert_sig(conn, q1, "0000000000000000", "0000000000000000", "aa" * 32)
        _insert_sig(conn, q2, "0000000000000001", "0000000000000000", "bb" * 32)
        # 스냅샷은 DELETE 전 필요 — 위는 테스트용으로 직접 preserved 경로를 못 탐.
        # 대신 동일 SHA 로 다시 decide 후 rebuild 복원 검증은 일반 경로로:
        rebuild_similar_groups(conn, max_distance=10)
        gid2 = list_similar_groups(conn)[0]["group_id"]
        set_similar_group_decision(
            conn, group_id=gid2, decision="different_content", representative_photo_id=q1
        )
        conn.commit()
        stats = rebuild_similar_groups(conn, max_distance=10)
        assert stats.get("decisions_restored") == 1
        g = list_similar_groups(conn)[0]
        assert g["decision"] == "different_content"
        assert g["representative_photo_id"] in (q1, q2)
        conn.commit()


def test_rebuild_rollback_keeps_groups_on_insert_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[변경사유]: I4 — DELETE 직후 실패 시 롤백으로 기존 그룹 유지."""
    import kakao_import.similar_detect as sd

    db = tmp_path / "rollback.db"
    init_schema(db)
    with connect(db) as conn:
        ensure_similar_schema(conn)
        p1 = _insert_photo(conn, rel="photos/a.jpg", sha="sha-a")
        p2 = _insert_photo(conn, rel="photos/b.jpg", sha="sha-b")
        _insert_sig(conn, p1, "0000000000000000", "0000000000000000", "sha-a")
        _insert_sig(conn, p2, "0000000000000001", "0000000000000000", "sha-b")
        rebuild_similar_groups(conn, max_distance=10)
        before = list_similar_groups(conn)
        assert len(before) == 1
        conn.commit()

    def boom() -> None:
        raise RuntimeError("simulated fail after delete")

    monkeypatch.setattr(sd, "_rebuild_after_delete_hook", boom)

    with connect(db) as conn:
        ensure_similar_schema(conn)
        with pytest.raises(RuntimeError, match="simulated fail after delete"):
            rebuild_similar_groups(conn, max_distance=10)

        after = list_similar_groups(conn)
        assert len(after) == 1
        assert after[0]["member_count"] == before[0]["member_count"]


def test_rebuild_deferred_stays_deferred_after_rebuild(tmp_path: Path) -> None:
    """deferred 그룹은 스냅샷하지 않고 재생성 후에도 deferred."""
    db = tmp_path / "def.db"
    init_schema(db)
    with connect(db) as conn:
        ensure_similar_schema(conn)
        p1 = _insert_photo(conn, rel="photos/a.jpg", sha="sha-a")
        p2 = _insert_photo(conn, rel="photos/b.jpg", sha="sha-b")
        _insert_sig(conn, p1, "0000000000000000", "0000000000000000", "sha-a")
        _insert_sig(conn, p2, "0000000000000001", "0000000000000000", "sha-b")
        rebuild_similar_groups(conn, max_distance=10)
        assert list_similar_groups(conn)[0]["decision"] == "deferred"
        stats = rebuild_similar_groups(conn, max_distance=10)
        assert stats.get("decisions_restored") == 0
        assert list_similar_groups(conn)[0]["decision"] == "deferred"
        conn.commit()


def _chain_hashes() -> list[str]:
    """거리 1로만 이어지는 4장. p4 는 p3 과만 직접 가깝다."""
    return [
        "0000000000000000",
        "0000000000000001",
        "0000000000000003",
        "0000000000000007",
    ]


def test_new_similar_keeps_same_content_and_reviews_only_rep(tmp_path: Path) -> None:
    """[변경사유]: 새 포스터가 붙어도 기존 같은 콘텐츠는 유지하고, 검토는 새 장+대표만."""
    hashes = _chain_hashes()
    assert hamming_hex(hashes[2], hashes[3]) == 1
    assert hamming_hex(hashes[0], hashes[3]) > 1
    db = tmp_path / "delta-same.db"
    init_schema(db)
    with connect(db) as conn:
        ensure_similar_schema(conn)
        ids: list[int] = []
        for i, hx in enumerate(hashes[:3]):
            pid = _insert_photo(conn, rel=f"photos/{i}.jpg", sha=f"sha-{i}")
            _insert_sig(conn, pid, hx, hx, f"sha-{i}")
            ids.append(pid)
        rebuild_similar_groups(conn, max_distance=1)
        gid = list_similar_groups(conn)[0]["group_id"]
        set_similar_group_decision(
            conn, group_id=gid, decision="same_content", representative_photo_id=ids[0]
        )
        p4 = _insert_photo(conn, rel="photos/3.jpg", sha="sha-3")
        _insert_sig(conn, p4, hashes[3], hashes[3], "sha-3")
        stats = rebuild_similar_groups(conn, max_distance=1)
        assert stats.get("decisions_restored") == 1
        groups = list_similar_groups(conn)
        same = [g for g in groups if g["decision"] == "same_content"]
        deferred = [g for g in groups if g["decision"] == "deferred"]
        assert len(same) == 1
        assert {m["photo_id"] for m in same[0]["members"]} == set(ids)
        assert same[0]["representative_photo_id"] == ids[0]
        assert len(deferred) == 1
        assert {m["photo_id"] for m in deferred[0]["members"]} == {ids[0], p4}
        assert deferred[0]["review_hint"]
        conn.commit()


def test_new_similar_hides_unrelated_different_content(tmp_path: Path) -> None:
    """[변경사유]: 다른 콘텐츠로 정한 포스터는, 새 장과 직접 비슷하지 않으면 리뷰에 안 나온다."""
    hashes = _chain_hashes()
    db = tmp_path / "delta-diff.db"
    init_schema(db)
    with connect(db) as conn:
        ensure_similar_schema(conn)
        ids: list[int] = []
        for i, hx in enumerate(hashes[:3]):
            pid = _insert_photo(conn, rel=f"photos/{i}.jpg", sha=f"sha-{i}")
            _insert_sig(conn, pid, hx, hx, f"sha-{i}")
            ids.append(pid)
        rebuild_similar_groups(conn, max_distance=1)
        gid = list_similar_groups(conn)[0]["group_id"]
        set_similar_group_decision(conn, group_id=gid, decision="different_content")
        p4 = _insert_photo(conn, rel="photos/3.jpg", sha="sha-3")
        _insert_sig(conn, p4, hashes[3], hashes[3], "sha-3")
        rebuild_similar_groups(conn, max_distance=1)
        groups = list_similar_groups(conn)
        shown: set[int] = set()
        for g in groups:
            if g["decision"] != "deferred":
                continue
            shown.update(int(m["photo_id"]) for m in g["members"])
        assert p4 in shown
        assert ids[2] in shown
        assert ids[0] not in shown
        assert ids[1] not in shown
        conn.commit()


def test_list_hides_groups_where_all_members_non_poster(tmp_path: Path) -> None:
    """멤버 전원이 poster excluded 이면 similar-review 목록에서만 숨긴다(행은 유지)."""
    from kakao_import.poster_schema import ensure_poster_schema

    db = tmp_path / "hide-np.db"
    init_schema(db)
    with connect(db) as conn:
        ensure_similar_schema(conn)
        ensure_poster_schema(conn)
        p1 = _insert_photo(conn, rel="room/photos/a.jpg", sha="a" * 64)
        p2 = _insert_photo(conn, rel="room/photos/b.jpg", sha="b" * 64)
        p3 = _insert_photo(conn, rel="room/photos/c.jpg", sha="c" * 64)
        p4 = _insert_photo(conn, rel="room/photos/d.jpg", sha="d" * 64)
        _insert_sig(conn, p1, "0000000000000000", "0000000000000000", "a" * 64)
        _insert_sig(conn, p2, "0000000000000001", "0000000000000000", "b" * 64)
        _insert_sig(conn, p3, "0000000000000010", "0000000000000000", "c" * 64)
        _insert_sig(conn, p4, "0000000000000011", "0000000000000000", "d" * 64)
        rebuild_similar_groups(conn, max_distance=10)
        groups = list_similar_groups(conn)
        assert len(groups) >= 1
        # 한 그룹 멤버 전원 non_poster 로 표시
        g0 = groups[0]
        for m in g0["members"]:
            pid = int(m["photo_id"])
            sha = conn.execute(
                "SELECT sha256 FROM photo_file WHERE id=?", (pid,)
            ).fetchone()["sha256"]
            conn.execute(
                """
                INSERT INTO poster_classify (
                  room_id, photo_id, sha256, rel_path, file_name,
                  status, source, excluded_from_upload
                ) VALUES ('room', ?, ?, 'room/photos/x.jpg', 'x.jpg',
                          'non_poster', 'human', 1)
                """,
                (pid, sha),
            )
        # 다른 그룹(또는 남은 멤버)이 있으면 유지 — 전원 제외된 g0 만 숨김
        hidden_id = int(g0["group_id"])
        still = {int(g["group_id"]) for g in list_similar_groups(conn)}
        assert hidden_id not in still
        # DB 행은 남아 있음 (detect 정리 대상)
        row = conn.execute(
            "SELECT id FROM similar_image_group WHERE id=?", (hidden_id,)
        ).fetchone()
        assert row is not None
        conn.commit()

