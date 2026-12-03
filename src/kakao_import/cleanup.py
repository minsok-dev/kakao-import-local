# [변경사유]: 로컬 retention — Phase1(download/chats/runs) + Phase2(photos/non_posters)
"""kakao-import cleanup: dry-run 기본, --apply 시만 unlink."""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from kakao_import.config import PROJECT_ROOT, Settings
from kakao_import.db import connect, ensure_disk_purged_column
from kakao_import.ledger import is_uploaded_media_fingerprint, is_uploaded_sha
from kakao_import.logging_util import get_logger
from kakao_import.photo_name import parse_kakaotalk_filename
from kakao_import.tombstone import (
    append_tombstone,
    canonical_kakao_name,
    names_in_tombstone,
)

log = get_logger(__name__)

ONLY_CHOICES = frozenset(
    {"download", "chats", "runs", "photos", "non_posters"}
)
PHASE1_ONLY = frozenset({"download", "chats", "runs"})
HOLD_BLOCK_STATES = frozenset(
    {
        "hold_poster_uncertain",
        "hold_similar_deferred",
        "hold_missing_file",
        "hold_manual_review",
        "retry_wait",
        "new",
        "ready",
        "needs_rebuild",
    }
)


@dataclass
class CleanupConfig:
    """env / CLI 보관일·플래그."""

    days_download: int = 14
    days_chats: int = 30
    days_runs: int = 60
    days_photos: int = 45
    days_non_posters: int = 90
    enable_photos: bool = False
    enable_non_posters: bool = False
    max_delete: int = 5000
    download_dir: Path | None = None
    collect_data_dir: Path | None = None
    ui_lock_path: Path | None = None


@dataclass
class CleanupPlanItem:
    kind: str
    path: str
    reason: str
    bytes: int = 0
    room_id: str | None = None
    sha256: str | None = None
    photo_id: int | None = None


@dataclass
class CleanupReport:
    apply: bool
    skipped: str | None = None
    deleted: list[CleanupPlanItem] = field(default_factory=list)
    would_delete: list[CleanupPlanItem] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        items = self.deleted if self.apply else self.would_delete
        return {
            "apply": self.apply,
            "skipped": self.skipped,
            "counts": dict(self.counts),
            "item_count": len(items),
            "bytes": sum(i.bytes for i in items),
            "errors": list(self.errors),
            "items": [
                {
                    "kind": i.kind,
                    "path": i.path,
                    "reason": i.reason,
                    "bytes": i.bytes,
                    "room_id": i.room_id,
                    "sha256": (i.sha256[:12] if i.sha256 else None),
                }
                for i in items[:200]
            ],
            "items_truncated": len(items) > 200,
        }


def load_cleanup_config(
    *,
    days_download: int | None = None,
    days_chats: int | None = None,
    days_runs: int | None = None,
    days_photos: int | None = None,
    days_non_posters: int | None = None,
) -> CleanupConfig:
    """KAKAO_CLEANUP_* env + CLI 덮어쓰기."""
    def _i(name: str, default: int) -> int:
        raw = (os.getenv(name) or "").strip()
        if not raw:
            return default
        try:
            return max(0, int(raw))
        except ValueError:
            return default

    def _b(name: str, default: bool = False) -> bool:
        raw = (os.getenv(name) or "").strip().lower()
        if not raw:
            return default
        return raw in ("1", "true", "yes", "on")

    download_raw = (os.getenv("KAKAO_DOWNLOAD_DIR") or "").strip()
    download_dir = Path(download_raw).expanduser() if download_raw else None

    collect_root = (os.getenv("KAKAO_COLLECT_ROOT") or "").strip()
    if collect_root:
        collect_data = Path(collect_root).expanduser() / "data"
    else:
        # [변경사유]: 형제 레포 기본 경로 — 운영 PC 레이아웃
        collect_data = (PROJECT_ROOT.parent / "kakao-pc-collect" / "data").resolve()

    return CleanupConfig(
        days_download=days_download
        if days_download is not None
        else _i("KAKAO_CLEANUP_DAYS_DOWNLOAD", 14),
        days_chats=days_chats
        if days_chats is not None
        else _i("KAKAO_CLEANUP_DAYS_CHATS", 30),
        days_runs=days_runs
        if days_runs is not None
        else _i("KAKAO_CLEANUP_DAYS_RUNS", 60),
        days_photos=days_photos
        if days_photos is not None
        else _i("KAKAO_CLEANUP_DAYS_PHOTOS", 45),
        days_non_posters=days_non_posters
        if days_non_posters is not None
        else _i("KAKAO_CLEANUP_DAYS_NON_POSTERS", 90),
        enable_photos=_b("KAKAO_CLEANUP_ENABLE_PHOTOS", False),
        enable_non_posters=_b("KAKAO_CLEANUP_ENABLE_NON_POSTERS", False),
        max_delete=_i("KAKAO_CLEANUP_MAX_DELETE", 5000),
        download_dir=download_dir,
        collect_data_dir=collect_data,
        ui_lock_path=collect_data / "kakao-ui.lock",
    )


