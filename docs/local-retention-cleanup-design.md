# 설계안 — 카카오 로컬 원본·다운로드 주기 정리 (retention / cleanup)

<!-- [변경사유]: 2026-12-04 — 대화 export·이미지·받은파일·runs 누적에 대한 보관기간·CLI·Windows 스케줄 설계 -->

| 항목 | 내용 |
|------|------|
| 상태 | **Phase1·2 구현** (`kakao-import cleanup`, collect tombstone skip) |
| 관련 | [privacy-retention.md](./privacy-retention.md) · [schedule-auto-upload-and-poster-retrain-design.md](./schedule-auto-upload-and-poster-retrain-design.md) · [kakao-pc-collect-plan.md](./kakao-pc-collect-plan.md) · [promo-weekly.md](../../kakao-pc-collect/docs/promo-weekly.md) |
| 레포 | 주: `kakao-import-local` · 보조: `kakao-pc-collect` (받은 파일·runs) |
| 비목표 (1차) | 서버(R2/DB) 삭제 · ledger/similar 결정 삭제 · collect 체인에 cleanup 끼워 넣기 |

---

## 1. 배경 · 목표

### 1.1 문제

수집·import는 **원본을 도구가 자동 삭제하지 않는다** ([privacy-retention.md](./privacy-retention.md) §2·§6.2).  
그 결과 아래가 무기한 쌓인다.

| 위치 | 내용 |
|------|------|
| `KAKAO_DOWNLOAD_DIR` (`카카오톡 받은 파일`) | 서랍 다운로드 스테이징. 복사 후에도 잔존 |
| `input/raw/<room>/chats/*.txt` | 수집마다 전체 export. 파싱은 **최신 1개**만 |
| `input/raw/<room>/photos/` | 포스터·미분류. 업로드 후에도 유지 |
| `input/raw/<room>/non_posters/` | 확정 비포스터. 워터마크·재다운로드 방지 |
| `data/kakao_local.db` | `parsed_message.body_raw` 등 본문·머지 스냅샷 |
| `kakao-pc-collect/data/runs/` | 실행 로그·upload JSON 아카이브 |

디스크와 개인정보(대화 원문) 부담이 커진다.

### 1.2 목표

1. **종류별 보관 기간**을 문서·env로 고정한다.
2. **dry-run 기본**인 CLI로 삭제 대상을 미리 보고, 스케줄은 opt-in으로만 실삭한다.
3. 업로드·hold·재다운로드 방지를 깨지 않는다 (ledger·워터마크·non_poster 스템).
4. 수집·홍보 Windows 작업과 **시각·잠금**을 겹치지 않게 한다.
5. 기존 `privacy-retention` 원칙을 뒤집지 않는다 — “조용한 자동 삭제”가 아니라 **명시 명령 + 감사 로그**.

### 1.3 비목표 (1차)

- 서버 미디어·OCR·콘텐츠 삭제 (frontend nightly / R2 큐와 무관)
- `uploaded_sha_ledger` · similar human decision 삭제
- `dataset/poster|non_poster` 학습 사본 자동 삭제 (별도 retrain 정책)
- collect `run` 체인 끝에 cleanup 연결 (종료 시각 가변 · 쓰기 중 삭제 위험)

---

## 2. 보관 정책 (운영 합의 초안)

숫자는 **초안**. 도입 전 `.env`로 덮어쓰고, 합의 후 이 표와 privacy 문서를 같이 고친다.

| ID | 대상 | 기본 보관 | 삭제 조건 (모두 만족) | 1차 |
|----|------|-----------|------------------------|-----|
| C1 | `KAKAO_DOWNLOAD_DIR`의 `KakaoTalk_*` | **14일** | mtime 경과 **그리고** 동일 파일명이 어느 방 `photos/` 또는 `non_posters/`에 이미 있음 | ✅ |
| C2 | `chats/*.txt` (방별) | **최신 1개 유지** + 그 외 **30일** | 최신이 아님 + mtime 경과 | ✅ |
| C3 | `kakao-pc-collect/data/runs/<run>/` | **60일** | 디렉터리 mtime/이름 시각 경과 | ✅ |
| C4 | `photos/` 이미지 | **45일** | mtime 경과 + ledger에 **업로드 완료**(source 또는 media fingerprint) + similar hold 아님 + poster uncertain 아님 | ✅ P1 |
| C5 | `non_posters/` 이미지 | **90일** | mtime 경과만 (파일 삭제). **스템은 watermarks/폴더 스캔으로 재다운로드 방지 유지** — 파일만 지워도 스템 목록이 비면 위험 → §4.3 | ✅ P1 (신중) |
| C6 | SQLite 메시지 본문 (`body_raw` 등) | **90일** 또는 off | 옵션 플래그 켠 경우만. 원본 txt와 무관하게 DB만 | ❌ 2차 |
| C7 | ledger / similar decision | **무기한** | 삭제 안 함 | — |
| C8 | `dataset/` | 정책 외 | 수동·retrain 문서 | — |

