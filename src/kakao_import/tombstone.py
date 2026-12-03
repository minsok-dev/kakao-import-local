# [변경사유]: Phase2 retention — 파일 삭제 후에도 collect 가 같은 KakaoTalk_* 를 다시 받지 않게
"""방별 media_tombstone.jsonl 읽기/쓰기."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from kakao_import.logging_util import get_logger
from kakao_import.photo_name import kakao_album_stem_and_seq, parse_kakaotalk_filename

log = get_logger(__name__)

TOMBSTONE_NAME = "media_tombstone.jsonl"

# [변경사유]: collect stems.canonical 과 동일 — ` (N)` Windows 중복 접미사 제거
_CANON_RE = re.compile(
    r"^KakaoTalk_(\d{8}_\d{9})(_\d+)?(?: \((\d+)\))?\.([A-Za-z0-9]+)$",
    re.IGNORECASE,
)


def tombstone_path(room_dir: Path) -> Path:
    """raw/<room>/media_tombstone.jsonl."""
    return Path(room_dir) / TOMBSTONE_NAME


def canonical_kakao_name(file_name: str) -> str | None:
    """확장자 소문자, ` (N)` 제거. collect canonical 과 맞춤."""
    m = _CANON_RE.match(Path(file_name).name)
    if not m:
        # import photo_name 만 통과하는 경우 폴백
        parsed = parse_kakaotalk_filename(Path(file_name).name)
        if not parsed.ok:
            return None
        stem, seq = kakao_album_stem_and_seq(file_name)
        if not stem:
            return None
        album = f"_{seq}" if seq else ""
        return f"KakaoTalk_{stem}{album}.{parsed.ext}"
    ext = m.group(4).lower()
    album = m.group(2) or ""
    return f"KakaoTalk_{m.group(1)}{album}.{ext}"


def names_in_tombstone(room_dir: Path) -> set[str]:
    """tombstone 에 기록된 canonical 파일명 집합."""
    path = tombstone_path(room_dir)
    if not path.is_file():
        return set()
    out: set[str] = set()
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            name = str(row.get("name") or "").strip()
            if name:
                out.add(name)
    except OSError as exc:
        log.warning("tombstone read fail path=%s err=%s", path, exc)
    return out


def append_tombstone(
    room_dir: Path,
    *,
    name: str,
    bucket: str,
    sha256: str | None = None,
) -> None:
    """
    unlink 직전 호출. append + flush.
    실패 시 예외 — 호출측에서 파일을 지우면 안 된다.
    """
    canon = canonical_kakao_name(name) or Path(name).name
    stem, _seq = kakao_album_stem_and_seq(canon)
    row: dict[str, Any] = {
        "name": canon,
        "stem": stem,
        "sha256": (str(sha256).strip().lower() or None) if sha256 else None,
        "bucket": bucket,
        "purged_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
    }
    path = tombstone_path(room_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(row, ensure_ascii=False) + "\n"
    with path.open("a", encoding="utf-8") as fp:
        fp.write(payload)
        fp.flush()
    log.info(
        "tombstone append room=%s name=%s bucket=%s",
        room_dir.name,
        canon,
        bucket,
    )