def _age_seconds(path: Path) -> float:
    try:
        return max(0.0, time.time() - path.stat().st_mtime)
    except OSError:
        return 0.0


def _older_than(path: Path, days: int) -> bool:
    return _age_seconds(path) >= float(days) * 86400.0


def _file_size(path: Path) -> int:
    try:
        return int(path.stat().st_size)
    except OSError:
        return 0


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _lock_busy(path: Path | None) -> bool:
    if path is None or not path.is_file():
        return False
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return True
    # import-run.lock: first line pid
    # kakao-ui.lock: json with pid
    pid = 0
    if text.startswith("{"):
        try:
            pid = int(json.loads(text).get("pid") or 0)
        except (json.JSONDecodeError, TypeError, ValueError):
            return True
    else:
        try:
            pid = int(text.splitlines()[0].strip())
        except (IndexError, ValueError):
            return True
    return _pid_alive(pid)


def _parse_only(only: Iterable[str] | None) -> set[str]:
    if not only:
        return set(PHASE1_ONLY)  # 기본: Phase1만 (photos는 enable 플래그로)
    out: set[str] = set()
    for part in only:
        for token in str(part).split(","):
            t = token.strip().lower()
            if not t:
                continue
            if t not in ONLY_CHOICES:
                raise ValueError(f"unknown cleanup target: {t}")
            out.add(t)
    return out


def _iter_room_dirs(root: Path) -> list[Path]:
    if not root.is_dir():
        return []
    rooms: list[Path] = []
    for p in sorted(root.iterdir()):
        if not p.is_dir():
            continue
        if p.name in ("chats", "photos", "non_posters"):
            continue
        if (p / "chats").is_dir() or (p / "photos").is_dir() or (p / "non_posters").is_dir():
            rooms.append(p)
    return rooms


def _raw_kakao_names(root: Path) -> set[str]:
    """모든 방 photos+non_posters 파일명 (download skip 판정)."""
    names: set[str] = set()
    for room in _iter_room_dirs(root):
        for bucket in ("photos", "non_posters"):
            folder = room / bucket
            if not folder.is_dir():
                continue
            for f in folder.iterdir():
                if f.is_file() and parse_kakaotalk_filename(f.name).ok:
                    names.add(f.name)
                    canon = canonical_kakao_name(f.name)
                    if canon:
                        names.add(canon)
    # legacy root photos/
    for bucket in ("photos", "non_posters"):
        folder = root / bucket
        if folder.is_dir():
            for f in folder.iterdir():
                if f.is_file() and parse_kakaotalk_filename(f.name).ok:
                    names.add(f.name)
    return names


def plan_download(cfg: CleanupConfig, root: Path) -> list[CleanupPlanItem]:
    if cfg.download_dir is None or not cfg.download_dir.is_dir():
        return []
    existing = _raw_kakao_names(root)
    items: list[CleanupPlanItem] = []
    for f in sorted(cfg.download_dir.iterdir()):
        if not f.is_file():
            continue
        if not parse_kakaotalk_filename(f.name).ok:
            continue
        if not _older_than(f, cfg.days_download):
            continue
        canon = canonical_kakao_name(f.name) or f.name
        if f.name not in existing and canon not in existing:
            continue
        items.append(
            CleanupPlanItem(
                kind="download",
                path=str(f),
                reason=f"copied_to_raw age>={cfg.days_download}d",
                bytes=_file_size(f),
            )
        )
    return items