### 2.1 삭제해도 되는 것과 남길 것

```text
지워도 됨 (조건 충족 시)
  · 카톡 받은 파일 스테이징
  · 옛 chats txt (최신 제외)
  · 업로드 확정 photos
  · 오래된 runs 로그

남김 (1차·기본)
  · uploaded_sha_ledger
  · similar_* human/system decision
  · photo_file / upload_candidate 메타 (파일만 지운 뒤 prune)
  · watermarks.json
  · 최신 chats txt
  · hold / uncertain 이미지
```

### 2.2 txt만 지웠을 때

기존 §6.2와 동일: **DB 본문은 자동으로 안 사라진다.**  
C2만 켜도 개인정보 일부는 DB에 남는다 → C6은 별도 합의·별도 플래그.

---

## 3. 아키텍처

### 3.1 책임 분리

| 레포 | 책임 |
|------|------|
| **kakao-import-local** | `cleanup` CLI SSOT. `input/raw` · `kakao_local.db` · (호출 시) download_dir·collect runs 경로 |
| **kakao-pc-collect** | 스케줄용 얇은 스크립트 `scripts/daily_local_cleanup.ps1` — import venv의 `kakao-import cleanup` 호출. 자체 삭제 로직 최소화 |
| **frontend nightly** | **해당 없음** (로컬 PC 파일). `scheduler-nightly-timeline.md`에 “로컬 카카오 cleanup” 한 줄 상호참조만 |

### 3.2 실행 모델

```text
[Windows 작업 스케줄러] 매일 03:30 (권장)
        │
        ▼
scripts/daily_local_cleanup.ps1
        │  KAKAO_CLEANUP_APPLY=1 일 때만 --apply
        ▼
kakao-import cleanup [--apply] [--only=...]
        │
        ├─ import-run.lock / kakao-ui.lock 있으면 → skip (exit 0 + 사유)
        ├─ C1…C5 대상 스캔
        ├─ 기본: dry-run 요약 JSON + 로그 (건수·바이트·샘플 경로)
        └─ --apply: 삭제 → (photos면) prune_missing_photo_files → 감사 로그
```

수집 체인과 **분리**한다.  
이유: collect 종료 시각이 가변이고, 사진 복사·export 도중에 지우면 위험하다.  
upload 직후 체인도 비권장 — upload 실패·부분 성공 직후 삭제 사고가 난다. **“보관일 + ledger”가 안전망**.

### 3.3 잠금

| 잠금 | 동작 |
|------|------|
| `kakao-import-local/data/import-run.lock` | 있으면 cleanup **전체 skip** |
| `kakao-pc-collect/data/kakao-ui.lock` | 있으면 skip (수집·홍보 중 디스크 쓰기와 경합 완화) |
| cleanup 자체 lock `data/cleanup.lock` | 중복 스케줄 방지. TTL 또는 프로세스 생존 검사 |

UI 클릭은 안 하지만, collect가 `photos/`에 쓰는 중과 겹치면 안 되므로 **수집 창 밖 + lock** 이중으로 둔다.

---

## 4. CLI 설계 (`kakao-import cleanup`)

### 4.1 인터페이스

```bash
# 기본: dry-run (삭제 없음)
kakao-import cleanup

# 실삭제 (스케줄·운영자만)
kakao-import cleanup --apply

# 대상 제한
kakao-import cleanup --only=download,chats,runs
kakao-import cleanup --only=photos --apply

# 보관일 덮어쓰기 (테스트)
kakao-import cleanup --days-download=7 --days-chats=14
```

| 플래그 | 기본 | 설명 |
|--------|------|------|
| `--apply` | off | 없으면 절대 unlink 안 함 |
| `--only` | all(1차 활성) | `download,chats,runs,photos,non_posters` |
| `--json` | off | 머신용 요약 |
| `--max-delete` | 예: 5000 | 한 실행 상한 (폭주 방지) |

### 4.2 env (초안)

