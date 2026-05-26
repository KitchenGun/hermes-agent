# AI Agent Trends Cron Operations

## Job Registry files

- `jobs/daily/daily_ai_agent_trend_collector.yaml`
- `jobs/weekly/weekly_ai_agent_trend_digest.yaml`

두 YAML은 daily/weekly Hermes cron job으로 등록할 수 있는 self-contained prompt와 실행 명령을 포함한다.

## Required environment

`~/.hermes/.env` 또는 서버 secret store에만 설정한다.

```bash
AI_TRENDS_SPREADSHEET_ID=...
AI_TRENDS_DISCORD_WEBHOOK_URL=...
AI_TRENDS_GITHUB_TOKEN=...
AI_TRENDS_X_BEARER_TOKEN=...        # weekly X 보조 신호용. 미설정 시 X 수집 skip
HERMES_TIMEZONE=Asia/Seoul
```

Optional X targeting:

```bash
AI_TRENDS_X_LIST_ID=...
AI_TRENDS_X_USERNAMES=openai,AnthropicAI,ollama
```

## Google Sheets OAuth prerequisite

Google Workspace skill OAuth가 VM/server Hermes 홈에 완료되어 있어야 한다.

```bash
GSETUP="python ${HERMES_HOME:-$HOME/.hermes}/skills/productivity/google-workspace/scripts/setup.py"
$GSETUP --check
```

`AUTHENTICATED`가 아니면 Google Sheets OAuth를 먼저 완료한다. Spreadsheet는 해당 Google 계정에 edit 권한이 있어야 한다.

## Manual smoke test

```bash
python scripts/ai_agent_trend_collector.py print-config
python scripts/ai_agent_trend_collector.py collect --cycle daily --max-per-source 1 > /tmp/daily_ai_agent_candidates.json
```

평가 JSON 예시를 만든 뒤 검증한다.

```bash
python scripts/ai_agent_trend_collector.py validate-evaluated --cycle daily --evaluated-json /tmp/daily_ai_agent_trend_evaluated.json
```

실제 append + Discord 전송은 환경변수와 Google OAuth가 설정된 뒤 실행한다.

```bash
python scripts/ai_agent_trend_collector.py append-evaluated --cycle daily --evaluated-json /tmp/daily_ai_agent_trend_evaluated.json
```

## Hermes cron registration

CLI 예시:

```bash
hermes cron create '0 8 * * *' \
  --name 'Daily AI Agent Trend Collector' \
  --deliver 'origin' \
  --workdir /home/ubuntu/.hermes/hermes-agent

hermes cron create '0 9 * * MON' \
  --name 'Weekly AI Agent Trend Digest' \
  --deliver 'origin' \
  --workdir /home/ubuntu/.hermes/hermes-agent
```

생성 후 `hermes cron edit <job_id>`로 YAML의 `hermes_cron.prompt` 내용을 붙여 넣는다. API/tool 기반 등록 시에는 YAML의 `hermes_cron` block을 그대로 사용한다.

현재 대화에서 실제 cron 등록은 보류했다. 이유: Google Sheets ID/OAuth와 webhook secret을 운영 환경변수로 먼저 넣어야 하며, 이 repo에는 secret 값을 저장하지 않는다.

## Failure semantics

- Spreadsheet append 실패: Discord success digest를 보내지 않는다.
- Discord webhook 실패: digest row는 남기고 `discord_sent_at`은 빈 값으로 둔다.
- 수집 source 일부 실패: 가능한 다른 source를 계속 수집하고 stderr에 source명 + 오류 타입만 남긴다.
- Secret 값은 stdout/stderr/log에 출력하지 않는다.
