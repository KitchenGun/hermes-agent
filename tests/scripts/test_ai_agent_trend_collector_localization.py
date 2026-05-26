import importlib.util
from pathlib import Path


SCRIPT_PATH = Path(__file__).resolve().parents[2] / "scripts" / "ai_agent_trend_collector.py"
spec = importlib.util.spec_from_file_location("ai_agent_trend_collector", SCRIPT_PATH)
collector = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(collector)


def _evaluated_payload(**overrides):
    payload = {
        "cycle": "daily",
        "items": [
            {
                "title": "OpenAI가 Gartner 엔터프라이즈 코딩 에이전트 부문 Leader로 선정됨",
                "original_title": "OpenAI named a Leader in enterprise coding agents by Gartner",
                "url": "https://openai.com/news/example",
                "source_type": "official",
                "source_name": "OpenAI News",
                "relevance_score": 92,
                "importance_score": 88,
                "action_category": "바로 적용",
                "notes": "공식 발표이고 coding agent 도입 판단에 직접 참고할 근거가 있어 중요합니다.",
                "importance_reason": "엔터프라이즈 coding agent 시장 평가 기준을 보여줘 중요합니다.",
                "relevance_reason": "Hermes 자동화와 개발 워크플로우 개선에 연결됩니다.",
                "score_explanation": "중요도 88점, 관련성 92점: 공식 출처이며 내 작업에 바로 적용 가능합니다.",
            }
        ],
        "daily_digest": {
            "date": "2026-05-23",
            "top_items": "OpenAI가 Gartner 엔터프라이즈 코딩 에이전트 부문 Leader로 선정됨",
            "applied_to_my_work": "coding agent 평가 기준을 Hermes 자동화 점검에 반영합니다.",
            "risks_or_watch": "외부 평가이므로 실제 제품 기능 변화는 별도 확인이 필요합니다.",
        },
        "discord_message": "# 일간 AI 트렌드 보고\nOpenAI가 Gartner 엔터프라이즈 코딩 에이전트 부문 Leader로 선정됨\n- 근거: 공식 발표입니다.\n- 점수 설명: 중요도 88점, 관련성 92점입니다.",
    }
    payload.update(overrides)
    return payload


def test_validate_evaluated_accepts_korean_user_facing_daily_report_with_original_title():
    collector.validate_evaluated(_evaluated_payload(), "daily")


def test_validate_evaluated_rejects_english_only_user_facing_item_title_and_reason():
    payload = _evaluated_payload()
    payload["items"][0]["title"] = "OpenAI named a Leader in enterprise coding agents by Gartner"
    payload["items"][0]["notes"] = "Recent official OpenAI announcement about Gartner recognition."

    try:
        collector.validate_evaluated(payload, "daily")
    except ValueError as exc:
        assert "Korean" in str(exc) or "한국어" in str(exc)
    else:
        raise AssertionError("English-only user-facing fields should be rejected")


def test_collect_evaluation_instruction_requires_korean_report_copy(monkeypatch):
    monkeypatch.setattr(collector, "OFFICIAL_FEEDS", [])
    monkeypatch.setattr(collector, "collect_hf_papers", lambda cycle, limit: [])
    monkeypatch.setattr(collector, "collect_github", lambda cycle, limit: [])

    output = collector.collect("daily", 1)

    instruction = output["evaluation_instruction"]
    assert "한국어" in instruction
    assert "원문 제목" in instruction
    assert "중요도" in instruction
    assert "내 작업 관련성" in instruction
