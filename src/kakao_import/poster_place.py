# [변경사유]: non_poster 만 방/non_posters 로 옮기고, poster·uncertain 은 photos 로 되돌린다
"""분류 상태에 맞춰 사진 파일을 photos / non_posters 에 둔다."""

from __future__ import annotations

import filecmp
import shutil
import sqlite3
from pathlib import Path

from kakao_import.logging_util import get_logger
from kakao_import.poster_const import STATUS_NON_POSTER

log = get_logger(__name__)

MEDIA_PHOTOS = "photos"
MEDIA_NON_POSTERS = "non_posters"
_MEDIA_DIRS = (MEDIA_PHOTOS, MEDIA_NON_POSTERS, "chats")


def split_media_rel(rel: str) -> tuple[str | None, str, str] | None:
    """
    gangnam/photos/a.jpg → (gangnam, photos, a.jpg)
    photos/a.jpg → (None, photos, a.jpg)
    그 외 경로는 None.
    """
    parts = (rel or "").replace("\\", "/").strip("/").split("/")
    if len(parts) == 2 and parts[0] in _MEDIA_DIRS:
        return None, parts[0], parts[1]
    if len(parts) == 3 and parts[1] in _MEDIA_DIRS:
        return parts[0], parts[1], parts[2]
    return None


def join_media_rel(room: str | None, media: str, name: str) -> str:
    """방 유무에 맞춰 상대경로를 만든다."""
    if room:
        return f"{room}/{media}/{name}"
    return f"{media}/{name}"


def bucket_for_status(status: str) -> str:
    """non_poster 만 별도 폴더. poster·uncertain 은 업로드 후보 폴더."""
    if status == STATUS_NON_POSTER:
        return MEDIA_NON_POSTERS
    return MEDIA_PHOTOS


def _same_bytes(left: Path, right: Path) -> bool:
    """두 파일이 같은 내용인지 본다. 크기부터 비교한다."""
    try:
        if (not left.is_file()) or (not right.is_file()):
            return False
        if left.stat().st_size != right.stat().st_size:
            return False
    except OSError:
        return False
    return filecmp.cmp(str(left), str(right), shallow=False)


def _drop_same_bytes_copy(keep: Path, extra: Path, photo_id: int) -> bool:
    """
    같은 내용의 복사본만 지운다.
    [변경사유]: dest 에 이미 같은 파일이 있으면 photos 복사본을 남기지 않는다.
    내용이 다르면 어느 쪽도 지우지 않는다.
    """
    if (not extra.is_file()) or (not keep.is_file()):
        return False
    try:
        if extra.resolve() == keep.resolve():
            return False
    except OSError:
        return False
    if not _same_bytes(keep, extra):
        log.warning(
            "poster-place keep different copy photo_id=%s keep=%s extra=%s",
            photo_id,
            keep,
            extra,
        )
        return False
    try:
        extra.unlink()
    except OSError as exc:
        log.warning(
            "poster-place leftover unlink fail photo_id=%s extra=%s err=%s",
            photo_id,
            extra,
            exc,
        )
        return False
    log.info(
        "poster-place drop leftover copy photo_id=%s extra=%s keep=%s",
        photo_id,
        extra,
        keep,
    )
    return True


def _update_place_paths(
    conn: sqlite3.Connection, photo_id: int, new_rel: str
) -> None:
    """이동이 끝난 뒤 photo_file·poster_classify 경로를 맞춘다."""
    photo_sql = "UPDATE photo_file SET rel_path = ?, updated_at = datetime('now') WHERE id = ?"
    conn.execute(photo_sql, (new_rel, photo_id))
    log.info("poster-place photo sql=%s photo_id=%s rel=%s", photo_sql, photo_id, new_rel)
    classify_sql = "UPDATE poster_classify SET rel_path = ? WHERE photo_id = ?"
    conn.execute(classify_sql, (new_rel, photo_id))
    log.info(
        "poster-place classify sql=%s photo_id=%s rel=%s",
        classify_sql,
        photo_id,
        new_rel,
    )


def place_classified_photo(
    conn: sqlite3.Connection,
    root: Path,
    photo_id: int,
    rel: str,
    status: str,
) -> str:
    """
    파일을 상태 폴더로 옮기고 photo_file·poster_classify 의 rel_path 를 맞춘다.
    목적지에 다른 내용의 파일이 있으면 덮어쓰지 않고 원래 경로를 반환한다.
    [변경사유]: 목적지에 같은 내용이 있으면 원본 복사본을 지워 photos 에 non_poster 가 남지 않게 한다.
    """
    current = (rel or "").replace("\\", "/")
    parsed = split_media_rel(current)
    if parsed is None:
        log.info("poster-place skip unknown layout photo_id=%s rel=%s", photo_id, current)
        return current
    room, _media, name = parsed
    bucket = bucket_for_status(status)
    new_rel = join_media_rel(room, bucket, name)
    other_bucket = MEDIA_PHOTOS if bucket == MEDIA_NON_POSTERS else MEDIA_NON_POSTERS
    sibling_rel = join_media_rel(room, other_bucket, name)
    keep_path = root / new_rel
    sibling_path = root / sibling_rel

    if new_rel == current:
        # [변경사유]: 이미 상태 폴더에 있어도, 반대 폴더의 같은 내용 복사본은 지운다
        if keep_path.is_file():
            _drop_same_bytes_copy(keep_path, sibling_path, photo_id)
        return new_rel

    clash_sql = "SELECT id FROM photo_file WHERE rel_path = ? AND id != ?"
    clash = conn.execute(clash_sql, (new_rel, photo_id)).fetchone()
    log.info(
        "poster-place clash sql=%s photo_id=%s new_rel=%s hit=%s",
        clash_sql,
        photo_id,
        new_rel,
        bool(clash),
    )
    src = root / current
    dst = root / new_rel
    if clash:
        # [변경사유]: 재복사로 생긴 photos 행은 dest rel 을 이미 가진 행과 겹친다.
        # 같은 내용이면 복사본만 지우고, 이 행의 rel 은 바꾸지 않는다 (UNIQUE).
        if src.is_file() and dst.is_file() and _drop_same_bytes_copy(dst, src, photo_id):
            return current
        log.warning(
            "poster-place skip rel clash photo_id=%s dest=%s other_id=%s",
            photo_id,
            new_rel,
            clash["id"],
        )
        return current

    if dst.exists() and src.is_file():
        if _drop_same_bytes_copy(dst, src, photo_id):
            _update_place_paths(conn, photo_id, new_rel)
            return new_rel
        log.warning("poster-place skip dest exists photo_id=%s dest=%s", photo_id, new_rel)
        return current
    if src.is_file():
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
        log.info("poster-place moved photo_id=%s from=%s to=%s", photo_id, current, new_rel)
    elif dst.is_file():
        log.info("poster-place already at dest photo_id=%s rel=%s", photo_id, new_rel)
    else:
        log.warning(
            "poster-place missing both photo_id=%s rel=%s dest=%s",
            photo_id,
            current,
            new_rel,
        )
        return current

    _update_place_paths(conn, photo_id, new_rel)
    return new_rel