```text
# kakao-import-local .env
KAKAO_CLEANUP_DAYS_DOWNLOAD=14
KAKAO_CLEANUP_DAYS_CHATS=30
KAKAO_CLEANUP_DAYS_RUNS=60
KAKAO_CLEANUP_DAYS_PHOTOS=45
KAKAO_CLEANUP_DAYS_NON_POSTERS=90
KAKAO_CLEANUP_ENABLE_PHOTOS=0          # 1차 기본 off → 운영 확인 후 1
KAKAO_CLEANUP_ENABLE_NON_POSTERS=0
KAKAO_CLEANUP_ENABLE_DB_BODY=0         # 2차
KAKAO_CLEANUP_MAX_DELETE=5000

# 스케줄 스크립트 전용 (실삭제 opt-in)
KAKAO_CLEANUP_APPLY=0
```

`KAKAO_DOWNLOAD_DIR` · `KAKAO_EXPORT_ROOT` · collect `data/runs` 경로는 기존 settings/경로 설정을 재사용.

### 4.3 대상별 알고리즘

#### C1 — download_dir

```text
for f in download_dir / KakaoTalk_*.{png,jpg,jpeg,gif,webp}:
  if age(f) < days_download: continue
  if any room has photos|non_posters / f.name: mark delete
  else: keep (아직 미복사 — 다음 수집 대기)
```

미복사 파일은 **절대 삭제하지 않음**.

#### C2 — chats

```text
for room in raw/*:
  txts = sorted(chats/*.txt by mtime desc)
  keep = txts[0] if txts else None
  for t in txts[1:]:
    if age(t) >= days_chats: mark delete
```

`chat_source.rel_path`가 가리키는 파일을 지워도 parse는 다음 export에서 이어짐.  
필요 시 삭제 전 “최신 1개”만 `chat_source`에 남기고 고아 rel은 로그만 (1차는 **파일만** 삭제, DB chat_source 행은 유지 가능).

#### C3 — runs

```text
for d in collect_data/runs/*:
  if parse_run_dir_age(d) >= days_runs: mark delete tree
```

`run-report.json` 최신 1개(루트)는 건드리지 않음.

#### C4 · C5 — photos / non_posters (Phase 2)

**상세 SSOT: §11.** 요약만:

- 디스크 바이트만 지운다. ledger · `poster_classify` · `similar_sha_memory` · watermark **삭제 금지**.
- 삭제 **직전** room tombstone에 canonical 파일명 기록 → collect가 `photos`+`non_posters`+tombstone으로 skip.
- `prune_missing_photo_files`를 그대로 돌리면 `photo_file`·similar 멤버가 지워지므로 **금지**. 대신 `photo_file.disk_purged_at` 표식 + prune이 purged 행은 건너뜀.
- 기본 env: `KAKAO_CLEANUP_ENABLE_PHOTOS=0`, `…_NON_POSTERS=0` (Phase 1 안정 후 켠다).

#### C6 — DB body (Phase 3)

별도 서브커맨드 `cleanup-db-body` 또는 `--only=db-body`.  
matched/merged에 필요한 최근 N일만 남기고 `body_raw` null 또는 행 삭제 — **스키마·FK 영향 검토 필수**. 1차 범위 밖.

### 4.4 감사 · 로그

- 애플리케이션 로그: 건수, 바이트, 경로 **파일명만** (본문·절대경로 남발 금지 — privacy §3)
- `data/cleanup-last-report.json` 덮어쓰기 + (선택) `data/cleanup-runs/<ts>.json` 최근 N개
- 관리자 카톡 알림: **실패·skip(lock)·대량 삭제(임계)** 만. 매번 성공 알림은 노이즈

### 4.5 안전장치

1. dry-run 기본  
2. `--apply` 또는 `KAKAO_CLEANUP_APPLY=1`  
3. lock 있으면 skip  
4. `--max-delete`  
5. photos는 ledger + non-hold  
6. download는 “이미 raw에 복사됨”  
7. chats는 방별 최신 1개 보존  
8. 단위 테스트: tmp_path fixture로 C1–C4 각각 “지우면 안 되는 케이스” 필수

---

## 5. Windows 스케줄 계획

### 5.1 왜 수집과 분리한가

| 방식 | 판정 |
|------|------|
| collect 체인 끝 cleanup | ❌ 종료 시각 불명 · 부분 업로드 직후 삭제 위험 |
| upload 전용 시각 + N시간 후 | ❌ 기존 설계가 시각 분리 upload를 비채택한 이유와 동일 |
| **독립 일일 Task** | ✅ promo·retrain과 같은 패턴 |

