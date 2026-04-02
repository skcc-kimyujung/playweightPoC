"""
run_from_updated_json.py + gap_report 누락 액션 자동 보완 버전

흐름:
  1. updated JSON + chunks JSON + gap_report JSON 로드
  2. Tool Group(chunk) 단위로 액션 구성
  3. 순차 실행 — 각 액션 실행 직전, gap_report 체크
     - 해당 seq 앞에 누락 의심 구간이 있으면 → LLM이 스냅샷 보고 선행 액션 실행
     - 이후 원래 액션 실행
  4. 액션 실패 시 → 예외 Agent 호출
  5. 결과 출력 + 회귀 결과 JSON 저장

실행:
    cd ai-server && python scripts/run_with_gap_fill.py
사전 조건: analyze_and_update_add_case.py 를 먼저 실행해 gap_report 생성 필요
"""

import asyncio
import datetime
import json
import logging
import os
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv
load_dotenv(ROOT / ".env")

from scripts.exception_agent import handle_exception
from app.client.llm_client import LlmClient

_llm = LlmClient()

logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s | %(levelname)s | %(message)s",
    datefmt="%H:%M:%S",
    stream=sys.stdout,
)
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 경로
# ---------------------------------------------------------------------------
UPDATED_JSON   = ROOT / "docs" / "updatejson" / "test_execution_action_202603191715_updated.json"
CHUNKS_JSON    = ROOT / "docs" / "updatejson" / "chunks_202603191715.json"
GAP_JSON       = ROOT / "docs" / "updatejson" / "gap_report_202603191715.json"
REGRESSION_DIR = ROOT / "docs" / "regression"
REGRESSION_DIR.mkdir(parents=True, exist_ok=True)

# ---------------------------------------------------------------------------
# 1. 파일 로드
# ---------------------------------------------------------------------------
if not UPDATED_JSON.exists():
    print(f"[오류] 파일 없음: {UPDATED_JSON.name}")
    print("  먼저 실행: python scripts/analyze_and_update_add_case.py")
    raise SystemExit(1)

with open(UPDATED_JSON, encoding="utf-8") as f:
    raw = json.load(f)
actions: list[dict] = next(iter(raw.values()))
print(f"[로드] 액션 {len(actions)}개")

chunks: list[dict] = []
if CHUNKS_JSON.exists():
    with open(CHUNKS_JSON, encoding="utf-8") as f:
        chunks = json.load(f)
    print(f"[로드] Tool Group {len(chunks)}개")
else:
    print("[경고] chunks 파일 없음 → 전체를 단일 그룹으로 실행")

# gap_report 로드 → {after_seq: gap_info} 맵 구성
# 누락 구간(before_seq ~ after_seq) 이후 연속되는 seq들에도 동일한 gap 적용
# (예: seq=45 누락 → seq=46(엑셀) 뿐 아니라 seq=47(삭제)도 같은 선행 조건 필요)
gap_map: dict[int, dict] = {}
if GAP_JSON.exists():
    with open(GAP_JSON, encoding="utf-8") as f:
        gap_report = json.load(f)

    all_seqs = sorted(
        a.get("action_sequence")
        for a in actions
        if a.get("action_sequence") is not None
    )
    seq_set = set(all_seqs)

    for g in gap_report:
        if g.get("suspicion_level") not in ("high", "medium"):
            continue
        after = g["after_seq"]
        gap_map[after] = g
        # after_seq 바로 다음 seq에도 같은 선행 조건 적용
        # (예: seq=45 누락 → seq=46 뿐 아니라 seq=47 직전에도 라디오버튼 클릭 필요)
        idx = all_seqs.index(after) if after in seq_set else -1
        if idx >= 0 and idx + 1 < len(all_seqs):
            next_seq = all_seqs[idx + 1]
            if next_seq not in gap_map:
                gap_map[next_seq] = g

    print(f"[로드] gap_report {len(gap_report)}개 (보완 대상 seq: {sorted(gap_map.keys())})")
else:
    print("[경고] gap_report 파일 없음 → 누락 보완 없이 실행")

# ---------------------------------------------------------------------------
# 2. Tool Group 단위로 액션 구성
# ---------------------------------------------------------------------------
seq_map: dict[int, dict] = {
    a.get("action_sequence"): a
    for a in actions
    if a.get("action_sequence") is not None
}

