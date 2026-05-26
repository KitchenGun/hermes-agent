# Discord Webhook Message Templates

Webhook URL은 `AI_TRENDS_DISCORD_WEBHOOK_URL` 환경변수로만 읽는다. 코드, YAML, 문서에 실제 값을 저장하지 않는다.

Hermes가 직접 생성하는 Discord 본문, 제목, 항목 설명, 근거, 평가 이유, 점수 설명은 기본 한국어로 작성한다. 제품명/회사명/출처명/논문명/repo명/URL은 원문 유지 가능하며, 번역한 뉴스 제목은 필요하면 `원문:` 필드로 원문 제목을 보존한다.

Discord가 외부 링크에서 자동 생성하는 사이트 preview/card 영역은 외부 사이트의 Open Graph/Twitter 메타데이터를 Discord가 가져오는 영역이므로 Hermes 코드에서 번역할 수 없다. 단, Hermes가 직접 보내는 webhook `content` 또는 직접 구성한 embed `title`/`description`은 한국어로 작성해야 한다.

## Daily

```markdown
# 일간 AI 트렌드 보고

## 오늘의 핵심 5개
1. OpenAI가 Gartner 엔터프라이즈 코딩 에이전트 부문 Leader로 선정됨
   - 원문: OpenAI named a Leader in enterprise coding agents by Gartner
   - 출처: OpenAI News
   - 중요도: 88/100
   - 내 작업 관련성: 92/100
   - 근거: OpenAI 공식 발표이며, 엔터프라이즈 coding agent 평가 기준을 확인할 수 있습니다.
   - 중요도 평가 이유: 기업용 coding agent 시장의 신뢰 기준과 도입 논리를 보여줘 중요합니다.
   - 내 작업 관련성 평가 이유: Hermes/Codex 기반 자동화 품질 기준을 잡는 데 직접 참고할 수 있습니다.
   - 점수 설명: 공식 출처이고 내 개발 자동화 방향과 가까워 중요도와 관련성을 모두 높게 평가했습니다.
   - 링크: https://openai.com/news/example

## 바로 적용할 것
- coding agent 평가 체크리스트에 보안/거버넌스 기준을 추가합니다.

## 나중에 검토
- Gartner 평가의 세부 기준이 공개되면 Hermes job 평가 기준과 비교합니다.

## 포트폴리오/SNS 소재
- 엔터프라이즈 coding agent 도입 기준을 한국어 요약 카드로 정리합니다.
```

## Weekly

```markdown
# 주간 AI 트렌드 보고

## 이번 주 핵심 트렌드
1. coding agent가 개인 도구에서 엔터프라이즈 운영 체계로 이동 중
   - 반복 관측 출처: OpenAI News, GitHub releases, HN 논의
   - 왜 중요한가: 단순 생산성 도구가 아니라 권한, 감사, 정책, 평가가 포함된 운영 시스템으로 바뀌고 있습니다.
   - 내 Hermes/Codex/MCP 구조에 적용 가능성: job 실행 전 승인/검증/로그 기준을 더 명확히 설계해야 합니다.
   - 평가 이유: 공식 발표와 개발자 커뮤니티 신호가 함께 반복되어 단기 적용 가치가 높습니다.
   - 점수 설명: 중요도 90점, 관련성 94점. Hermes 자동화 안정성과 직접 연결됩니다.

## 도구 업데이트
- Codex / Claude Code / Hermes / OpenCode / MCP / Ollama 관련 변화는 한국어 요약과 근거 중심으로 정리합니다.

## GitHub/오픈소스 주목 항목
- repo: owner/project
- reason: MCP 연동 예제가 실무 자동화에 재사용 가능해 보여 추적합니다.
- link: https://github.com/owner/project

## 다음 액션
1. 바로 실험할 것: Hermes job 승인/검증 흐름에 적용 가능한 부분을 테스트합니다.
2. 문서화할 것: 주간 반복 신호와 공식 근거를 분리해 기록합니다.
3. 포트폴리오/SNS로 만들 것: "AI agent 운영 체크리스트" 카드 초안을 만듭니다.
```

## Failure message

수집/평가/Spreadsheet append/Discord 단계 중 실패하면 helper는 짧은 실패 알림을 보낸다.

```markdown
# AI Agent Trend <cycle> 실패
- 원인: <sanitized reason>
- 다음 조치: 환경변수/Google OAuth/Sheet 권한/입력 JSON 확인
```

실패 알림에도 secret 값은 포함하지 않는다.