def plan_chats(cfg: CleanupConfig, root: Path) -> list[CleanupPlanItem]:
    items: list[CleanupPlanItem] = []
    chat_dirs: list[tuple[str, Path]] = []
    for room in _iter_room_dirs(root):
        chats = room / "chats"
        if chats.is_dir():
            chat_dirs.append((room.name, chats))
    legacy = root / "chats"
    if legacy.is_dir():
        chat_dirs.append(("_legacy", legacy))

    seen: set[Path] = set()
    for room_id, chats in chat_dirs:
        key = chats.resolve()
        if key in seen:
            continue
        seen.add(key)
        txts = sorted(
            [p for p in chats.glob("*.txt") if p.is_file()],
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if len(txts) <= 1:
            continue
        for old in txts[1:]:
            if not _older_than(old, cfg.days_chats):
                continue
            items.append(
                CleanupPlanItem(
                    kind="chats",
                    path=str(old),
                    reason=f"not_latest age>={cfg.days_chats}d",
                    bytes=_file_size(old),
                    room_id=room_id,
                )
            )
    return items


def plan_runs(cfg: CleanupConfig) -> list[CleanupPlanItem]:
    if cfg.collect_data_dir is None:
        return []
    runs = cfg.collect_data_dir / "runs"
    if not runs.is_dir():
        return []
    items: list[CleanupPlanItem] = []
    for d in sorted(runs.iterdir()):
        if not d.is_dir():
            continue
        if not _older_than(d, cfg.days_runs):
            continue
        # directory bytes ≈ sum files (cap walk)
        total = 0
        try:
            for root, _dirs, files in os.walk(d):
                for name in files:
                    try:
                        total += (Path(root) / name).stat().st_size
                    except OSError:
                        pass
        except OSError:
            pass
        items.append(
            CleanupPlanItem(
                kind="runs",
                path=str(d),
                reason=f"run_dir age>={cfg.days_runs}d",
                bytes=total,
            )
        )
    return items


def _photo_row_by_rel(conn, rel: str) -> Any | None:
    return conn.execute(
        "SELECT id, sha256, rel_path, disk_purged_at FROM photo_file WHERE rel_path = ?",
        (rel.replace("\\", "/"),),
    ).fetchone()


def _candidate_states_for_sha(conn, sha: str) -> list[str]:
    rows = conn.execute(
        """
        SELECT DISTINCT uc.state AS state
        FROM upload_candidate uc
        JOIN upload_candidate_member ucm ON ucm.candidate_id = uc.id
        WHERE lower(IFNULL(ucm.sha256, '')) = ?
        """,
        (sha.lower(),),
    ).fetchall()
    return [str(r["state"] or "") for r in rows]


def _has_hold_or_open(states: list[str]) -> bool:
    for s in states:
        if s in HOLD_BLOCK_STATES:
            return True
    return False


def _is_uploaded_local(conn, db_path: Path, sha: str) -> bool:
    if is_uploaded_sha(db_path, sha) or is_uploaded_media_fingerprint(db_path, sha):
        return True
    states = _candidate_states_for_sha(conn, sha)
    return "uploaded" in states


def _poster_status(conn, sha: str) -> str | None:
    row = conn.execute(
        """
        SELECT status, source
        FROM poster_classify
        WHERE lower(sha256) = ?
        ORDER BY CASE source WHEN 'human' THEN 0 ELSE 1 END, id DESC
        LIMIT 1
        """,
        (sha.lower(),),
    ).fetchone()
    if not row:
        return None
    return str(row["status"] or "")


def _similar_deferred_member(conn, photo_id: int) -> bool:
    row = conn.execute(
        """
        SELECT 1
        FROM similar_image_member m
        JOIN similar_image_group g ON g.id = m.group_id
        WHERE m.photo_id = ?
          AND IFNULL(g.decision, 'deferred') = 'deferred'
        LIMIT 1
        """,
        (photo_id,),
    ).fetchone()
    return bool(row)


def plan_photos(
    cfg: CleanupConfig,
    settings: Settings,
    root: Path,
) -> list[CleanupPlanItem]:
    if not cfg.enable_photos:
        return []
    items: list[CleanupPlanItem] = []
    ensure_disk_purged_column(settings.db_path)
    with connect(settings.db_path) as conn:
        for room in _iter_room_dirs(root):
            photos = room / "photos"
            if not photos.is_dir():
                continue
            for f in sorted(photos.iterdir()):
                if not f.is_file() or not parse_kakaotalk_filename(f.name).ok:
                    continue
                if not _older_than(f, cfg.days_photos):
                    continue
                rel = f"{room.name}/photos/{f.name}".replace("\\", "/")
                row = _photo_row_by_rel(conn, rel)
                if row is None:
                    continue
                if row["disk_purged_at"]:
                    continue
                sha = str(row["sha256"] or "").strip().lower()
                if len(sha) != 64:
                    continue
                if not _is_uploaded_local(conn, settings.db_path, sha):
                    continue
                states = _candidate_states_for_sha(conn, sha)
                if _has_hold_or_open(states):
                    continue
                status = _poster_status(conn, sha)
                if status == "uncertain" and "uploaded" not in states:
                    continue
                if _similar_deferred_member(conn, int(row["id"])):
                    continue
                items.append(
                    CleanupPlanItem(
                        kind="photos",
                        path=str(f),
                        reason=f"uploaded age>={cfg.days_photos}d",
                        bytes=_file_size(f),
                        room_id=room.name,
                        sha256=sha,
                        photo_id=int(row["id"]),
                    )
                )
    return items


def plan_non_posters(
    cfg: CleanupConfig,
    settings: Settings,
    root: Path,
) -> tuple[list[CleanupPlanItem], str | None]:
    """(items, error). tombstone/enable 없으면 error."""
    if not cfg.enable_non_posters:
        return [], None
    items: list[CleanupPlanItem] = []
    ensure_disk_purged_column(settings.db_path)
    with connect(settings.db_path) as conn:
        # poster_classify 테이블 없으면 거절
        has_pc = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='poster_classify'"
        ).fetchone()
        if not has_pc:
            return [], "poster_classify missing — refuse non_posters cleanup"
        for room in _iter_room_dirs(root):
            folder = room / "non_posters"
            if not folder.is_dir():
                continue
            for f in sorted(folder.iterdir()):
                if not f.is_file() or not parse_kakaotalk_filename(f.name).ok:
                    continue
                if not _older_than(f, cfg.days_non_posters):
                    continue
                rel = f"{room.name}/non_posters/{f.name}".replace("\\", "/")
                row = _photo_row_by_rel(conn, rel)
                sha = str(row["sha256"] or "").strip().lower() if row else ""
                if row and row["disk_purged_at"]:
                    continue
                ok = False
                if len(sha) == 64:
                    if _poster_status(conn, sha) == "non_poster":
                        ok = True
                    states = _candidate_states_for_sha(conn, sha)
                    if "excluded_non_poster" in states:
                        ok = True
                if not ok:
                    continue
                items.append(
                    CleanupPlanItem(
                        kind="non_posters",
                        path=str(f),
                        reason=f"non_poster age>={cfg.days_non_posters}d",
                        bytes=_file_size(f),
                        room_id=room.name,
                        sha256=sha or None,
                        photo_id=int(row["id"]) if row else None,
                    )
                )
    return items, None


