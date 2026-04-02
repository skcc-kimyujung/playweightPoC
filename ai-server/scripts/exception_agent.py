"""
예외 처리 AI Agent

실행 중 액션 실패 시:
  1. 현재 DOM 스냅샷 수집
  2. 기준 DOM과 비교 (diff)
  3. LLM 호출 → 실패 원인 분석 + 해소 tool 순서 한 번에 결정
  4. Playwright MCP 순차 실행
  5. 원래 액션 재시도
  6. 결과 반환 (resolved / 예외 상세 기록)
"""

import asyncio
import json
import logging
import re
import sys
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv
load_dotenv(ROOT / ".env")

from app.client.llm_client import LlmClient

logger = logging.getLogger(__name__)
llm = LlmClient()


# ---------------------------------------------------------------------------
# DOM diff
# ---------------------------------------------------------------------------
def _dom_diff(baseline: str, current: str) -> str:
    if not baseline:
        return "(기준 스냅샷 없음 — 현재 상태만 분석)"
    base_lines = set(baseline.splitlines())
    curr_lines  = set(current.splitlines())
    added   = [l for l in curr_lines - base_lines if l.strip()]
    removed = [l for l in base_lines - curr_lines if l.strip()]
    parts = []
    if removed:
        parts.append("사라진 요소:\n" + "\n".join(f"  - {l}" for l in removed[:20]))
    if added:
        parts.append("새로 생긴 요소:\n" + "\n".join(f"  + {l}" for l in added[:20]))
    return "\n".join(parts) if parts else "DOM 변화 없음"


# ---------------------------------------------------------------------------
# ref 추출
# ---------------------------------------------------------------------------
def _find_ref(snapshot: str, label: str) -> str:
    if not label or not snapshot:
        return ""
    for line in snapshot.splitlines():
        if label in line:
            m = re.search(r"\[ref=(e\d+)\]", line)
            if m:
                return m.group(1)
    keywords = [w for w in label.split() if len(w) > 1]
    for line in snapshot.splitlines():
        if all(kw in line for kw in keywords):
            m = re.search(r"\[ref=(e\d+)\]", line)
            if m:
                return m.group(1)
    return ""


# ---------------------------------------------------------------------------
# snapshot 텍스트 추출
# ---------------------------------------------------------------------------
def _snap_text(result) -> str:
    if result.isError or not result.content:
        return ""
    part = result.content[0]
    return getattr(part, "text", None) or str(part)


