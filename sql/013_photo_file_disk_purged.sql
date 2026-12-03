-- [변경사유]: 로컬 retention cleanup — 의도적 디스크 삭제와 file_missing prune 구분
-- photo_file.disk_purged_at 이 있으면 prune_missing_photo_files 가 행을 지우지 않는다.

ALTER TABLE photo_file ADD COLUMN disk_purged_at TEXT;