def _unlink_tree(path: Path) -> None:
    if path.is_file():
        path.unlink()
        return
    if path.is_dir():
        for root, dirs, files in os.walk(path, topdown=False):
            for name in files:
                (Path(root) / name).unlink(missing_ok=True)
            for name in dirs:
                (Path(root) / name).rmdir()
        path.rmdir()


def _mark_disk_purged(settings: Settings, photo_id: int) -> None:
    ensure_disk_purged_column(settings.db_path)
    with connect(settings.db_path) as conn:
        conn.execute(
            "UPDATE photo_file SET disk_purged_at = datetime('now') WHERE id = ?",
            (photo_id,),
        )
        conn.commit()


def _apply_item(
    settings: Settings,
    root: Path,
    item: CleanupPlanItem,
) -> None:
    path = Path(item.path)
    if item.kind in ("photos", "non_posters"):
        room_id = item.room_id
        if not room_id:
            raise RuntimeError("room_id required for media purge")
        room_dir = root / room_id
        append_tombstone(
            room_dir,
            name=path.name,
            bucket=item.kind,
            sha256=item.sha256,
        )
        if path.is_file():
            path.unlink()
        if item.photo_id is not None:
            _mark_disk_purged(settings, item.photo_id)
        return
    if item.kind == "runs":
        _unlink_tree(path)
        return
    if path.is_file():
        path.unlink()
        return
    raise RuntimeError(f"cleanup target missing path={path}")


def _acquire_cleanup_lock(data_dir: Path) -> Path | None:
    path = data_dir / "cleanup.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file():
        try:
            pid = int(path.read_text(encoding="utf-8").splitlines()[0].strip())
        except (OSError, ValueError, IndexError):
            pid = 0
        if pid and pid != os.getpid() and _pid_alive(pid):
            return None
    path.write_text(f"{os.getpid()}\n", encoding="utf-8")
    return path