# ---------------------------------------------------------------------------
# LLM — 실패 원인 분석 + 해소 steps 한 번에 결정
# ---------------------------------------------------------------------------
def _ask_llm(failed_action: dict, current_snapshot: str, dom_diff_text: str) -> dict:
    """
    반환:
    {
      "analysis": "실패 원인 한 문장",
      "resolution_steps": [
        {"tool": "browser_press_key", "params": {"key": "Escape"}, "reason": "모달 닫기"},
        {"tool": "browser_snapshot",  "params": {},                "reason": "DOM 갱신 확인"},
        {"tool": "browser_click",     "params": {"element": "삭제하기", "ref": ""}, "reason": "원래 액션 재시도"}
      ]
    }
    """
    prompt = f"""
너는 UI 테스트 자동화 예외 처리 에이전트다.
아래 정보를 바탕으로 실패 원인을 분석하고, 해소하기 위한 Playwright MCP tool 호출 순서를 결정하라.

## 실패한 액션
- action_sequence : {failed_action.get('seq')}
- tool_name       : {failed_action.get('tool_name')}
- element label   : {failed_action.get('label')}
- 오류 메시지     : {failed_action.get('error')}

## DOM 변화 (기준 vs 현재)
{dom_diff_text}

## 현재 DOM 스냅샷 (앞 3000자)
{current_snapshot[:3000]}

## 사용 가능한 tool
- browser_snapshot : 현재 DOM 스냅샷 취득 (params: {{}})
- browser_click    : 요소 클릭 (params: {{"element": "라벨", "ref": "eXXX"}})
- browser_type     : 텍스트 입력 (params: {{"element": "라벨", "ref": "eXXX", "text": "값"}})
- browser_navigate : 페이지 이동 (params: {{"url": "https://..."}})
- browser_press_key: 키 입력 (params: {{"key": "Escape" | "Enter" | ...}})
- browser_scroll   : 스크롤 (params: {{"direction": "down" | "up"}})

## 지시
1. 실패 원인을 한 문장으로 분석하라.
2. 해소하기 위한 tool 호출 순서를 결정하라 (최대 5단계).
   - 각 step마다 reason(이 툴을 선택한 이유)을 한 문장으로 작성하라.
   - ref(Playwright MCP가 페이지를 분석할 때 각 요소에 붙여주는 임시 ID) 값은 위 DOM 스냅샷에서 직접 찾아 채워라. 없으면 빈 문자열로 두어라.
   - 해소 후 원래 액션을 다시 시도하는 단계도 포함하라.

반드시 아래 JSON 형식으로만 답하라 (설명 없이):
{{
  "analysis": "실패 원인 한 문장",
  "resolution_steps": [
    {{"tool": "browser_press_key", "params": {{"key": "Escape"}}, "reason": "모달이 떠있어 클릭을 막고 있으므로 닫기"}},
    {{"tool": "browser_snapshot",  "params": {{}},                "reason": "닫힌 후 DOM 상태 확인"}},
    {{"tool": "browser_click",     "params": {{"element": "삭제하기", "ref": ""}}, "reason": "원래 액션 재시도"}}
  ]
}}
"""
    raw = llm.complete(prompt, max_tokens=1000, timeout=60.0)
    raw = re.sub(r"```(?:json)?\s*", "", raw).replace("```", "").strip()
    m = re.search(r"\{.*\}", raw, re.DOTALL)
    if m:
        try:
            return json.loads(m.group())
        except Exception:
            pass
    return {"analysis": raw[:200], "resolution_steps": []}