### 5.2 권장 시각 (KST)

수집창 (`promo-weekly.md` 2026-11-30 기준):  
01:00 · 07:00 · 09:00 · 13:00 · 17:00 · 19:00 · 22:00 (+40분).

| 후보 | 시각 | 장단 |
|------|------|------|
| **권장** | **매일 03:30** | 01:00 수집(~01:40) 이후 · 07:00 이전. 카톡 UI 불필요. 홍보 낮 창과도 무관 |
| 대안 | 매주 일 04:00 | 부하·감사 빈도↓. 디스크가 빨리 차면 부족할 수 있음 |
| 비권장 | 수집 직후 / 10–12시 홍보 창 | 경합·운영 혼선 |

수집 스케줄이 바뀌면 **이 문서 §5.2와 promo-weekly 표를 같이** 갱신한다.

### 5.3 작업 등록 예시

```text
이름: KakaoLocalCleanup
프로그램: powershell.exe
인수: -NoProfile -ExecutionPolicy Bypass -File "...\kakao-pc-collect\scripts\daily_local_cleanup.ps1"
시작 위치: kakao-pc-collect 루트
트리거: 매일 03:30
"이미 실행 중이면": 새 인스턴스 시작 안 함
```

`daily_local_cleanup.ps1` 개요:

```powershell
# [변경사유]: 로컬 retention — import cleanup 호출만 (삭제 로직은 import SSOT)
# .env 에서 KAKAO_CLEANUP_APPLY=1 일 때만 --apply 전달
# 기본은 dry-run 로그를 runs 또는 data 에 남김
```

도입 순서:

1. 1주 dry-run만 스케줄 (`APPLY=0`) → 리포트 확인  
2. C1+C2+C3만 `APPLY=1`  
3. C4는 수동 `--only=photos --apply` 검증 후 env로 활성화  
4. C5는 tombstone(N1) 후

### 5.4 운영 상태 · env만으로 실삭제 전환

<!-- [변경사유]: 2026-12-04 — 스케줄 등록 후 dry-run 모니터링 단계 기록 -->

| 시각 | 상태 |
|------|------|
| **2026-12-04~** | **테스트(모니터링)**. 작업 `KakaoLocalCleanup` 매일 03:30. **실제 삭제 없음** — 리포트(로그)만 |

현재 env 요지 (`kakao-import-local/.env`):

```text
KAKAO_CLEANUP_APPLY=0                 # dry-run만 → data/cleanup-last-report.json
KAKAO_CLEANUP_ENABLE_PHOTOS=0
KAKAO_CLEANUP_ENABLE_NON_POSTERS=0
# DAYS_* 미설정 시 기본 14 / 30 / 60 (download / chats / runs)
```

collect `.env`의 `KAKAO_CLEANUP_APPLY`는 주석이거나 `0`이면 됨 (보조).  
리포트 경로: `kakao-import-local/data/cleanup-last-report.json` (`apply: false`).

**실삭제 전환 (스케줄러 수정 불필요 — env만):**

1. Phase1: `KAKAO_CLEANUP_APPLY=1` (photos·non_posters ENABLE은 0 유지)  
2. Phase2 photos: `KAKAO_CLEANUP_ENABLE_PHOTOS=1`  
3. Phase2 non_posters: `KAKAO_CLEANUP_ENABLE_NON_POSTERS=1`  
끄기: `KAKAO_CLEANUP_APPLY=0`. 다음 03:30(또는 작업 수동 실행)부터 반영.

**git pull 이후 재시작?**

| 대상 | 필요? |
|------|--------|
| Windows / 작업 스케줄러 서비스 | **불필요**. 다음 트리거가 새 `daily_local_cleanup.ps1`·코드를 읽음 |
| 수집·카톡 PC 프로세스 | cleanup과 무관 — **재시작 불필요** |
| env 변경 | 저장만 하면 됨. **다음 cleanup 실행**부터 적용 (스케줄러 재등록 불필요) |
| pull 후 새 Python 모듈이 안 잡히면 | import 쪽에서 `pip install -e .` 한 번 (보통 editable이면 pull만으로 충분) |

### 5.5 frontend nightly와의 관계

서버 `00:40 temp_image_cleanup` 등과 **무관**.  
로컬 PC 작업이므로 `docs/scheduler-nightly-timeline.md`에는 참고 한 줄만:

