# AI Agent Trends Spreadsheet Schema

Spreadsheet ID는 `AI_TRENDS_SPREADSHEET_ID` 환경변수로만 제공한다.

## Sheet 1: `raw_items`

| Column | Meaning |
|---|---|
| `collected_at` | 수집 시각(UTC ISO) |
| `cycle` | `daily` 또는 `weekly` |
| `source_type` | `official`, `github`, `paper`, `x`, `reddit`, `hn`, `newsletter` |
| `source_name` | OpenAI News, GitHub topic:mcp 등 |
| `title` | 원문 제목 |
| `url` | canonical URL. `utm_*` query는 제거 |
| `author_or_org` | 작성자 또는 조직 |
| `published_at` | 원문 발행/갱신 시각 |
| `summary_raw` | 수집 단계 원문 요약/description |
| `tags` | JSON/list 문자열 |
| `relevance_score` | 0~100. Hermes Agent가 실행마다 직접 평가 |
| `importance_score` | 0~100. Hermes Agent가 실행마다 직접 평가 |
| `action_category` | `바로 적용`, `나중에 검토`, `포트폴리오·SNS 소재`, `무시` |
| `verified_url` | 공식/문서/release/paper 검증 URL. 없으면 빈 값 |
| `verification_status` | `verified`, `unverified`, `official` |
| `notes` | 점수/분류 이유. 짧지만 사람이 이해 가능해야 함 |

Dedup 기준:

1. normalized URL
2. URL이 없거나 변형된 경우 `source_name + title`

Raw data는 삭제하지 않고 누적한다.

## Sheet 2: `daily_digest`

| Column | Meaning |
|---|---|
| `date` | KST 기준 날짜 |
| `top_items` | 오늘 핵심 5개 요약 |
| `applied_to_my_work` | 바로 적용할 항목 |
| `risks_or_watch` | 리스크/관찰 필요 항목 |
| `discord_sent_at` | Discord 성공 전송 시각(UTC ISO). 실패 시 빈 값 |

## Sheet 3: `weekly_digest`

| Column | Meaning |
|---|---|
| `week_start` | KST 기준 주 시작일 |
| `week_end` | KST 기준 주 종료일 |
| `top_trends` | 이번 주 핵심 트렌드 |
| `repeated_signals` | 반복 관측 출처/패턴 |
| `tool_updates` | Codex / Claude Code / Hermes / OpenCode / MCP / Ollama 변화 |
| `recommended_actions` | 실험/문서화/포트폴리오 액션 |
| `discord_sent_at` | Discord 성공 전송 시각(UTC ISO). 실패 시 빈 값 |

## Formula injection 방지

Spreadsheet에 들어가는 문자열이 `=`, `+`, `-`, `@`로 시작하면 helper가 앞에 `'`를 붙여 수식 실행을 막는다.