def _build_groups() -> list[dict]:
    if not chunks:
        non_req = [a for a in sorted(actions, key=lambda x: x.get("action_sequence") or 0)
                   if (a.get("mcp_tool") or {}).get("tool_name") is not None]
        return [{"chunk_id": 1, "name": "전체", "skip_if": None, "actions": non_req}]

    groups = []
    for c in chunks:
        seqs = c.get("action_sequences", [])
        group_actions = [
            seq_map[s] for s in sorted(seqs)
            if s in seq_map
            and (seq_map[s].get("mcp_tool") or {}).get("tool_name") is not None
        ]
        groups.append({
            "chunk_id": c.get("chunk_id"),
            "name":     c.get("name"),
            "skip_if":  c.get("skip_if"),
            "actions":  group_actions,
        })
    return groups

groups = _build_groups()

print("\n[Tool Group 목록]")
for g in groups:
    print(f"  [{g['chunk_id']}] {g['name']} | 실행 액션 {len(g['actions'])}개")

# ---------------------------------------------------------------------------
# 3. Playwright MCP 헬퍼
# ---------------------------------------------------------------------------
def _playwright_args() -> tuple[str, list[str]]:
    cmd      = os.environ.get("MCP_PLAYWRIGHT_CMD", "npx").strip()
    args_str = os.environ.get("MCP_PLAYWRIGHT_ARGS", "-y,@playwright/mcp@latest").strip()
    args_list = [a.strip() for a in args_str.split(",") if a.strip()]
    return cmd, args_list or ["-y", "@playwright/mcp@latest"]

def _tool_text(result) -> str:
    if result.isError or not result.content:
        return ""
    part = result.content[0]
    return getattr(part, "text", None) or str(part)