> 로컬 카카오 PC: `kakao-import cleanup` 매일 03:30 (설계: kakao-import-local/docs/local-retention-cleanup-design.md) — 서버 cron 아님.

---

## 6. privacy-retention 정합

| 기존 문구 | 본 설계 후 |
|-----------|------------|
| 도구가 원본을 자동 삭제하지 않음 | **기본 유지**. 예외 = 운영자가 켠 `cleanup --apply` / 스케줄 APPLY |
| 수동 purge 백로그 | → 본 문서가 설계 SSOT. 구현 체크리스트 §8 |
| 보존 기간 숫자 미정 | → §2 초안. 합의 후 privacy §8에 일수 기입 |

원본 “수정·리네임·재인코딩” 금지는 유지. cleanup은 **조건 충족 unlink만**.

---

## 7. 리스크 · 완화

| 리스크 | 완화 |
|--------|------|
| 업로드 전 photos 삭제 | ledger 필수 + ENABLE_PHOTOS 기본 0 + hold 제외 |
| non_poster 삭제 후 재다운로드 | N1 tombstone 또는 C5 보류 |
| 수집 중 삭제 | 03:30 + 양쪽 lock skip |
| dry-run 없이 대량 삭제 | CLI 기본 dry-run · max-delete · 1주 dry-run 스케줄 |
| txt 삭제해도 DB 본문 잔존 | 문서·운영 기대치 명시. C6은 2차 |
| ledger 오인으로 재업로드 | ledger는 삭제 안 함. 서버 멱등 유지 |
| 사고 조사 시 runs 부족 | runs 60일 · 필요 시 늘림 |

---

## 8. 구현 체크리스트

| ID | 항목 | 레포 | 우선 | 상태 |
|----|------|------|------|------|
| D0 | 본 설계 · privacy 상호참조 | import docs | P0 | ✅ |
| D1 | `cleanup` 모듈 + CLI (dry-run / --apply) | import | P0 | ✅ |
| D2 | C1 download + C2 chats + C3 runs | import (+ collect path) | P0 | ✅ |
| D3 | lock skip · max-delete · report JSON | import | P0 | ✅ |
| D4 | 단위 테스트 (보존 케이스 포함) | import | P0 | ✅ |
| D5 | `scripts/daily_local_cleanup.ps1` + .env.example | collect | P0 | ✅ |
| D6 | Phase 2: tombstone + collect skip (§11.4) | 양쪽 | P1 | ✅ |
| D7 | Phase 2: `disk_purged_at` + prune 예외 (§11.5) | import | P1 | ✅ |
| D8 | Phase 2: C4 photos 삭제 술어 + 테스트 (§11.6) | import | P1 | ✅ |
| D9 | Phase 2: C5 non_posters 삭제 술어 | import | P1 | ✅ (테스트는 photos 중심, non_poster enable 경로 포함) |
| D10 | Phase 2: upload 가 purged → hold_missing 아님 (§11.8) | import | P1 | ✅ |
| D11 | C6 DB body purge 설계 보강 | import | P2 | 미착수 |
| D12 | privacy-retention §2·§6·§8 숫자·예외 반영 | import docs | P0 | 일부(링크) |
| D13 | 운영: 1주 dry-run → APPLY on (Phase 1) | ops | P0 | 미착수 |
| D14 | 운영: Phase 2 ENABLE_PHOTOS/NON_POSTERS | ops | P1 | 미착수 |

---

## 9. 권장 도입 순서 (요약)

```text
1. D1–D4: CLI dry-run으로 C1·C2·C3만
2. D5: Task 03:30, APPLY=0 로 1주 관찰
3. APPLY=1 (C1–C3)  ← Phase 1
4. D6–D10: tombstone · disk_purged_at · photos/non_posters 술어
5. Phase 2 dry-run 1주 → ENABLE 켠 뒤 APPLY
6. D11: DB 본문은 별도 합의 (Phase 3)
```

---

## 10. 열린 결정 (구현 전 확인)

1. **보관 일수** §2 초안을 그대로 쓸지.  
2. Phase 1만 먼저 스케줄할지 (권장: **예**).  
3. Phase 2 photos **30일 vs 45일**.  
4. 관리자 카톡에 cleanup 요약을 **보낼지** (권장: 이상 시만).  
5. DB 본문(C6) 보존 일수·필요 여부.

합의되면 D1(Phase 1)부터 구현하면 된다.

---

## 11. Phase 2 상세 설계 — photos / non_posters (서비스 무영향)

