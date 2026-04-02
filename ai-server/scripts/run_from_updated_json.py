"""
test_execution_action_202603191715_updated.json 의 mcp_tool 필드를
LLM 없이 Playwright MCP tool 호출로 변환해 순차 실행.

흐름:
  1. updated JSON + chunks JSON 로드
  2. Tool Group(chunk) 단위로 액션 구성
  3. 순차 실행 (AI 없음)
     - browser_navigate : url 직접 사용
     - browser_click    : snapshot → label 텍스트 매칭 → ref 추출 → 호출
     - browser_type     : snapshot → label 텍스트 매칭 → ref 추출 → 호출
     - execution_excluded: 스킵
  4. 액션 실패 시 → 예외 Agent 호출 (AI 개입)
     - DOM diff (기준 vs 현재)
     - LLM 상황 분석 + 해소 tool 결정
     - Playwright 실행 후 원래 액션 재시도
     - 성공 → 중단 지점부터 재개 / 실패 → 다음 그룹으로
  5. 결과 출력: Tool Group 목록 + 액션별 성공 / 실패 / 예외해소
  6. 회귀 결과 JSON 저장 (원본과 동일 포맷 + 예외 기록 포함)
     docs/regression/test_execution_action_{timestamp}.json

실행:
    cd ai-server && python scripts/run_from_updated_json.py
사전 조건: analyze_and_update_tc.py 를 먼저 실행해 updated JSON + chunks 생성 필요
"""

import asyncio
import contextlib
import datetime
import json
import logging
import os
import pathlib
import re
import sys
import threading

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv
load_dotenv(ROOT / ".env")

from scripts.exception_agent import handle_exception
from app.client.llm_client import LlmClient

_llm = LlmClient()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    datefmt="%H:%M:%S",
    stream=sys.stdout,
)
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 경로
# ---------------------------------------------------------------------------
UPDATED_JSON    = ROOT / "docs" / "updatejson" / "test_execution_action_202603191715_updated.json"
CHUNKS_JSON     = ROOT / "docs" / "updatejson" / "chunks_202603191715.json"
UPDATETS_HTML   = ROOT / "docs" / "updatets"   / "testcase_202603191715_updated.html"
REGRESSION_DIR  = ROOT / "docs" / "regression"
MCPUPDATETC_DIR = ROOT / "docs" / "mcpupdatetc"
REGRESSION_DIR.mkdir(parents=True, exist_ok=True)
MCPUPDATETC_DIR.mkdir(parents=True, exist_ok=True)

# ---------------------------------------------------------------------------
# 1. 파일 로드
# ---------------------------------------------------------------------------
if not UPDATED_JSON.exists():
    print(f"[오류] 파일 없음: {UPDATED_JSON.name}")
    print("  먼저 실행: python scripts/analyze_and_update_tc.py")
    raise SystemExit(1)

with open(UPDATED_JSON, encoding="utf-8") as f:
    raw = json.load(f)
actions: list[dict] = next(iter(raw.values()))
print(f"[로드] 액션 {len(actions)}개")

chunks: list[dict] = []
tc_catalog: dict = {}
if CHUNKS_JSON.exists():
    with open(CHUNKS_JSON, encoding="utf-8") as f:
        _chunks_data = json.load(f)
    if isinstance(_chunks_data, list):
        chunks     = _chunks_data
        tc_catalog = {}
    else:
        chunks     = _chunks_data.get("chunks", [])
        tc_catalog = _chunks_data.get("tc_catalog", {})
    print(f"[로드] Tool Group {len(chunks)}개")
else:
    print("[경고] chunks 파일 없음 → 전체를 단일 그룹으로 실행")

# ---------------------------------------------------------------------------
# 2. Tool Group 단위로 액션 구성
# ---------------------------------------------------------------------------
# 전체 액션을 action_sequence 순으로 정렬
_sorted_actions = sorted(
    (a for a in actions if a.get("action_sequence") is not None),
    key=lambda x: x["action_sequence"],
)