def _normalize_label(label: str) -> str:
    if not label:
        return label
    half = len(label) // 2
    if half > 1 and label[:half] == label[half:]:
        return label[:half]
    for cut in range(2, len(label) // 2 + 1):
        part = label[:cut]
        if label == part * (len(label) // cut) and len(label) % cut == 0:
            return part
    return label

def _find_ref(snapshot: str, label: str) -> str:
    """
    스냅샷에서 label에 해당하는 ref를 찾는다.
    Phase 1: 한국어 단어 경계 일치 (앞뒤로 한국어/영숫자가 붙지 않은 경우만)
             예) "삭제" 검색 시 "전체삭제"는 제외, 독립된 "삭제"만 매칭
    Phase 2: substring 매칭 (fallback)
    """
    if not label or not snapshot:
        return ""
    candidates = list({label, _normalize_label(label)})
    lines = snapshot.split("\n")

    # Phase 1: 단어 경계 매칭 (앞뒤 한국어·영숫자 없음)
    for cand in candidates:
        pattern = re.compile(r'(?<![가-힣a-zA-Z0-9])' + re.escape(cand) + r'(?![가-힣a-zA-Z0-9])')
        for line in lines:
            if pattern.search(line):
                m = re.search(r"\[ref=(e\d+)\]", line)
                if m:
                    return m.group(1)

    # Phase 2: substring 매칭 (fallback)
    for cand in candidates:
        for line in lines:
            if cand in line:
                m = re.search(r"\[ref=(e\d+)\]", line)
                if m:
                    return m.group(1)

    keywords = [w for w in _normalize_label(label).split() if len(w) > 1]
    for line in lines:
        if all(kw in line for kw in keywords):
            m = re.search(r"\[ref=(e\d+)\]", line)
            if m:
                return m.group(1)
    return ""

async def _take_snapshot(session) -> str:
    snap = await session.call_tool("browser_snapshot", {})
    return _tool_text(snap)

def _extract_page_url(snapshot: str) -> str:
    m = re.search(r"Page URL:\s*(https?://\S+)", snapshot)
    return m.group(1) if m else ""

# ---------------------------------------------------------------------------
# 그룹 완료 상태 판단
# ---------------------------------------------------------------------------
def _eval_skip_conditions(skip_if: dict, snapshot: str, current_url: str) -> str:
    snap_lower = snapshot.lower()
    url_lower  = current_url.lower()
    for text in skip_if.get("not_visible_text_all", []):
        if text.lower() in snap_lower:
            return "continue"
    text_match = any(t.lower() in snap_lower for t in skip_if.get("visible_text_any", []))
    url_match  = any(u.lower() in url_lower  for u in skip_if.get("url_contains", []))
    if text_match or url_match:
        return "skip"
    return "ask_llm"

def _llm_judge_already_done(group_name: str, snapshot: str, skip_if: dict | None) -> tuple[bool, str]:
    skip_if_desc = ""
    if skip_if:
        skip_if_desc = f"\n## 완료 판단 힌트\n{json.dumps(skip_if, ensure_ascii=False, indent=2)}"
    prompt = f"""
너는 UI 테스트 자동화 에이전트다.
현재 DOM 스냅샷을 보고 "{group_name}" 단계가 이미 완료된 상태인지 판단하라.

## 현재 DOM 스냅샷 (앞 2000자)
{snapshot[:2000]}
{skip_if_desc}
## 판단 기준
- already_done=true : 해당 단계의 목표가 이미 달성되어 실행 불필요
- already_done=false: 아직 실행이 필요한 상태
- 확신이 없으면 반드시 false (보수적으로 판단)

반드시 아래 JSON 형식으로만 답하라 (설명 없이):
{{"already_done": true, "reason": "판단 근거 한 문장"}}
"""
    try:
        raw = _llm.complete(prompt, max_tokens=150, timeout=30.0)
        raw = re.sub(r"```(?:json)?\s*", "", raw).replace("```", "").strip()
        m = re.search(r"\{.*\}", raw, re.DOTALL)
        if m:
            result = json.loads(m.group())
            return result.get("already_done", False), result.get("reason", "")
    except Exception as e:
        logger.warning("🤖 [완료판단] LLM 호출 실패: %s → 보수적으로 미완료 판단", e)
    return False, "LLM 판단 실패 → 보수적으로 미완료"

def _check_group_done(group: dict, snapshot: str, current_url: str) -> tuple[bool, str]:
    group_name = group.get("name", "")
    skip_if    = group.get("skip_if")
    if skip_if:
        decision = _eval_skip_conditions(skip_if, snapshot, current_url)
        if decision == "skip":
            return True,  "skip_if 완료 조건 충족"
        if decision == "continue":
            return False, "skip_if 블로커 감지 (미완료)"
    logger.info("🤖 [완료판단] LLM 판단 요청 | 그룹=%s", group_name)
    return _llm_judge_already_done(group_name, snapshot, skip_if)

# ---------------------------------------------------------------------------
# 누락 액션 보완 — LLM이 스냅샷 보고 선행 액션 실행
# ---------------------------------------------------------------------------
async def _run_gap_fill(session, gap_info: dict, snapshot: str) -> tuple[str, list[dict]]:
    """
    gap_report의 estimated_missing 액션들을 스냅샷 기반으로 실행.
    Returns: (갱신된 snapshot, 실행 기록 목록)
    """
    estimated = gap_info.get("estimated_missing", [])
    if not estimated:
        return snapshot, []

    # LLM에게 스냅샷 + 누락 추정 액션 전달 → 실제 실행할 params 결정
    est_text = "\n".join(
        f"- [{e.get('action_type')}] {e.get('description')} (이유: {e.get('reason')})"
        for e in estimated
    )
    prompt = f"""
너는 UI 테스트 자동화 에이전트다.
수행기록 녹화 시 누락된 것으로 추정되는 액션들이 있다.
현재 DOM 스냅샷을 분석하여, 누락된 액션을 수행할 수 있는 요소를 찾아 실행 계획을 반환하라.

## 누락 추정 액션
{est_text}

## 현재 DOM 스냅샷 (전체)
{snapshot}

## 지시
- 스냅샷 전체를 보고 누락 액션의 목적을 달성할 수 있는 요소를 스스로 판단하라.
- ref 값은 스냅샷에 실제로 존재하는 값([ref=eXXX] 형태)만 사용하라.
- 실행할 액션이 없으면 빈 배열을 반환하라.

반드시 아래 JSON 형식으로만 답하라 (설명 없이):
[
  {{"tool": "browser_click", "params": {{"element": "요소설명", "ref": "e123"}}, "reason": "실행 이유"}}
]
"""
    raw = _llm.complete(prompt, max_tokens=500, timeout=60.0)
    raw = re.sub(r"```(?:json)?\s*", "", raw).replace("```", "").strip()
    m = re.search(r"\[.*\]", raw, re.DOTALL)
    fill_steps = []
    if m:
        try:
            fill_steps = json.loads(m.group())
        except Exception:
            pass

    executed = []
    current_snap = snapshot

    for step in fill_steps:
        tool   = step.get("tool", "")
        params = step.get("params", {})
        reason = step.get("reason", "")

        # ref 비어있으면 스냅샷에서 채우기
        if "ref" in params and not params["ref"]:
            params["ref"] = _find_ref(current_snap, params.get("element", ""))

        logger.info("🔧 [갭보완] %s | 이유: %s | params: %s", tool, reason, params)
        try:
            r = await session.call_tool(tool, params)
            ok = not r.isError
            if ok:
                await asyncio.sleep(1.5)
                snap_r = await session.call_tool("browser_snapshot", {})
                current_snap = _tool_text(snap_r) or current_snap
            executed.append({"tool": tool, "params": params, "reason": reason, "ok": ok})
            print(f"  {'gap':>3} | {tool:<22} | {reason[:30]:<30} | {'✅ OK' if ok else '❌ FAIL'}")
        except Exception as exc:
            logger.error("🔧 [갭보완] 실패: %s", exc)
            executed.append({"tool": tool, "params": params, "reason": reason, "ok": False, "error": str(exc)})
            print(f"  {'gap':>3} | {tool:<22} | {reason[:30]:<30} | ❌ FAIL: {exc}")

    return current_snap, executed

# ---------------------------------------------------------------------------
# 4. 실행 로직
# ---------------------------------------------------------------------------
def _detect_start_url(actions: list[dict]) -> str:
    from urllib.parse import urlparse
    for a in sorted(actions, key=lambda x: x.get("action_sequence") or 0):
        url = a.get("http_url") or ""
        if "login" in url.lower() and "/api/" in url:
            parsed = urlparse(url)
            return f"{parsed.scheme}://{parsed.netloc}/ko/login"
    return ""

async def _find_ref_with_retry(session, label: str, snapshot_ref: list, retries: int = 3, delay: float = 2.0) -> str:
    for attempt in range(retries):
        if not snapshot_ref[0]:
            snapshot_ref[0] = await _take_snapshot(session)
        ref = _find_ref(snapshot_ref[0], label)
        if ref:
            return ref
        if attempt < retries - 1:
            logger.info("⏳ ref 없음, %.1fs 후 스냅샷 재취득 (시도 %d/%d) | label=%s", delay, attempt + 1, retries, label)
            await asyncio.sleep(delay)
            snapshot_ref[0] = await _take_snapshot(session)
    return ""

def _group_has_submit(group_actions: list[dict]) -> bool:
    last_type_idx = -1
    for i, a in enumerate(group_actions):
        if (a.get("mcp_tool") or {}).get("tool_name") == "browser_type":
            last_type_idx = i
    if last_type_idx == -1:
        return True
    for a in group_actions[last_type_idx + 1:]:
        t = (a.get("mcp_tool") or {}).get("tool_name", "")
        if t in ("browser_click", "browser_press_key"):
            return True
    return False

async def _execute_groups(session, groups: list[dict]) -> list[dict]:
    results = []
    snapshot_ref = [""]

    start_url = _detect_start_url(actions)
    if start_url:
        logger.info("🎭 초기 navigate | url=%s", start_url)
        await session.call_tool("browser_navigate", {"url": start_url})
        await asyncio.sleep(3.0)

    for g in groups:
        print(f"\n{'='*60}")
        print(f"▶ Tool Group [{g['chunk_id']}] {g['name']}")
        print(f"{'='*60}")

        group_result = {
            "chunk_id": g["chunk_id"],
            "name":     g["name"],
            "actions":  [],
            "success":  0,
            "fail":     0,
            "skipped":  False,
            "gap_fills": [],
        }

        last_tname      = None
        is_first_action = True

        for a in g["actions"]:
            tool       = a.get("mcp_tool") or {}
            tname      = tool.get("tool_name")
            params     = tool.get("params") or {}
            seq        = a.get("action_sequence")
            atype      = a.get("action_type")
            label      = params.get("element", a.get("description", ""))
            coordinate = params.get("coordinate")   # 녹화 시 기록된 좌표 (fallback용)

            action_result = {
                "action_sequence": seq,
                "action_type":     atype,
                "tool_name":       tname,
                "label":           label,
                "ok":              False,
                "error":           None,
            }

            # ── gap 보완 체크 ─────────────────────────────────────────────
            if seq in gap_map:
                gap_info = gap_map[seq]
                logger.info("🔧 [갭보완] seq=%s 앞에 누락 의심 | %s", seq, gap_info.get("summary", ""))
                print(f"  {'---':>3}   gap 보완 시도 | {gap_info.get('summary', '')[:50]}")
                if not snapshot_ref[0]:
                    snapshot_ref[0] = await _take_snapshot(session)
                # 갭보완 직전 스냅샷 일부 로깅 (라디오버튼 존재 여부 확인용)
                snap_preview = snapshot_ref[0][:3000] if snapshot_ref[0] else ""
                logger.debug("🔧 [갭보완] 스냅샷 미리보기:\n%s", snap_preview)
                logger.info("🔧 [갭보완] 스냅샷 라디오버튼 포함 여부: %s",
                            any(kw in snap_preview for kw in ["radio", "라디오", "checkbox", "체크"]))
                new_snap, fill_log = await _run_gap_fill(session, gap_info, snapshot_ref[0])
                snapshot_ref[0] = new_snap
                group_result["gap_fills"].extend(fill_log)

            try:
                # ── browser_navigate ──────────────────────────────────────
                if tname == "browser_navigate":
                    if last_tname == "browser_type":
                        logger.info("🎭 [자동] browser_press_key | key=Enter (navigate 전 폼 제출)")
                        r_enter = await session.call_tool("browser_press_key", {"key": "Enter"})
                        await asyncio.sleep(3.0)
                        snapshot_ref[0] = ""
                        print(f"  {'auto':>3} | {'browser_press_key':<22} | {'Enter (pre-navigate)':<30} | {'✅ OK' if not r_enter.isError else '❌ FAIL'}")
                    url = params.get("url", "")
                    logger.info("🎭 [seq=%s] browser_navigate | url=%s", seq, url)
                    r = await session.call_tool("browser_navigate", {"url": url})
                    await asyncio.sleep(3.0)
                    if r.isError:
                        raise RuntimeError(_tool_text(r) or "navigate 실패")
                    snapshot_ref[0] = await _take_snapshot(session)
                    action_result["ok"] = True

                # ── browser_click ─────────────────────────────────────────
                elif tname == "browser_click":
                    if is_first_action:
                        if not snapshot_ref[0]:
                            snapshot_ref[0] = await _take_snapshot(session)
                        ref = _find_ref(snapshot_ref[0], label)
                        if not ref:
                            current_url = _extract_page_url(snapshot_ref[0])
                            done, reason = _check_group_done(g, snapshot_ref[0], current_url)
                            if done:
                                group_result["skipped"] = True
                                group_result["skip_reason"] = reason
                                logger.info("⏭  [seq=%s] 그룹 스킵 | %s", seq, reason)
                                break
                            ref = await _find_ref_with_retry(session, label, snapshot_ref, retries=9)
                        if not ref:
                            group_result["skipped"] = True
                            logger.info("⏭  [seq=%s] 그룹 스킵 | 첫 액션 ref 없음 | label=%s", seq, label)
                            break
                    else:
                        # 이전 클릭 후 DOM이 바뀌었을 수 있으므로 스냅샷 강제 갱신
                        snapshot_ref[0] = await _take_snapshot(session)
                        ref = await _find_ref_with_retry(session, label, snapshot_ref, retries=3)
                        if not ref:
                            raise RuntimeError(f"ref 없음 | label={label}")

                    logger.info("🎭 [seq=%s] browser_click | label=%s | ref=%s", seq, label, ref)
                    r = await session.call_tool("browser_click", {"element": label, "ref": ref})
                    await asyncio.sleep(3.0)
                    if r.isError:
                        # Fallback 1: Enter 키 (열려있는 다이얼로그의 기본 버튼 실행)
                        logger.info("🎭 [seq=%s] Enter key fallback | label=%s", seq, label)
                        r_enter = await session.call_tool("browser_press_key", {"key": "Enter"})
                        await asyncio.sleep(2.0)
                        if not r_enter.isError:
                            logger.info("🎭 [seq=%s] Enter key fallback 성공", seq)
                        else:
                            # Fallback 2: 열려있는 팝업/다이얼로그 닫기 (Escape) 후 다음 액션으로
                            logger.info("🎭 [seq=%s] 팝업 cleanup → Escape | label=%s", seq, label)
                            await session.call_tool("browser_press_key", {"key": "Escape"})
                            await asyncio.sleep(1.0)
                            snapshot_ref[0] = await _take_snapshot(session)
                            raise RuntimeError(_tool_text(r) or "click 실패")
                    snapshot_ref[0] = await _take_snapshot(session)
                    action_result["ok"] = True

                # ── browser_type ──────────────────────────────────────────
                elif tname == "browser_type":
                    if is_first_action:
                        if not snapshot_ref[0]:
                            snapshot_ref[0] = await _take_snapshot(session)
                        ref = _find_ref(snapshot_ref[0], label)
                        if not ref:
                            current_url = _extract_page_url(snapshot_ref[0])
                            done, reason = _check_group_done(g, snapshot_ref[0], current_url)
                            if done:
                                group_result["skipped"] = True
                                group_result["skip_reason"] = reason
                                logger.info("⏭  [seq=%s] 그룹 스킵 | %s", seq, reason)
                                break
                            ref = await _find_ref_with_retry(session, label, snapshot_ref, retries=9)
                        if not ref:
                            group_result["skipped"] = True
                            logger.info("⏭  [seq=%s] 그룹 스킵 | 첫 액션 ref 없음 | label=%s", seq, label)
                            break
                    else:
                        ref = await _find_ref_with_retry(session, label, snapshot_ref)
                        if not ref:
                            raise RuntimeError(f"ref 없음 | label={label}")
                    text = params.get("text", "")
                    logger.info("🎭 [seq=%s] browser_type | label=%s | text=%s | ref=%s", seq, label, text, ref)
                    r = await session.call_tool("browser_type", {"element": label, "ref": ref, "text": text})
                    await asyncio.sleep(0.3)
                    if r.isError:
                        raise RuntimeError(_tool_text(r) or "type 실패")
                    action_result["ok"] = True

                # ── browser_press_key ─────────────────────────────────────
                elif tname == "browser_press_key":
                    key = params.get("key", "Enter")
                    logger.info("🎭 [seq=%s] browser_press_key | key=%s", seq, key)
                    r = await session.call_tool("browser_press_key", {"key": key})
                    await asyncio.sleep(2.0)
                    if r.isError:
                        raise RuntimeError(_tool_text(r) or "press_key 실패")
                    snapshot_ref[0] = await _take_snapshot(session)
                    action_result["ok"] = True

                else:
                    logger.warning("⚠️  [seq=%s] 알 수 없는 tool: %s → 스킵", seq, tname)
                    action_result["ok"] = True

                if action_result["ok"]:
                    last_tname = tname
                    action_result["snapshot"] = snapshot_ref[0]
                    is_first_action = False

            except Exception as exc:
                action_result["error"] = str(exc)
                logger.error("❌ [seq=%s] %s 실패: %s", seq, tname, exc)

                if not group_result["skipped"] and tname and tname != "execution_excluded":
                    print(f"  seq={seq:>3} | {tname:<22} | {label[:30]:<30} | ❌ FAIL → 🤖 예외Agent 호출")
                    baseline_snap = group_result.get("baseline_snapshot", "")
                    current_snap  = snapshot_ref[0] or await _take_snapshot(session)

                    agent_result = await handle_exception(
                        session,
                        failed_action={
                            "seq":       seq,
                            "tool_name": tname,
                            "label":     label,
                            "error":     str(exc),
                            "text":      params.get("text", ""),
                            "url":       params.get("url", ""),
                        },
                        current_snapshot=current_snap,
                        baseline_snapshot=baseline_snap,
                    )

                    action_result["exception_agent"] = agent_result["exception_record"]

                    if agent_result["resolved"]:
                        action_result["ok"]    = True
                        action_result["error"] = None
                        snapshot_ref[0] = agent_result["final_snapshot"]
                        last_tname      = tname
                        is_first_action = False
                        print(f"  seq={seq:>3} | {tname:<22} | {label[:30]:<30} | 🤖 예외해소 ✅ 재개")
                    else:
                        print(f"  seq={seq:>3} | {tname:<22} | {label[:30]:<30} | 🤖 예외해소 ❌ 다음그룹")

            if not action_result.get("exception_agent"):
                status = "✅ OK" if action_result["ok"] else f"❌ FAIL: {action_result['error']}"
                print(f"  seq={seq:>3} | {tname:<22} | {label[:30]:<30} | {status}")

            group_result["actions"].append(action_result)
            if action_result["ok"]:
                group_result["success"] += 1
            else:
                group_result["fail"] += 1

        # 그룹 마지막이 browser_type이고 click/press_key 없으면 자동 Enter
        if last_tname == "browser_type" and not _group_has_submit(g["actions"]):
            logger.info("🎭 [자동] browser_press_key | key=Enter (폼 제출)")
            r = await session.call_tool("browser_press_key", {"key": "Enter"})
            await asyncio.sleep(3.0)
            if not r.isError:
                snapshot_ref[0] = await _take_snapshot(session)
            print(f"  {'auto':>3} | {'browser_press_key':<22} | {'Enter (auto)':<30} | {'✅ OK' if not r.isError else '❌ FAIL'}")

        group_result["snapshot"] = snapshot_ref[0]

        if group_result["skipped"]:
            print(f"  → ⏭  SKIPPED (실행 조건 미충족)")
        else:
            print(f"  → 성공 {group_result['success']} / 실패 {group_result['fail']}")
        results.append(group_result)

    return results

# ---------------------------------------------------------------------------
# 회귀 결과 JSON 저장
# ---------------------------------------------------------------------------
def _save_regression_json(group_results: list[dict], run_ts: str) -> pathlib.Path:
    seq_result: dict[int, dict] = {}
    for g in group_results:
        for ar in g["actions"]:
            seq_result[ar["action_sequence"]] = ar

    regression_actions = []
    for a in sorted(actions, key=lambda x: x.get("action_sequence") or 0):
        seq = a.get("action_sequence")
        ar  = seq_result.get(seq)
        rec = {k: v for k, v in a.items() if k != "mcp_tool"}
        rec["timestamp"] = run_ts
        if ar:
            rec["http_status"] = 200 if ar["ok"] else 500
            rec["metadata"]    = json.dumps({
                "snapshot":        ar.get("snapshot", ""),
                "tool_name":       ar.get("tool_name", ""),
                "ok":              ar.get("ok", False),
                "error":           ar.get("error"),
                "label":           ar.get("label", ""),
                "exception_agent": ar.get("exception_agent"),
            }, ensure_ascii=False)
        regression_actions.append(rec)

    out = {f"regression_{run_ts}": regression_actions}
    out_path = REGRESSION_DIR / f"test_execution_action_{run_ts}.json"
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    print(f"\n[저장] 회귀 결과 JSON → {out_path.name}")
    return out_path

# ---------------------------------------------------------------------------
# 5. 메인 실행
# ---------------------------------------------------------------------------
async def _main():
    cmd, args_list = _playwright_args()
    if not cmd:
        print("[오류] MCP_PLAYWRIGHT_CMD 미설정")
        raise SystemExit(1)

    try:
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
    except ImportError:
        print("[오류] pip install mcp")
        raise SystemExit(1)

    run_ts = datetime.datetime.now().strftime("%Y%m%d%H%M")

    print("\n[Playwright MCP] 세션 시작...")
    async with stdio_client(
        StdioServerParameters(command=cmd, args=args_list, env=None)
    ) as (r, w):
        from mcp import ClientSession
        async with ClientSession(r, w) as session:
            await session.initialize()
            print("[Playwright MCP] 연결 완료\n")
            results = await _execute_groups(session, groups)

    print("\n" + "="*60)
    print("실행 결과 요약")
    print("="*60)
    total_ok   = sum(g["success"] for g in results)
    total_fail = sum(g["fail"]    for g in results)

    for g in results:
        gap_cnt = len(g.get("gap_fills", []))
        gap_str = f" (갭보완 {gap_cnt}개)" if gap_cnt else ""
        if g.get("skipped"):
            print(f"  ⏭  [{g['chunk_id']}] {g['name']:<30} | SKIPPED{gap_str}")
        else:
            icon = "✅" if g["fail"] == 0 else "❌"
            print(f"  {icon} [{g['chunk_id']}] {g['name']:<30} | ✅ {g['success']}  ❌ {g['fail']}{gap_str}")

    print(f"\n  전체: ✅ {total_ok}  ❌ {total_fail}")
    print("="*60)

    _save_regression_json(results, run_ts)
    return results


if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

asyncio.run(_main())