<!-- [변경사유]: 2026-12-04 — 코드 경로 대조 후 Phase 2를 “디스크만 비우기”로 고정 -->

### 11.1 목표 · 무영향 정의

| 계층 | Phase 2 후에도 유지해야 할 것 |
|------|------------------------------|
| **서버(서비스)** | 이미 올라간 콘텐츠 불변. **동일 이미지 재업로드 없음** |
| **수집** | 지운 파일을 카톡 서랍에서 **다시 받지 않음** |
| **포스터 분류** | `non_poster` / `poster` / human 판정이 **SHA 기준으로 유지**. 재등장 시 다시 “새 포스터”로 올리지 않음 |
| **similar** | human/system decision · `similar_sha_memory` 유지. hold 중인 파일은 **삭제 금지** |
| **워터마크** | `data/watermarks.json` 방별 스템 **하향·삭제 금지** |

로컬에서 사라지는 것은 **이미지 바이트(디스크)** 뿐이다.

### 11.2 현재 코드가 하는 일 (왜 그냥 지우면 위험한가)

#### 수집 skip (`kakao-pc-collect`)

1. `_existing_photo_names(photos_dir)`  
   → 그 방 `photos/` **파일명** ∪ `non_posters/` **파일명**  
   (`pipeline.py`)
2. `copy_new_images`: dest 파일 있으면 skip (`files.py`)
3. 배치 중단: 방 `watermarks.json` 스템에 도달하면 stop.  
   워터마크 없으면 `photos`∪`non_posters` **최대 스템** 또는 첫 수집 3일 cutoff (`watermark.py` · `pipeline.py`)

→ **파일이 폴더에서 사라지면** “이미 있음” 집합에서 빠진다.  
정상적으로 워터마크가 최신으로 잡혀 있으면 **아주 옛 파일**은 서랍을 그 깊이까지 안 훑고 멈추지만,  
워터마크 유실·폴백·배치 이름 재등장 시 **재다운로드 가능**.  
특히 `non_posters`를 지운 뒤 다시 `photos/`로 들어오면 **서비스에 올릴 후보가 다시 생길 수 있다** (아래).

#### import · 업로드

| 저장소 | 키 | 역할 |
|--------|-----|------|
| `uploaded_sha_ledger` | `source_sha256` (+ media fingerprint) | 이미 올린 SHA → 재전송 스킵 |
| `upload_candidate.state` | 후보 | `uploaded` / `hold_*` / `excluded_non_poster` … |
| `poster_classify` | **sha256** | poster / uncertain / non_poster. human 우선. `excluded_from_upload` |
| `photo_file` | id + `rel_path` + sha | 디스크 인덱스 |
| `similar_sha_memory` | sha 집합 | similar 결정 복원 |
| `prune_missing_photo_files` | — | 디스크에 없으면 **`photo_file` 행 DELETE** + exact/similar 멤버 detach (`db.py`). `cmd_hash` 시작 시 호출 |

#### 서비스에 실제로 위험한 시나리오 (비포스터)

```text
non_posters/X.jpg 삭제
  → (tombstone·classify 없이) 재다운로드 → photos/X.jpg
  → hash 새 photo_file
  → classify가 human non_poster 를 못 찾거나(행 prune/유실) 모델이 poster
  → upload 로 서버에 올라감  ← 서비스 오염
```

`poster_classify`가 SHA로 남아 있고 upload가 `excluded_poster_shas`를 쓰면 **재업로드는 대부분 막히지만**,  
재다운로드·재분류·리뷰 노이즈는 남고, classify/place 경로 구멍이면 서비스 리스크가 된다.  
따라서 Phase 2는 **재다운로드 자체를 막고**, DB 판정·ledger는 **절대 지우지 않는다**.

### 11.3 설계 원칙 (고정)

1. **디스크 unlink만** — ledger / poster_classify / similar_sha_memory / watermarks / upload_candidate(uploaded·excluded) **DELETE 금지**.
2. **Tombstone 선행** — 파일 삭제 전에 canonical 이름을 tombstone에 append. collect가 폴더∪tombstone으로 skip.
3. **의도적 purge ≠ file_missing** — 기존 `prune_missing_photo_files`를 cleanup 직후 돌리지 **않음**.  
   `photo_file.disk_purged_at`을 두고, prune은 `disk_purged_at IS NULL` 이고 파일 없을 때만 행 삭제.
