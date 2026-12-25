-- [변경사유]: 기존 로컬 DB에도 prune용 text_merge_source(photo_id) 인덱스 적용 (002는 신규만)
-- hash/run 시 prune 직전 ensure_text_merge_source_photo_index 가 IF NOT EXISTS 로 실행

CREATE INDEX IF NOT EXISTS idx_text_merge_source_photo ON text_merge_source(photo_id);
