# AI Agent Trends Verification

## Static validation

```bash
python -m py_compile scripts/ai_agent_trend_collector.py
python - <<'PY'
import yaml
for path in [
  'jobs/daily/daily_ai_agent_trend_collector.yaml',
  'jobs/weekly/weekly_ai_agent_trend_digest.yaml',
]:
    with open(path, encoding='utf-8') as f:
        data = yaml.safe_load(f)
    assert data['hermes_cron']['prompt']
    assert data['runtime']['helper_script'] == 'scripts/ai_agent_trend_collector.py'
print('yaml ok')
PY
```

## Runtime collection smoke test

네트워크/public endpoint가 가능한 VM에서 실행한다.

```bash
python scripts/ai_agent_trend_collector.py collect --cycle daily --max-per-source 1 > /tmp/daily_ai_agent_candidates.json
python scripts/ai_agent_trend_collector.py collect --cycle weekly --max-per-source 1 > /tmp/weekly_ai_agent_candidates.json
```

확인할 것:

- JSON top-level에 `cycle`, `items`, `evaluation_instruction`이 있다.
- item에 `source_type`, `source_name`, `title`, `url`, `summary_raw`가 있다.
- source 일부 실패가 있어도 전체 collection이 가능한 범위에서 계속된다.

## Evaluated JSON validation

Hermes Agent가 생성한 평가 파일에 대해:

```bash
python scripts/ai_agent_trend_collector.py validate-evaluated --cycle daily --evaluated-json /tmp/daily_ai_agent_trend_evaluated.json
python scripts/ai_agent_trend_collector.py validate-evaluated --cycle weekly --evaluated-json /tmp/weekly_ai_agent_trend_evaluated.json
```

확인할 것:

- 모든 item에 `relevance_score`, `importance_score`, `action_category`, `notes`가 있다.
- 점수는 0~100이다.
- `discord_message`가 비어 있지 않다.

## End-to-end test

전제:

- `AI_TRENDS_SPREADSHEET_ID` 설정
- `AI_TRENDS_DISCORD_WEBHOOK_URL` 설정
- Google Workspace OAuth `AUTHENTICATED`
- Spreadsheet edit 권한 있음

실행:

```bash
python scripts/ai_agent_trend_collector.py append-evaluated --cycle daily --evaluated-json /tmp/daily_ai_agent_trend_evaluated.json
```

확인:

- `raw_items`에 중복 없는 raw row가 누적된다.
- `daily_digest` 또는 `weekly_digest` row가 생성된다.
- Discord webhook 메시지가 해당 채널에 표시된다.
- 성공 시 `discord_sent_at`이 채워진다.
- Discord 실패를 유도하면 `discord_sent_at`은 빈 값으로 남는다.

## Local PC dependency verification

다음 문자열이 runtime/YAML/docs에 secret 값 또는 PC 전용 경로로 들어가지 않았는지 확인한다. `<webhook_id_prefix>`와 `<webhook_token_prefix>`는 실제 webhook 값의 일부로 바꿔서 로컬에서만 검사한다.

```bash
python - <<'PY'
from pathlib import Path
paths = list(Path('jobs').rglob('*')) + list(Path('docs/ai-agent-trends').rglob('*')) + [Path('scripts/ai_agent_trend_collector.py')]
webhook_needles = ['<webhook_id_prefix>', '<webhook_token_prefix>']
pc_needles = ['C:' + '\\\\', 'E:' + '\\\\', '/' + 'mnt/c/', '/' + 'mnt/e/']
needles = webhook_needles + pc_needles
for path in paths:
    if path.is_file():
        text = path.read_text(encoding='utf-8')
        for needle in needles:
            if needle.startswith('<'):
                continue
            assert needle not in text, f'{needle} found in {path}'
print('no hardcoded webhook or PC path')
PY
```