4. **Hold·미확정은 삭제 금지** — 사람이 아직 볼 수 있는 바이트는 남김.
5. **워터마크 불변** — cleanup이 watermark 값을 바꾸지 않음. 삭제 대상은 “보관일 지난 **옛** 파일”이라 최신 스템·워터마크보다 과거인 것이 전제.
6. **이중 방어**  
   - 수집: tombstone + (기존) watermark  
   - 업로드: ledger / `excluded_from_upload` by sha  
   둘 중 하나만 있어도 서버는 버틸 수 있으나, **둘 다** 요구한다.

### 11.4 Stem tombstone 명세

**목적:** 로컬 파일이 없어도 수집기가 같은 `KakaoTalk_*`를 다시 받지 않게 함.

| 항목 | 내용 |
|------|------|
| 경로 | `input/raw/<room_id>/media_tombstone.jsonl` (방 단위). photos/non_posters 공통 |
| 한 줄 | `{"name":"KakaoTalk_….jpg","stem":"YYYYMMDD_HHMMSSmmm","sha256":"…"|null,"bucket":"photos\|non_posters","purged_at":"ISO8601"}` |
| 기록 시점 | cleanup `--apply`가 **unlink 직전** append (flush). 실패 시 그 파일은 삭제하지 않음 |
| 읽기 | collect `_existing_photo_names`에 tombstone의 `name`(canonical) 합집합. `stems.py` canonical 규칙과 동일 |
| 중복 | 같은 `name` 재 append 허용(jsonl). 읽기는 set |
| 삭제 | tombstone 파일 자체는 Phase 2에서 **지우지 않음** (커져도 텍스트) |
| 비목표 | tombstone만으로 포스터 판정 복원 — 판정은 `poster_classify` SSOT |

collect 변경 요약:

```text
_existing_photo_names(photos_dir):
  return files(photos) | files(non_posters) | names_from_tombstone(room)
```

### 11.5 DB: `disk_purged_at` (prune과의 계약)

```sql
-- 예: sql/0xx_photo_file_disk_purged.sql
ALTER TABLE photo_file ADD COLUMN disk_purged_at TEXT;
-- [변경사유]: cleanup 의도적 파일 삭제. prune_missing 이 행·FK를 지우지 않게 함
```

| 동작 | 내용 |
|------|------|
| cleanup 성공 unlink 후 | `disk_purged_at = datetime('now')` (sha256·rel_path 유지) |
| `prune_missing_photo_files` | 파일 없음 **그리고** `disk_purged_at IS NULL` 일 때만 기존처럼 DELETE. purged 행은 skip + 카운트만 |
| `cmd_hash` / scan | purged + 파일 없음 → 재스캔으로 **새 행을 만들지 않음** (tombstone·동일 rel이면 skip). 만일 파일이 다시 생기면(버그) 별도 정책: sha 같으면 기존 행 재연결, `disk_purged_at` clear |

이렇게 해야 similar 멤버·assignment·리뷰가 “없는 파일”을 **사고(file_missing)** 로 오인하지 않고, upload는 ledger/excluded로 조용히 skip한다.

### 11.6 C4 — `photos/` 삭제 술어 (모두 만족 시만)

보관: **45일** (합의 시 30일).

```text
후보 = raw/<room>/photos/KakaoTalk_*
AND age(mtime) >= days_photos
AND photo_file.sha256 존재
AND (
      upload_candidate.state = 'uploaded'   -- 멤버 sha 기준
      OR uploaded_sha_ledger 에 source_sha256 또는 media_fingerprint
    )
AND upload_candidate.state NOT IN (
      'hold_poster_uncertain',
      'hold_similar_deferred',
      'hold_missing_file',
      'hold_manual_review',
      'retry_wait',
      'new', 'ready', … 미완료
    )
AND NOT (poster_classify 유효 status = 'uncertain'
         AND 아직 uploaded 가 아님)   -- uncertain+미업로드면 당연히 탈락; 이중 안전
AND photo_file.disk_purged_at IS NULL
AND 파일명 not in (최근 N일 수집으로 watermark 근접 — 선택) 
```

**절대 삭제 금지**

- ledger에도 없고 `uploaded`도 아님  
- 아무 hold / deferred similar 멤버  
- `poster_classify.status = uncertain` 이고 업로드 완료가 아님  
- sha 없음(해시 전)  
- dry-run이 아님에도 tombstone append 실패  

**삭제 절차 (원자성)**

```text
1. 술어 재확인 (apply 직전)
2. tombstone append + fsync
3. unlink 파일
4. UPDATE photo_file SET disk_purged_at=…
5. (선택) upload_candidate 에 state_reason='disk_purged' 로그만 — state 는 uploaded 유지
```