def _release_cleanup_lock(path: Path | None) -> None:
    if path is None or not path.is_file():
        return
    try:
        if int(path.read_text(encoding="utf-8").splitlines()[0].strip()) == os.getpid():
            path.unlink()
    except (OSError, ValueError, IndexError):
        pass


def cmd_cleanup(
    settings: Settings,
    *,
    apply: bool = False,
    only: Iterable[str] | None = None,
    cfg: CleanupConfig | None = None,
    days_download: int | None = None,
    days_chats: int | None = None,
    days_runs: int | None = None,
    days_photos: int | None = None,
    days_non_posters: int | None = None,
) -> dict[str, Any]:
    """cleanup 실행. 기본 dry-run."""
    cfg = cfg or load_cleanup_config(
        days_download=days_download,
        days_chats=days_chats,
        days_runs=days_runs,
        days_photos=days_photos,
        days_non_posters=days_non_posters,
    )
    root = settings.export_root
    report = CleanupReport(apply=apply)
    if root is None:
        report.errors.append("export_root missing")
        return report.to_dict()

    targets = _parse_only(only)
    # photos/non_posters 는 enable 또는 --only 명시
    if only:
        # --only 에 photos 있으면 enable 강제 요구
        if "photos" in targets and not cfg.enable_photos:
            # [변경사유]: 명시 only=photos 는 운영자가 켠 것으로 보고 enable 간주
            cfg.enable_photos = True
        if "non_posters" in targets and not cfg.enable_non_posters:
            cfg.enable_non_posters = True
    else:
        targets = set(PHASE1_ONLY)
        if cfg.enable_photos:
            targets.add("photos")
        if cfg.enable_non_posters:
            targets.add("non_posters")

    data_dir = settings.db_path.parent
    import_lock = data_dir / "import-run.lock"
    if _lock_busy(import_lock):
        report.skipped = "import-run.lock busy"
        log.info("cleanup skipped reason=%s", report.skipped)
        return report.to_dict()
    if _lock_busy(cfg.ui_lock_path):
        report.skipped = "kakao-ui.lock busy"
        log.info("cleanup skipped reason=%s", report.skipped)
        return report.to_dict()

    lock = _acquire_cleanup_lock(data_dir)
    if lock is None:
        report.skipped = "cleanup.lock busy"
        return report.to_dict()

    try:
        planned: list[CleanupPlanItem] = []
        if "download" in targets:
            planned.extend(plan_download(cfg, root))
        if "chats" in targets:
            planned.extend(plan_chats(cfg, root))
        if "runs" in targets:
            planned.extend(plan_runs(cfg))
        if "photos" in targets:
            planned.extend(plan_photos(cfg, settings, root))
        if "non_posters" in targets:
            np_items, np_err = plan_non_posters(cfg, settings, root)
            if np_err:
                report.errors.append(np_err)
            else:
                planned.extend(np_items)

        if len(planned) > cfg.max_delete:
            report.errors.append(
                f"planned={len(planned)} exceeds max_delete={cfg.max_delete} — refusing"
            )
            planned = planned[:0]

        for kind in ONLY_CHOICES:
            report.counts[kind] = sum(1 for i in planned if i.kind == kind)

        if not apply:
            report.would_delete = planned
            _write_report(data_dir, report)
            log.info(
                "cleanup dry-run items=%s bytes=%s counts=%s",
                len(planned),
                sum(i.bytes for i in planned),
                report.counts,
            )
            return report.to_dict()

        for item in planned:
            try:
                _apply_item(settings, root, item)
                report.deleted.append(item)
            except OSError as exc:
                report.errors.append(f"{item.path}: {exc}")
                log.warning("cleanup apply fail path=%s err=%s", item.path, exc)
            except Exception as exc:  # noqa: BLE001
                report.errors.append(f"{item.path}: {exc}")
                log.warning("cleanup apply fail path=%s err=%s", item.path, exc)

        _write_report(data_dir, report)
        log.info(
            "cleanup apply deleted=%s errors=%s counts=%s",
            len(report.deleted),
            len(report.errors),
            report.counts,
        )
        return report.to_dict()
    finally:
        _release_cleanup_lock(lock)


def _write_report(data_dir: Path, report: CleanupReport) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    payload = report.to_dict()
    payload["finished_at"] = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    path = data_dir / "cleanup-last-report.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