# chunk_id → 해당 청크 액션 목록 매핑 (action_sequences 길이만큼 _sorted_actions에서 순차 슬라이스)
# chunks를 chunk_id 순으로 정렬 후 순서대로 슬라이싱
_chunk_action_map: dict[int, list] = {}
_offset = 0
for _c in sorted(chunks, key=lambda x: x.get("chunk_id", 0)):
    _count = len(_c.get("action_sequences", []))
    _chunk_action_map[_c["chunk_id"]] = _sorted_actions[_offset:_offset + _count]
    _offset += _count

def _build_groups() -> list[dict]:
    """chunks가 있으면 chunk 단위, 없으면 전체를 하나의 그룹으로"""
    if not chunks:
        non_req = [a for a in _sorted_actions
                   if (a.get("mcp_tool") or {}).get("tool_name") is not None]
        return [{"chunk_id": 1, "name": "전체", "actions": non_req}]

    groups = []
    for c in chunks:
        # analyze_and_update_tc 가 넣은 global_sequences 없으면 chunk_id 사용 (구 chunks JSON 호환)
        lookup_id = c.get("global_sequences")
        if lookup_id is None:
            lookup_id = c.get("chunk_id")
        raw_actions = _chunk_action_map.get(lookup_id, [])
        group_actions = [
            a for a in raw_actions
            if (a.get("mcp_tool") or {}).get("tool_name") is not None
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
    """중복 텍스트 제거: 'ABC ABC' → 'ABC'"""
    if not label:
        return label
    half = len(label) // 2
    if half > 1 and label[:half] == label[half:]:
        return label[:half]
    # 앞 절반이 뒤에 포함된 경우도 처리
    for cut in range(2, len(label) // 2 + 1):
        part = label[:cut]
        if label == part * (len(label) // cut) and len(label) % cut == 0:
            return part
    return label


def _find_ref(snapshot: str, label: str) -> str:
    """스냅샷에서 label 텍스트를 포함하는 줄에서 ref 추출 (LLM 없음)"""
    if not label or not snapshot:
        return ""

    # 중복 텍스트 정규화 후 후보 목록 생성
    candidates = list({label, _normalize_label(label)})
    lines = snapshot.split("\n")

    # 1차: 각 후보 전체 매칭
    for cand in candidates:
        for line in lines:
            if cand in line:
                m = re.search(r"\[ref=(e\d+)\]", line)
                if m:
                    return m.group(1)

    # 2차: 키워드 분리 fallback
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
    """스냅샷에서 현재 페이지 URL 추출."""
    m = re.search(r"Page URL:\s*(https?://\S+)", snapshot)
    return m.group(1) if m else ""


# ---------------------------------------------------------------------------
# 그룹 완료 상태 판단 (skip_if 조건 평가 → LLM 판단)
# ---------------------------------------------------------------------------

def _eval_skip_conditions(skip_if: dict, snapshot: str, current_url: str) -> str:
    """
    chunk의 skip_if 조건 평가.

    skip_if 구조:
      {
        "url_contains"       : ["/dashboard", "/home"],   # OR - URL에 하나라도 포함
        "visible_text_any"   : ["로그아웃", "대시보드"],  # OR - 하나라도 보이면 완료 신호
        "not_visible_text_all": ["아이디", "비밀번호"]    # AND - 하나라도 보이면 미완료 블로커
      }

    Returns: "skip" | "continue" | "ask_llm"
    """
    snap_lower = snapshot.lower()
    url_lower  = current_url.lower()

    # 1. 미완료 블로커 체크: 하나라도 보이면 → 스킵 금지
    for text in skip_if.get("not_visible_text_all", []):
        if text.lower() in snap_lower:
            logger.debug("🔍 [완료판단] 블로커 발견: '%s' → continue", text)
            return "continue"

    # 2. 완료 신호 체크: visible_text_any 또는 url_contains 중 하나라도 충족
    text_match = any(t.lower() in snap_lower for t in skip_if.get("visible_text_any", []))
    url_match  = any(u.lower() in url_lower  for u in skip_if.get("url_contains", []))

    if text_match or url_match:
        matched = []
        if text_match:
            matched.append("visible_text_any")
        if url_match:
            matched.append("url_contains")
        logger.debug("🔍 [완료판단] 완료 신호 충족: %s → skip", matched)
        return "skip"

    return "ask_llm"


def _llm_judge_already_done(group_name: str, snapshot: str, skip_if: dict | None) -> tuple[bool, str]:
    """
    LLM에게 그룹 완료 여부 판단 요청 (skip_if 없거나 조건이 애매할 때만 호출).
    확신 없으면 보수적으로 False 반환.
    """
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
- 확신이 없으면 반드시 false (보수적으로 판단, 헛스킵 방지)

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
    """
    step 레벨 skip_if 조건 평가 → 애매하면 LLM 판단.
    확신 없으면 (False, ...) 반환 (헛스킵 방지 우선).
    """
    group_name = group.get("name", "")
    skip_if    = group.get("skip_if")

    # 1단계: skip_if 조건 평가
    if skip_if:
        decision = _eval_skip_conditions(skip_if, snapshot, current_url)
        logger.debug("🔍 [완료판단] 그룹=%s | skip_if 평가=%s", group_name, decision)
        if decision == "skip":
            return True,  "skip_if 완료 조건 충족"
        if decision == "continue":
            return False, "skip_if 블로커 감지 (미완료)"
        # ask_llm → fall through

    # 2단계: LLM 판단 (skip_if 없거나 조건 애매할 때만)
    logger.info("🤖 [완료판단] LLM 판단 요청 | 그룹=%s", group_name)
    return _llm_judge_already_done(group_name, snapshot, skip_if)


# ---------------------------------------------------------------------------
# 4. 실행 로직
# ---------------------------------------------------------------------------
def _detect_start_url(actions: list[dict]) -> str:
    """액션 목록에서 시작 URL 추출 (로그인 API → 페이지 URL 역추론)"""
    from urllib.parse import urlparse
    for a in sorted(actions, key=lambda x: x.get("action_sequence") or 0):
        url = a.get("http_url") or ""
        if "login" in url.lower() and "/api/" in url:
            parsed = urlparse(url)
            return f"{parsed.scheme}://{parsed.netloc}/ko/login"
    return ""


async def _find_ref_with_retry(session, label: str, snapshot_ref: list, retries: int = 3, delay: float = 2.0) -> str:
    """ref를 찾지 못하면 스냅샷을 갱신하며 최대 retries회 재시도."""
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
    """마지막 browser_type 이후에 click 또는 press_key가 있으면 True (폼 제출 있음)."""
    last_type_idx = -1
    for i, a in enumerate(group_actions):
        if (a.get("mcp_tool") or {}).get("tool_name") == "browser_type":
            last_type_idx = i
    if last_type_idx == -1:
        return True  # type 자체가 없으면 Enter 불필요
    for a in group_actions[last_type_idx + 1:]:
        t = (a.get("mcp_tool") or {}).get("tool_name", "")
        if t in ("browser_click", "browser_press_key"):
            return True
    return False


async def _execute_groups(session, groups: list[dict]) -> list[dict]:
    """Tool Group 단위 순차 실행. 결과 반환."""
    results = []
    # snapshot_ref[0] 으로 공유: mutable container로 헬퍼에 전달
    snapshot_ref = [""]

    # 시작 URL로 먼저 이동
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
            "chunk_id":   g["chunk_id"],
            "name":       g["name"],
            "actions":    [],
            "success":    0,
            "fail":       0,
            "skipped":    False,
        }

        last_tname = None  # 그룹 마지막 실행 tool 추적 (자동 Enter 판단용)
        is_first_action = True  # 그룹 첫 액션 여부

        for a in g["actions"]:
            tool    = a.get("mcp_tool") or {}
            tname   = tool.get("tool_name")
            params  = tool.get("params") or {}
            seq     = a.get("action_sequence")
            atype   = a.get("action_type")
            label   = params.get("element", a.get("description", ""))

            action_result = {
                "action_sequence": seq,
                "action_type":     atype,
                "tool_name":       tname,
                "label":           label,
                "ok":              False,
                "error":           None,
            }

            try:
                # ── browser_navigate ──────────────────────────────────────
                if tname == "browser_navigate":
                    # 직전 액션이 type이고 아직 제출 안 했으면 → navigate 전에 먼저 Enter
                    if last_tname == "browser_type":
                        logger.info("🎭 [자동] browser_press_key | key=Enter (navigate 전 폼 제출)")
                        r_enter = await session.call_tool("browser_press_key", {"key": "Enter"})
                        await asyncio.sleep(3.0)
                        snapshot_ref[0] = ""
                        print(f"  {'auto':>3} | {'browser_press_key':<22} | {'Enter (pre-navigate)':<30} | {'✅ OK' if not r_enter.isError else '❌ FAIL'}")

                    url = params.get("url", "")
                    logger.info("🎭 [seq=%s] browser_navigate | url=%s", seq, url)
                    r = await session.call_tool("browser_navigate", {"url": url})
                    await asyncio.sleep(3.0)  # SPA 로딩 대기
                    if r.isError:
                        raise RuntimeError(_tool_text(r) or "navigate 실패")
                    snapshot_ref[0] = await _take_snapshot(session)
                    action_result["ok"] = True

                # ── browser_click ─────────────────────────────────────────
                elif tname == "browser_click":
                    if is_first_action:
                        # 1회 먼저 시도 → URL 보고 "이미 완료" 판단 → 필요시 추가 재시도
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
                        ref = await _find_ref_with_retry(session, label, snapshot_ref, retries=3)
                        if not ref:
                            raise RuntimeError(f"ref 없음 | label={label}")

                    logger.info("🎭 [seq=%s] browser_click | label=%s | ref=%s", seq, label, ref)
                    r = await session.call_tool("browser_click", {"element": label, "ref": ref})
                    await asyncio.sleep(1.5)
                    if r.isError:
                        raise RuntimeError(_tool_text(r) or "click 실패")
                    snapshot_ref[0] = await _take_snapshot(session)
                    action_result["ok"] = True

                # ── browser_type ──────────────────────────────────────────
                elif tname == "browser_type":
                    if is_first_action:
                        # 1회 먼저 시도 → URL 보고 "이미 완료" 판단 → 필요시 추가 재시도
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
                    # type은 DOM 큰 변화 없음 → 기존 snapshot 재사용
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
                    action_result["ok"] = True  # 스킵은 실패 아님

                if action_result["ok"]:
                    last_tname = tname
                    action_result["snapshot"] = snapshot_ref[0]
                    is_first_action = False

            except Exception as exc:
                action_result["error"] = str(exc)
                logger.error("❌ [seq=%s] %s 실패: %s", seq, tname, exc)

                # ── 예외 Agent 호출 ────────────────────────────────────────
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
                # 일반 출력 (예외Agent 미개입)
                status = "✅ OK" if action_result["ok"] else f"❌ FAIL: {action_result['error']}"
                print(f"  seq={seq:>3} | {tname:<22} | {label[:30]:<30} | {status}")

            group_result["actions"].append(action_result)
            if action_result["ok"]:
                group_result["success"] += 1
            else:
                group_result["fail"] += 1

        # ── 그룹 마지막이 browser_type이고 click/press_key 없으면 자동 Enter ──
        if last_tname == "browser_type" and not _group_has_submit(g["actions"]):
            logger.info("🎭 [자동] browser_press_key | key=Enter (폼 제출)")
            r = await session.call_tool("browser_press_key", {"key": "Enter"})
            await asyncio.sleep(3.0)  # 로그인 등 페이지 전환 대기
            if not r.isError:
                snapshot_ref[0] = await _take_snapshot(session)
            print(f"  {'auto':>3} | {'browser_press_key':<22} | {'Enter (auto)':<30} | {'✅ OK' if not r.isError else '❌ FAIL'}")

        # 그룹 최종 snapshot 저장 (DOM 비교용)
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
    """
    실행 결과를 원본 test_execution_action JSON과 동일한 포맷으로 저장.
    - 실행된 액션: metadata.snapshot = browser_snapshot 결과
    - 실행 안 된 액션(request 등): 원본 필드 그대로 복사
    """
    # seq → group_action_result 매핑
    seq_result: dict[int, dict] = {}
    for g in group_results:
        for ar in g["actions"]:
            seq_result[ar["action_sequence"]] = ar

    regression_actions = []
    for a in sorted(actions, key=lambda x: x.get("action_sequence") or 0):
        seq  = a.get("action_sequence")
        ar   = seq_result.get(seq)

        # 기본 필드: 원본에서 복사
        rec = {k: v for k, v in a.items() if k != "mcp_tool"}
        rec["timestamp"] = run_ts

        if ar:
            # 실행된 액션: snapshot + 결과 기록
            rec["http_status"] = 200 if ar["ok"] else 500
            rec["metadata"]    = json.dumps({
                "snapshot":       ar.get("snapshot", ""),
                "tool_name":      ar.get("tool_name", ""),
                "ok":             ar.get("ok", False),
                "error":          ar.get("error"),
                "label":          ar.get("label", ""),
                "exception_agent": ar.get("exception_agent"),  # 예외 Agent 기록
            }, ensure_ascii=False)
        # request/기타 실행 안 된 액션은 원본 metadata 그대로 유지

        regression_actions.append(rec)

    out = {f"regression_{run_ts}": regression_actions}
    out_path = REGRESSION_DIR / f"test_execution_action_{run_ts}.json"
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)

    print(f"\n[저장] 회귀 결과 JSON → {out_path.name}")
    return out_path


# ---------------------------------------------------------------------------
# MCP 실행 결과 TC HTML 저장 (docs/mcpupdatetc/)
# ---------------------------------------------------------------------------
def _save_mcp_tc_html(group_results: list[dict], run_ts: str) -> pathlib.Path | None:
    """
    testcase_202603191715_updated.html 을 기반으로
    각 TC 행 끝에 실행 결과 / 사용 도구 / 실행 방식 3개 컬럼을 추가해 저장.
    기존 TC 내용(테스트 항목, 입력/조건, 기대 결과)은 그대로 유지.
    """
    if not UPDATETS_HTML.exists():
        logger.warning("updatets HTML 없음 → mcpupdatetc 스킵 (%s)", UPDATETS_HTML.name)
        return None

    # tc_id → source_chunk 매핑 (tc_catalog 있을 때만)
    tc_id_to_chunk: dict[str, str] = {}
    for sec in tc_catalog.get("sections", []):
        for t in sec.get("tcs", []):
            tc_id = t.get("tc_id", "")
            if tc_id and t.get("source_chunk"):
                tc_id_to_chunk[tc_id] = t["source_chunk"]

    # chunk name → 실행 요약
    name_to_group: dict[str, dict] = {g["name"]: g for g in group_results}

    def _chunk_summary(chunk_name: str) -> dict:
        g = name_to_group.get(chunk_name)
        if not g:
            return {"status": "미실행", "tools": [], "ai": False}
        if g.get("skipped"):
            return {"status": "스킵", "tools": [], "ai": False}
        status = "성공" if g["fail"] == 0 else "실패"
        tools  = list({ar["tool_name"] for ar in g["actions"] if ar.get("tool_name")})
        ai     = any(ar.get("exception_agent") for ar in g["actions"])
        return {"status": status, "tools": tools, "ai": ai}

    STATUS_ICON  = {"성공": "✅ 성공", "실패": "❌ 실패", "스킵": "⏭ 스킵", "미실행": "— 미실행"}
    STATUS_CLASS = {"성공": "rs-ok",  "실패": "rs-fail",  "스킵": "rs-skip",  "미실행": "rs-none"}

    extra_style = """
.rs-ok   { color: #059669; font-weight: 600; font-size: 11px; }
.rs-fail { color: #dc2626; font-weight: 600; font-size: 11px; }
.rs-skip { color: #d97706; font-weight: 600; font-size: 11px; }
.rs-none { color: #9ca3af; font-size: 11px; }
.tool-tag { display: inline-block; font-size: 10px; background: var(--color-background-tertiary); border: 1px solid var(--color-border-tertiary); border-radius: 4px; padding: 1px 5px; margin: 1px 2px 1px 0; font-family: var(--font-mono); }
.ai-tag  { display: inline-block; font-size: 10px; background: #fef3c7; color: #92400e; border-radius: 99px; padding: 1px 7px; font-weight: 600; }
.mcp-tag { display: inline-block; font-size: 10px; background: #e0f2fe; color: #0369a1; border-radius: 99px; padding: 1px 7px; }
.run-meta { font-size: 12px; color: var(--color-text-secondary); margin-bottom: 16px; padding: 8px 12px; background: var(--color-background-secondary); border-radius: 6px; }"""

    html = UPDATETS_HTML.read_text(encoding="utf-8")

    # 1) 기존 </style> 앞에 새 CSS 삽입
    html = html.replace("</style>", extra_style + "\n</style>", 1)

    # 2) 헤더 행: <th style="width:90px">구분</th></tr> 뒤에 새 th 3개 추가
    html = html.replace(
        '<th style="width:90px">구분</th></tr>',
        '<th style="width:90px">구분</th>'
        '<th style="width:80px">실행 결과</th>'
        '<th style="width:170px">사용 도구</th>'
        '<th style="width:100px">실행 방식</th>'
        '</tr>',
    )

    # 3) TC 행: tc-id 셀로 tc_id 추출 → 실행 결과 td 3개 추가
    def _inject_result(m: re.Match) -> str:
        row = m.group(0)
        tc_id_m = re.search(r'class="tc-id">([^<]+)<', row)
        if not tc_id_m:
            return row
        tc_id      = tc_id_m.group(1).strip()
        chunk_name = tc_id_to_chunk.get(tc_id, "")
        summ       = _chunk_summary(chunk_name)
        status     = summ["status"]
        tools      = summ["tools"]
        ai         = summ["ai"]

        tool_tags  = "".join(f'<span class="tool-tag">{t}</span>' for t in tools) or "—"
        exec_mode  = '<span class="ai-tag">AI 개입</span>' if ai else '<span class="mcp-tag">Playwright MCP</span>'
        status_td  = f'<td><span class="{STATUS_CLASS[status]}">{STATUS_ICON[status]}</span></td>'

        return row.replace("</tr>", f'{status_td}<td>{tool_tags}</td><td>{exec_mode}</td></tr>', 1)

    html = re.sub(r'<tr><td class="tc-id">.*?</tr>', _inject_result, html)

    # 4) 실행 시각 메타 삽입 (<div class="wrap"> 바로 뒤)
    meta = f'<div class="run-meta">실행 시각: {run_ts[:4]}-{run_ts[4:6]}-{run_ts[6:8]} {run_ts[8:10]}:{run_ts[10:12]}</div>\n'
    html = html.replace('<div class="wrap">', '<div class="wrap">\n' + meta, 1)

    out_path = MCPUPDATETC_DIR / f"tc_mcp_result_{run_ts}.html"
    out_path.write_text(html, encoding="utf-8")
    print(f"\n[저장] MCP 실행 결과 TC HTML → {out_path.name}")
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

    # ── 최종 결과 요약 ──────────────────────────────────────────────────────
    print("\n" + "="*60)
    print("실행 결과 요약")
    print("="*60)
    total_ok   = sum(g["success"] for g in results)
    total_fail = sum(g["fail"]    for g in results)

    for g in results:
        if g.get("skipped"):
            icon = "⏭ "
            print(f"  {icon} [{g['chunk_id']}] {g['name']:<30} | SKIPPED")
        else:
            icon = "✅" if g["fail"] == 0 else "❌"
            print(f"  {icon} [{g['chunk_id']}] {g['name']:<30} | ✅ {g['success']}  ❌ {g['fail']}")

    print(f"\n  전체: ✅ {total_ok}  ❌ {total_fail}")
    print("="*60)

    # ── 회귀 결과 JSON 저장 ──────────────────────────────────────────────────
    _save_regression_json(results, run_ts)

    # ── MCP 실행 결과 TC HTML 저장 ───────────────────────────────────────────
    _save_mcp_tc_html(results, run_ts)

    return results


if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

asyncio.run(_main())