서버: ledger가 있으므로 **재업로드 없음**.  
수집: tombstone(+watermark)으로 **재수신 없음**.

### 11.7 C5 — `non_posters/` 삭제 술어

보관: **90일** (tombstone 필수. tombstone/collect 미구현이면 C5 실행 자체를 거절).

```text
후보 = raw/<room>/non_posters/KakaoTalk_*
AND age >= days_non_posters
AND (
      poster_classify 에 해당 sha 가 status='non_poster' (human 또는 model+excluded)
      OR upload_candidate.state = 'excluded_non_poster'
    )
AND disk_purged_at IS NULL
```

절차는 C4와 동일하되 `bucket":"non_posters"`.

**왜 photos보다 더 민감한가**  
비포스터는 서버에 안 올라간 채 로컬에서만 걸러진 경우가 많다.  
재다운로드 → photos → 잘못 poster 판정 → **신규 업로드**가 서비스 오염이다.  
그래서 **tombstone 의무 + poster_classify/excluded 유지 + ENABLE 기본 0**.

### 11.8 upload / review / similar 가 purged 를 만나는 법

| 경로 | 기대 동작 |
|------|-----------|
| `upload --no-dry-run` | `disk_purged_at` 이거나 파일 없음+ledger/excluded → **skip** (성공). `hold_missing_file`로 **올리지 않음** |
| `hold-report` | purged·uploaded 는 hold 목록에서 제외 |
| `poster-review` / `similar-review` | 파일 없으면 썸네일 실패 가능 → **삭제 술어에서 hold·uncertain·deferred를 빼므로** 리뷰 대상은 파일이 남아 있음 |
| `similar-detect` rebuild | `similar_sha_memory`·기존 decision 유지. purged photo_id는 멤버로 남아 있어도 업로드 대표 선정 시 파일 있는 쪽·ledger 우선 (기존 정책과 맞춤; 필요 시 detect가 purged를 클러스터에서 약화) |
| `poster-classify` | sha에 이미 human/model 행 있으면 유지. purged 행은 파일 없어 place skip |

### 11.9 워터마크와의 관계

- cleanup은 **워터마크를 수정하지 않음**.  
- 삭제 대상은 보관일이 지난 파일이므로 보통 `stem << watermark`.  
- tombstone은 워터마크 폴백/`all_already_in_photos` 구멍에 대한 **방어막**.  
- 워터마크만 믿고 tombstone 없이 삭제 → **비채택** (서비스 무영향 조건 불충족).

### 11.10 보관 일수 (Phase 2 권장 확정안)

| 대상 | 일수 | 이유 |
|------|------|------|
| photos (C4) | **45** | 업로드·사고 재확인 여유. 디스크 급하면 30 |
| non_posters (C5) | **90** | 재다운로드 시 서비스 오염 여지가 커 더 길게 + tombstone |

### 11.11 테스트 의무 (Phase 2 머지 조건)

1. **재다운로드 방지:** tombstone에 있는 name은 `_existing_photo_names`에 포함 → copy skip.  
2. **photos:** uploaded+ledger 만 삭제 후보; hold_similar_deferred 파일은 후보 제외.  
3. **non_posters:** tombstone 미구현 시 `--only=non_posters --apply` → 에러/ no-op.  
4. **prune:** `disk_purged_at` 행은 파일 없어도 `photo_file` 유지.  
5. **upload dry-run:** purged+ledger → skip, hold_missing 아님.  
6. **classify 유지:** non_poster sha tombstone·unlink 후에도 `excluded_poster_shas`에 남음.  
7. **watermark.json** cleanup 전후 바이트/방 키 동일.

### 11.12 Phase 2 구현 순서

```text
A. media_tombstone.jsonl 읽기/쓰기 + collect _existing_photo_names
B. photo_file.disk_purged_at + prune 예외 + upload skip 분기
C. cleanup --only=photos 술어 (ENABLE 기본 0)
D. cleanup --only=non_posters (tombstone 가드)
E. 통합 테스트 §11.11 → dry-run 운영 → ENABLE=1
```

### 11.13 Phase 2 비목표

- `dataset/` 학습 복사본 삭제  
- ledger / poster_classify / similar_sha_memory 행 삭제  
- DB `body_raw` purge (Phase 3)  
- 서버 R2·콘텐츠 삭제  
- hold 중 파일 삭제 “나중에 리뷰 없이 정리”
