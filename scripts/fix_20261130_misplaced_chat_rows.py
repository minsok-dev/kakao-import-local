# [변경사유]: 저장 창 폴더 오류로 다른 방 txt 가 파싱되어 붙은 parsed_message 정리 (1회성)
"""
다른 방 대화가 잘못 붙은 parsed_message 삭제.

- gyeonggi_latin_news(chat 1528) 에 붙은 hongton_latin 대화 1313줄 (2026-11-30 19:13 parse)
- musica_bachata(chat 1533) 에 붙은 ksf_salva_tour 대화 115줄 (2026-11-20 17:15 parse)

기본은 확인만 한다. --apply 일 때만 삭제한다.
수집/업로드 스케줄이 돌지 않는 시간에 서버 PC 에서 실행한다.
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone

from kakao_import.config import load_settings
from kakao_import.db import connect

# (설명, 오염된 chat_id, id 시작, id 끝, 기대 줄 수, 원래 방 chat_id, 잘못 파싱된 txt — 원래 방 폴더로 이동됨)
CASES = [
    (
        "gyeonggi_latin_news <- hongton_latin",
        1528,
        3228941,
        3230253,
        1313,
        1530,
        "hongton_latin/chats/KakaoTalk_20261130_1906_27_933_group.txt",
    ),
    (
        "musica_bachata <- ksf_salva_tour",
        1533,
        3225087,
        3225201,
        115,
        1532,
        "ksf_salva_tour/chats/KakaoTalk_20261120_1710_00_510_group.txt",
    ),
]


def _ident(r) -> tuple[str, str, str, str]:
    return (
        str(r["sender"] or ""),
        str(r["abs_time"] or ""),
        str(r["body_raw"] or ""),
        str(r["msg_kind"] or ""),
    )


def _in_txt(r, txt: str) -> bool:
    """원래 방 DB에 아직 없는 최신 줄 — 잘못 파싱된 txt 본문에 있는지."""
    body = str(r["body_raw"] or "").strip().splitlines()
    head = body[0][:40] if body else ""
    sender = str(r["sender"] or "")
    return bool(head) and head in txt and (not sender or sender in txt)


def _collect_ids(conn, export_root) -> list[int] | None:
    all_ids: list[int] = []
    ok = True
    for label, chat_id, lo, hi, expected, origin_chat, txt_rel in CASES:
        txt_path = export_root / txt_rel
        txt = (
            txt_path.read_text(encoding="utf-8-sig", errors="replace")
            if txt_path.is_file()
            else ""
        )
        rows = conn.execute(
            """
            SELECT id, sender, abs_time, body_raw, msg_kind
            FROM parsed_message
            WHERE chat_id = ? AND id BETWEEN ? AND ?
            """,
            (chat_id, lo, hi),
        ).fetchall()
        origin = {
            _ident(r)
            for r in conn.execute(
                "SELECT sender, abs_time, body_raw, msg_kind FROM parsed_message WHERE chat_id = ?",
                (origin_chat,),
            ).fetchall()
        }
        matched = sum(1 for r in rows if _ident(r) in origin)
        rest = [r for r in rows if _ident(r) not in origin]
        in_file = sum(1 for r in rest if _in_txt(r, txt))
        print(
            f"[{label}] rows={len(rows)} expected={expected} "
            f"same_as_origin_room={matched} only_in_txt={in_file} "
            f"txt={'ok' if txt else 'missing'} {txt_path}"
        )
        if len(rows) != expected:
            print("  !! 줄 수가 다름 — 이미 정리됐거나 범위가 바뀜. 중단")
            ok = False
        elif matched + in_file < len(rows):
            for r in rest:
                if not _in_txt(r, txt):
                    print(f"  !! 원래 방에서 확인 안 되는 줄 id={r['id']} {_ident(r)[:2]}")
            ok = False
        all_ids.extend(int(r["id"]) for r in rows)
    return all_ids if ok else None


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--apply", action="store_true", help="실제 삭제")
    args = p.parse_args()

    settings = load_settings()
    print(f"db={settings.db_path}")
    conn = connect(settings.db_path)
    try:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        locks = conn.execute(
            "SELECT lock_name, owner, lease_expires_at FROM upload_run_lock "
            "WHERE lease_expires_at IS NOT NULL AND lease_expires_at > ?",
            (now,),
        ).fetchall()
        if locks:
            print(f"!! 업로드 실행 중 (upload_run_lock={[dict(r) for r in locks]}). 중단")
            return 2

        ids = _collect_ids(conn, settings.export_root)
        if ids is None:
            return 2
        conn.execute("CREATE TEMP TABLE fix_ids (id INTEGER PRIMARY KEY)")
        conn.executemany("INSERT INTO fix_ids (id) VALUES (?)", [(i,) for i in ids])

        assign_n = conn.execute(
            "SELECT COUNT(*) FROM photo_message_assignment WHERE message_id IN (SELECT id FROM fix_ids)"
        ).fetchone()[0]
        print(f"photo_message_assignment -> message_id NULL 대상={assign_n}")
        if not args.apply:
            print("확인만 함 (삭제하려면 --apply)")
            return 0

        # 자식 행을 먼저 직접 정리하고, 인덱스 없는 FK 검사(줄마다 풀스캔)는 끈다
        conn.commit()
        conn.execute("PRAGMA foreign_keys = OFF")
        started = datetime.now()
        with conn:
            gt = conn.execute(
                "DELETE FROM group_text WHERE message_id IN (SELECT id FROM fix_ids)"
            ).rowcount
            print(f"group_text deleted={gt}")
            tms = conn.execute(
                "UPDATE text_merge_source SET message_id = NULL "
                "WHERE message_id IN (SELECT id FROM fix_ids)"
            ).rowcount
            print(f"text_merge_source message_id NULL={tms}")
            pma = conn.execute(
                "UPDATE photo_message_assignment SET message_id = NULL "
                "WHERE message_id IN (SELECT id FROM fix_ids)"
            ).rowcount
            print(f"photo_message_assignment message_id NULL={pma}")
            pm = conn.execute(
                "DELETE FROM parsed_message WHERE id IN (SELECT id FROM fix_ids)"
            ).rowcount
            print(f"parsed_message deleted={pm}")
            if pm != len(ids):
                raise RuntimeError(f"삭제 줄 수 불일치 {pm} != {len(ids)} — 롤백")
        print(f"완료 elapsed={(datetime.now() - started).total_seconds():.1f}s")
        return 0
    finally:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
