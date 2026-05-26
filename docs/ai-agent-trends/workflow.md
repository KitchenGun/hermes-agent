# AI Agent Trend Automation Workflow

목표: VM/server Hermes 런타임에서 AI Agent / MCP / Coding Agent / Local-first AI / GitHub 자동화 / Discord 자동화 / Unreal·Unity AI workflow 관련 소식을 수집하고, Google Spreadsheet raw data에 누적한 뒤 Discord webhook으로 요약 알림을 보낸다.

## 실행 흐름

1. Hermes cron job이 daily 또는 weekly prompt를 실행한다.
2. Hermes가 `scripts/ai_agent_trend_collector.py collect --cycle <daily|weekly>`를 실행해 public RSS/API 후보를 JSON으로 수집한다.
3. Hermes Agent가 후보를 직접 평가한다.
   - `relevance_score`, `importance_score`는 0~100 숫자.
   - 고정 키워드 규칙만으로 점수화하지 않는다.
   - “바로 쓸 수 있는가”, “Hermes/Codex/MCP/자동화 구조에 영향이 있는가”, “포트폴리오/SNS 소재 가치가 있는가”를 함께 본다.
4. Hermes가 평가 결과를 `/tmp/*_ai_agent_trend_evaluated.json`에 저장한다.
5. helper가 `validate-evaluated`로 필수 필드와 점수 범위를 검증한다.
6. helper가 `append-evaluated`로 Spreadsheet 탭과 헤더를 보장하고 raw/digest를 append한다.
7. Spreadsheet append가 성공한 뒤 Discord webhook으로 digest를 전송한다.
8. Discord 성공 시 digest tab의 `discord_sent_at`만 업데이트한다. Discord 실패 시 해당 값은 빈 값으로 남는다.

## Runtime helper

```bash
python scripts/ai_agent_trend_collector.py print-config
python scripts/ai_agent_trend_collector.py collect --cycle daily --max-per-source 5
python scripts/ai_agent_trend_collector.py collect --cycle weekly --max-per-source 7
python scripts/ai_agent_trend_collector.py validate-evaluated --cycle daily --evaluated-json /tmp/daily_ai_agent_trend_evaluated.json
python scripts/ai_agent_trend_collector.py append-evaluated --cycle daily --evaluated-json /tmp/daily_ai_agent_trend_evaluated.json
```

## Secret handling

- Webhook URL, Spreadsheet ID, X token, GitHub token은 코드/YAML/docs에 값으로 저장하지 않는다.
- helper는 환경변수 존재 여부만 출력하고 값은 출력하지 않는다.
- Discord webhook URL은 `AI_TRENDS_DISCORD_WEBHOOK_URL`로만 읽는다.

## Local PC dependency check

이 workflow는 다음에 의존하지 않는다.

- Windows/PC 전용 경로
- 로컬 브라우저 쿠키/로그인 세션
- 로컬 앱 실행 상태
- 다운로드 파일
- 임시 캐시

입출력은 public web endpoint/RSS/API, Google Sheets API, Discord webhook만 사용한다.