# ---------------------------------------------------------------------------
# 메인: 예외 처리
# ---------------------------------------------------------------------------
async def handle_exception(
    session,
    failed_action: dict,
    current_snapshot: str,
    baseline_snapshot: str = "",
) -> dict:
    """
    Args:
        session           : Playwright MCP ClientSession
        failed_action     : {seq, tool_name, label, error, text, url}
        current_snapshot  : 실패 시점 DOM 스냅샷
        baseline_snapshot : 기준 DOM 스냅샷 (없으면 빈 문자열)

    Returns:
        {
            "resolved"        : bool,
            "analysis"        : str,
            "tools_executed"  : list[dict],
            "retry_ok"        : bool,
            "final_snapshot"  : str,
            "exception_record": dict,
        }
    """
    seq   = failed_action.get("seq")
    tname = failed_action.get("tool_name")
    label = failed_action.get("label", "")
    error = failed_action.get("error", "")

    logger.info("🤖 [예외Agent] seq=%s | %s | %s", seq, tname, error)

    # 1. DOM diff
    diff_text = _dom_diff(baseline_snapshot, current_snapshot)
    logger.info("🤖 [예외Agent] DOM diff:\n%s", diff_text[:500])

    # 2. LLM 호출 — 원인 분석 + 해소 steps 한 번에 결정
    llm_result = _ask_llm(failed_action, current_snapshot, diff_text)
    analysis   = llm_result.get("analysis", "")
    steps      = llm_result.get("resolution_steps", [])

    logger.info("🤖 [예외Agent] 분석: %s", analysis)
    logger.info("🤖 [예외Agent] 해소 steps %d개", len(steps))

    final_snapshot = current_snapshot
    history: list[dict] = []

    # 3. 해소 tool 순차 실행
    for i, step in enumerate(steps, 1):
        tool   = step.get("tool", "")
        params = step.get("params", {})
        reason = step.get("reason", "")

        # ref 비어있으면 현재 스냅샷에서 직접 채우기
        if "ref" in params and not params["ref"]:
            params["ref"] = _find_ref(final_snapshot, params.get("element", ""))

        logger.info("🤖 [예외Agent] step %d/%d | %s | 이유: %s | params: %s",
                    i, len(steps), tool, reason, params)

        ok = False
        result_summary = ""
        try:
            r = await session.call_tool(tool, params)
            ok = not r.isError
            result_summary = _snap_text(r)[:100] if ok else "오류 발생"

            # 스냅샷 갱신
            if tool == "browser_snapshot":
                final_snapshot = _snap_text(r) or final_snapshot
            elif ok:
                await asyncio.sleep(2.0)
                snap_r = await session.call_tool("browser_snapshot", {})
                final_snapshot = _snap_text(snap_r) or final_snapshot

        except Exception as exc:
            result_summary = str(exc)
            logger.error("🤖 [예외Agent] step %d 실패: %s", i, exc)

        logger.info("🤖 [예외Agent] step %d → %s", i, "✅" if ok else "❌")

        history.append({
            "tool"          : tool,
            "params"        : params,
            "reason"        : reason,
            "ok"            : ok,
            "result_summary": result_summary,
        })

    # 4. 원래 액션 재시도
    retry_ok = False
    if tname and tname != "browser_snapshot":
        retry_params: dict = {}

        if tname == "browser_click":
            ref = _find_ref(final_snapshot, label)
            retry_params = {"element": label}
            if ref:
                retry_params["ref"] = ref
            else:
                logger.warning("🤖 [예외Agent] 재시도 ref 없음 | label=%s", label)

        elif tname == "browser_type":
            ref = _find_ref(final_snapshot, label)
            retry_params = {"element": label, "ref": ref, "text": failed_action.get("text", "")}

        elif tname == "browser_navigate":
            retry_params = {"url": failed_action.get("url", "")}

        elif tname == "browser_press_key":
            retry_params = {"key": failed_action.get("params", {}).get("key", "Enter")}

        else:
            retry_params = {"element": label}

        try:
            logger.info("🤖 [예외Agent] 재시도 | %s | %s", tname, retry_params)
            r = await session.call_tool(tname, retry_params)
            retry_ok = not r.isError
            history.append({
                "tool"          : tname,
                "params"        : retry_params,
                "reason"        : "원래 실패 액션 재시도",
                "ok"            : retry_ok,
                "result_summary": "재시도 성공" if retry_ok else "재시도 실패",
                "is_retry"      : True,
            })
            logger.info("🤖 [예외Agent] 재시도 → %s", "✅ 성공" if retry_ok else "❌ 실패")
        except Exception as exc:
            logger.error("🤖 [예외Agent] 재시도 실패: %s", exc)
            history.append({
                "tool"          : tname,
                "params"        : retry_params,
                "reason"        : "원래 실패 액션 재시도",
                "ok"            : False,
                "result_summary": str(exc),
                "is_retry"      : True,
            })

    resolved = retry_ok

    # 로그: 전체 히스토리
    logger.info("🤖 [예외Agent] 실행 히스토리:")
    for i, h in enumerate(history, 1):
        flag    = "🔁" if h.get("is_retry") else "  "
        outcome = "✅" if h["ok"] else "❌"
        logger.info("  %s %d. [%s] %s | 이유: %s | 결과: %s",
                    flag, i, outcome, h["tool"], h["reason"], h["result_summary"])

    logger.info("🤖 [예외Agent] 완료 | resolved=%s", resolved)

    exception_record = {
        "seq"           : seq,
        "tool_name"     : tname,
        "label"         : label,
        "original_error": error,
        "dom_diff"      : diff_text,
        "ai_analysis"   : analysis,
        "tools_executed": history,
        "resolved"      : resolved,
        "retry_ok"      : retry_ok,
    }

    return {
        "resolved"        : resolved,
        "analysis"        : analysis,
        "tools_executed"  : history,
        "retry_ok"        : retry_ok,
        "final_snapshot"  : final_snapshot,
        "exception_record": exception_record,
    }
