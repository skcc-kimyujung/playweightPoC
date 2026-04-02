"""
Microsoft Playwright MCP (npx @playwright/mcp) 클라이언트.

전체 액션 재현 흐름:
  1. 액션 목록을 순서대로 실행
  2. navigate → browser_navigate
  3. type/click 배치 → browser_snapshot → LLM(ref 추출) → browser_type/click
  4. request 액션은 스킵 (API 호출은 브라우저가 자동 처리)

env: MCP_PLAYWRIGHT_CMD, MCP_PLAYWRIGHT_ARGS
     close_browser=false → 영구 세션 유지
"""

import asyncio
import contextlib
import json
import logging
import os
import re
import threading
from typing import Any

logger = logging.getLogger(__name__)

_MCP_CALL_COUNT = 0
_LLM_CALL_COUNT = 0


def _mcp_log(tool: str, **kwargs) -> int:
    global _MCP_CALL_COUNT
    _MCP_CALL_COUNT += 1
    n = _MCP_CALL_COUNT
    kv = " | ".join(f"{k}={v}" for k, v in kwargs.items())
    logger.info("🎭 [Playwright #%d] %s%s", n, tool, f" | {kv}" if kv else "")
    return n


# ---------------------------------------------------------------------------
# 환경변수
# ---------------------------------------------------------------------------
def _playwright_args() -> tuple[str, list[str]]:
    cmd = os.environ.get("MCP_PLAYWRIGHT_CMD", "npx").strip()
    args_str = os.environ.get("MCP_PLAYWRIGHT_ARGS", "-y,@playwright/mcp@latest").strip()
    args_list = [a.strip() for a in args_str.split(",") if a.strip()]
    return cmd, args_list or ["-y", "@playwright/mcp@latest"]


def _should_close_browser() -> bool:
    v = (os.environ.get("CLOSE_BROWSER") or os.environ.get("close_browser") or "true").strip().lower()
    return v not in ("0", "false", "no")


def _tool_text(result: Any) -> str:
    if result.isError or not result.content:
        return ""
    part = result.content[0]
    return getattr(part, "text", None) or str(part)


# ---------------------------------------------------------------------------
# LLM
# ---------------------------------------------------------------------------
def _extract_json_list(text: str) -> list:
    text = re.sub(r"```(?:json)?\s*", "", text).replace("```", "").strip()
    match = re.search(r"\[.*\]", text, re.DOTALL)
    if match:
        try:
            return json.loads(match.group())
        except Exception:
            pass
    return []


_SNAPSHOT_MAX_CHARS = 30000  # LLM에 넘길 스냅샷 최대 크기 (gpt-4.1 = 128k context)


def _filter_snapshot(snapshot_text: str, labels: list[str], window: int = 50) -> str:
    """라벨 텍스트 주변 라인 추출.

    전체 라벨 문자열로 매칭 (단어 분리 금지).
    [ref=eN]이 포함된 줄을 우선 선택. 없으면 마지막 매칭 줄 사용.
    """
    if len(snapshot_text) <= _SNAPSHOT_MAX_CHARS:
        return snapshot_text

    lines = snapshot_text.split("\n")
    best_match = -1  # 전체 라벨 + [ref=eN] 포함 줄
    last_match = -1  # 전체 라벨만 포함 줄

    for label in labels:
        if not label:
            continue
        for i, line in enumerate(lines):
            if label in line:
                last_match = i
                if re.search(r"\[ref=e\d+\]", line):
                    best_match = i

    # 전체 라벨로 못 찾으면 단어 분리로 재시도 (fallback)
    if best_match < 0 and last_match < 0:
        keywords = []
        for lbl in labels:
            keywords.extend(w for w in lbl.split() if len(w) > 1)
        keywords = list(set(keywords))
        for i, line in enumerate(lines):
            if any(kw in line for kw in keywords):
                last_match = i
                if re.search(r"\[ref=e\d+\]", line):
                    best_match = i

    target = best_match if best_match >= 0 else last_match

    if target >= 0:
        start = max(0, target - window)
        end = min(len(lines), target + window + 1)
        filtered = "\n".join(lines[i] for i in range(start, end))
        if filtered and len(filtered) <= _SNAPSHOT_MAX_CHARS:
            return filtered

    # fallback: 앞 절반(네비게이션) + 뒤 절반(폼/버튼) 함께 전송
    half = _SNAPSHOT_MAX_CHARS // 2
    return snapshot_text[:half] + "\n...(중략)...\n" + snapshot_text[-half:]


def _is_valid_ref(ref: str) -> bool:
    """Playwright MCP ref는 반드시 e+숫자 형식 (예: e162)."""
    return bool(re.match(r"^e\d+$", ref or ""))


def _build_ref_prompt(items: list[str], snapshot: str) -> str:
    return (
        "아래는 Playwright MCP 접근성 트리 스냅샷입니다.\n"
        "각 요소는 [ref=eN] 형식의 고유 ID를 가집니다 (예: [ref=e12], [ref=e162]).\n"
        "액션 목록의 각 액션이 조작해야 할 요소의 ref를 찾아주세요.\n\n"
        "액션 목록:\n" + "\n".join(items) + "\n\n"
        "규칙:\n"
        "- 반드시 JSON 배열만 반환 (설명, 분석, 마크다운 코드블록 금지)\n"
        "- ref는 반드시 eN 형식 (예: e12, e162)\n"
        "- 요소를 찾지 못하면 해당 index는 배열에서 제외\n"
        "- 예: [{\"index\": 0, \"ref\": \"e12\"}, {\"index\": 1, \"ref\": \"e162\"}]\n\n"
        f"스냅샷:\n{snapshot}"
    )


def _ask_llm_refs(snapshot_text: str, batch: list[dict]) -> dict:
    """스냅샷에서 배치 액션들의 ref를 한 번에 추출. 빈 응답 또는 잘못된 ref면 재시도."""
    global _LLM_CALL_COUNT
    from app.client.llm_client import LlmClient
    llm = LlmClient()
    _LLM_CALL_COUNT += 1
    n = _LLM_CALL_COUNT

    items = []
    labels = []
    for i, a in enumerate(batch):
        label = a.get("label") or a.get("description") or ""
        labels.append(label)
        items.append(f'{i}. {a["action_type"]} - "{label}"')

    # 스냅샷을 라벨 기준으로 필터링해 축소
    filtered_snapshot = _filter_snapshot(snapshot_text, labels)
    logger.info("🤖 [LLM #%d] ref 추출 | 액션 %d개 | snapshot %d→%d chars",
                n, len(batch), len(snapshot_text), len(filtered_snapshot))

    prompt = _build_ref_prompt(items, filtered_snapshot)
    response = llm.complete(prompt, max_tokens=300)
    logger.info("🤖 [LLM #%d] 응답: %s", n, response)

    # 빈 응답이거나 ref가 모두 잘못된 형식이면 앞부분 스냅샷으로 재시도
    parsed_items = _extract_json_list(response)
    valid_refs = [it for it in parsed_items if _is_valid_ref(it.get("ref", ""))]

    if not response.strip() or (parsed_items and not valid_refs):
        reason = "빈 응답" if not response.strip() else f"잘못된 ref 형식({[it.get('ref') for it in parsed_items]})"
        logger.warning("🤖 [LLM #%d] %s → 재시도", n, reason)
        retry_snapshot = snapshot_text[:_SNAPSHOT_MAX_CHARS]
        retry_prompt = _build_ref_prompt(items, retry_snapshot)
        response = llm.complete(retry_prompt, max_tokens=300)
        logger.info("🤖 [LLM #%d] 재시도 응답: %s", n, response)
        parsed_items = _extract_json_list(response)
        valid_refs = [it for it in parsed_items if _is_valid_ref(it.get("ref", ""))]

    result = {}
    for item in (valid_refs if valid_refs else parsed_items):
        idx = item.get("index")
        ref = item.get("ref", "")
        if idx is not None and ref:
            result[idx] = ref
    return result


# ---------------------------------------------------------------------------
# 영구 세션
# ---------------------------------------------------------------------------
_PERSISTENT_SESSION: Any = None
_PERSISTENT_EXIT_STACK: Any = None


async def _get_or_create_persistent_session() -> Any:
    global _PERSISTENT_SESSION, _PERSISTENT_EXIT_STACK
    if _PERSISTENT_SESSION is not None:
        return _PERSISTENT_SESSION

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    cmd, args_list = _playwright_args()
    stack = contextlib.AsyncExitStack()
    read_stream, write_stream = await stack.enter_async_context(
        stdio_client(StdioServerParameters(command=cmd, args=args_list, env=None))
    )
    session = await stack.enter_async_context(ClientSession(read_stream, write_stream))
    await session.initialize()
    _PERSISTENT_EXIT_STACK = stack
    _PERSISTENT_SESSION = session
    logger.info("[Playwright MCP] 영구 세션 시작")
    return session


async def close_persistent_session() -> None:
    global _PERSISTENT_SESSION, _PERSISTENT_EXIT_STACK
    if _PERSISTENT_EXIT_STACK is not None:
        try:
            await _PERSISTENT_EXIT_STACK.aclose()
        except Exception as e:
            logger.warning("[Playwright MCP] 세션 종료 오류: %s", e)
    _PERSISTENT_SESSION = None
    _PERSISTENT_EXIT_STACK = None
    logger.info("[Playwright MCP] 세션 종료")


# ---------------------------------------------------------------------------
# 액션 파싱 헬퍼
# ---------------------------------------------------------------------------
def _parse_actions(raw_actions: list[dict]) -> list[dict]:
    """JSON 액션에서 필요한 필드만 추출. request 액션 제외. action_sequence 순 정렬."""
    sorted_actions = sorted(raw_actions, key=lambda a: a.get("action_sequence") or 0)
    result = []
    for a in sorted_actions:
        if a.get("action_type") == "request":
            continue
        # metadata가 JSON 문자열인 경우(DB 원본) 파싱; 테스트 스크립트가 이미 추출한 경우는 무시
        metadata = {}
        try:
            metadata = json.loads(a.get("metadata") or "{}")
        except Exception:
            pass
        result.append({
            "action_type": a.get("action_type"),
            "description": a.get("description", ""),
            # 테스트 스크립트가 이미 top-level에 추출한 label/value 우선 사용
            "label": a.get("label") or metadata.get("label", ""),
            "value": a.get("value") if a.get("value") is not None else metadata.get("value"),
            "http_url": a.get("http_url"),
        })
    return result


def _extract_navigate_url(action: dict) -> str | None:
    """navigate 액션에서 URL 추출."""
    if action.get("http_url"):
        return action["http_url"]
    desc = action.get("description", "")
    match = re.search(r"https?://\S+", desc)
    return match.group() if match else None


# ---------------------------------------------------------------------------
# 탭 관리 헬퍼
# ---------------------------------------------------------------------------
async def _close_extra_tabs(session: Any) -> None:
    """엑셀 다운로드 등으로 새 탭이 열렸으면 닫고 원래 탭으로 복귀."""
    try:
        result = await session.call_tool("browser_tab_list", {})
        text = _tool_text(result)
        if not text:
            return
        tab_lines = [l for l in text.splitlines() if l.strip()]
        if len(tab_lines) <= 1:
            return
        logger.info("[Playwright MCP] 새 탭 %d개 감지 → 첫 번째 탭으로 복귀", len(tab_lines))
        # 첫 번째 탭(원래 탭)으로 돌아감
        await session.call_tool("browser_tab_select", {"index": 0})
        await asyncio.sleep(0.3)
    except Exception as e:
        logger.debug("[Playwright MCP] 탭 관리 스킵: %s", e)


# ---------------------------------------------------------------------------
# 스냅샷 헬퍼
# ---------------------------------------------------------------------------
async def _take_snapshot(session: Any, min_len: int = 500) -> str:
    """스냅샷 촬영. SPA 초기 로딩 시 트리가 불안정하므로 크기가 안정될 때까지 대기."""
    prev_len = -1
    snapshot_text = ""
    for attempt in range(4):
        _mcp_log("browser_snapshot")
        snap = await session.call_tool("browser_snapshot", {})
        snapshot_text = _tool_text(snap)
        cur_len = len(snapshot_text) if snapshot_text else 0

        if cur_len > min_len and cur_len == prev_len:
            break  # 크기 안정됨
        if cur_len > min_len and prev_len > min_len:
            break  # 두 번 연속 충분한 크기면 OK

        logger.info("[Playwright MCP] 스냅샷 대기 | len=%d→%d (attempt %d)", prev_len, cur_len, attempt + 1)
        prev_len = cur_len
        await asyncio.sleep(1.5)

    logger.info("[Playwright MCP] 스냅샷 수집 | length=%d", len(snapshot_text))
    return snapshot_text


# ---------------------------------------------------------------------------
# 전체 액션 재현 플로우
# ---------------------------------------------------------------------------
async def _replay_flow(
    session: Any,
    url: str,
    actions: list[dict],
    close_after: bool,
) -> dict[str, Any]:
    result: dict[str, Any] = {"ok": False, "url": url, "message": "", "final_url": url}

    # 첫 페이지 이동
    _mcp_log("browser_navigate", url=url)
    nav = await session.call_tool("browser_navigate", {"url": url})
    if nav.isError:
        result["error"] = _tool_text(nav) or "browser_navigate 실패"
        return result
    await asyncio.sleep(1.5)  # 페이지 초기 로드 대기

    parsed = _parse_actions(actions)
    current_snapshot = ""  # 현재 유효한 스냅샷 (클릭 후 무효화)

    i = 0
    while i < len(parsed):
        action = parsed[i]
        atype = action["action_type"]

        # navigate 액션
        if atype == "navigate":
            nav_url = _extract_navigate_url(action)
            if nav_url:
                logger.info("🗺  [TC매핑] navigate → browser_navigate | url=%s", nav_url)
                _mcp_log("browser_navigate", url=nav_url)
                await session.call_tool("browser_navigate", {"url": nav_url})
                await asyncio.sleep(2.0)
            current_snapshot = ""  # 페이지 전환 후 스냅샷 무효화
            i += 1
            continue

        # click: 클릭마다 개별 처리 (클릭 후 페이지 DOM이 바뀔 수 있음)
        if atype == "click":
            if not current_snapshot:
                current_snapshot = await _take_snapshot(session)

            ref_map = await asyncio.to_thread(_ask_llm_refs, current_snapshot, [action])
            ref = ref_map.get(0, "")
            label = action.get("label") or action.get("description") or ""

            if ref:
                logger.info("🗺  [TC매핑] click → browser_click | label=%s | ref=%s", label, ref)
                _mcp_log("browser_click", label=label, ref=ref)
                r = await session.call_tool("browser_click", {"element": label, "ref": ref})
                if r.isError:
                    logger.warning("[Playwright MCP] click 실패: %s", _tool_text(r))
                else:
                    await asyncio.sleep(1.0)  # 모달/폼/페이지 전환 대기
                    # 새 탭이 열렸으면 닫고 원래 탭으로 복귀
                    await _close_extra_tabs(session)
            else:
                logger.warning("[Playwright MCP] ref 없음, 스킵 | action=click label=%s", label)

            current_snapshot = ""  # 클릭 후 스냅샷 무효화 (성공/실패 모두)
            i += 1
            continue

        # type: 연속된 것들을 배치로 한 번에 처리 (같은 폼 내에서는 DOM 안 바뀜)
        if atype == "type":
            batch = []
            j = i
            while j < len(parsed) and parsed[j]["action_type"] == "type":
                batch.append(parsed[j])
                j += 1

            if not current_snapshot:
                current_snapshot = await _take_snapshot(session)

            logger.info("[Playwright MCP] type 배치=%d개", len(batch))
            refs = await asyncio.to_thread(_ask_llm_refs, current_snapshot, batch)

            # 모든 ref가 동일하면 (폼이 안 열렸거나 LLM 오류) 각각 개별 처리
            unique_refs = set(refs.values())
            if len(batch) > 1 and len(unique_refs) == 1:
                logger.warning("[Playwright MCP] type 배치: 모든 ref 동일(%s) → 개별 처리", list(unique_refs)[0])
                refs = {}
                for idx, act in enumerate(batch):
                    r_map = await asyncio.to_thread(_ask_llm_refs, current_snapshot, [act])
                    if r_map.get(0):
                        refs[idx] = r_map[0]

            for idx, act in enumerate(batch):
                ref = refs.get(idx, "")
                label = act.get("label") or act.get("description") or ""
                text = act.get("value") or ""

                if not ref:
                    logger.warning("[Playwright MCP] ref 없음, 스킵 | action=type label=%s", label)
                    continue

                logger.info("🗺  [TC매핑] type → browser_type | label=%s | text=%s | ref=%s", label, text, ref)
                _mcp_log("browser_type", label=label, ref=ref)
                r = await session.call_tool("browser_type", {"element": label, "ref": ref, "text": text})
                if r.isError:
                    logger.warning("[Playwright MCP] type 실패: %s", _tool_text(r))
                await asyncio.sleep(0.3)

            # 타입 배치 후 다음이 navigate → Enter로 폼 제출
            last_type_ref = ""
            for ridx in range(len(batch) - 1, -1, -1):
                if batch[ridx]["action_type"] == "type":
                    last_type_ref = refs.get(ridx, "")
                    break
            if last_type_ref and j < len(parsed) and parsed[j]["action_type"] == "navigate":
                logger.info("🗺  [TC매핑] submit → browser_press_key | key=Enter | ref=%s", last_type_ref)
                _mcp_log("browser_press_key", key="Enter", ref=last_type_ref)
                try:
                    r = await session.call_tool("browser_press_key", {"element": "", "ref": last_type_ref, "key": "Enter"})
                    if r.isError:
                        logger.warning("[Playwright MCP] Enter 키 실패: %s", _tool_text(r))
                    else:
                        await asyncio.sleep(1.5)
                except Exception as e:
                    logger.warning("[Playwright MCP] Enter 키 예외: %s", e)

            # type 후 스냅샷 유지 (같은 폼 내 다른 요소 접근 가능)
            i = j
            continue

        i += 1

    if close_after:
        await session.call_tool("browser_close", {})
        logger.info("[Playwright MCP] browser_close 완료")
    else:
        logger.info("[Playwright MCP] close_browser=false → 브라우저 유지")

    result["ok"] = True
    result["message"] = f"자동화 완료 (총 {len(parsed)}개 액션)"
    return result


# ---------------------------------------------------------------------------
# 메인 진입점
# ---------------------------------------------------------------------------
async def _playwright_mcp_flow(
    url: str,
    actions: list[dict],
) -> dict[str, Any]:
    cmd, _ = _playwright_args()
    if not cmd:
        return {"ok": False, "error": "MCP_PLAYWRIGHT_CMD 미설정", "url": url}

    try:
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
    except ImportError:
        return {"ok": False, "error": "pip install mcp", "url": url}

    close_after = _should_close_browser()

    if not close_after:
        session = await _get_or_create_persistent_session()
        return await _replay_flow(session, url, actions, close_after=False)
    else:
        _, args_list = _playwright_args()
        async with stdio_client(
            StdioServerParameters(command=cmd, args=args_list, env=None)
        ) as (r, w):
            from mcp import ClientSession
            async with ClientSession(r, w) as session:
                await session.initialize()
                return await _replay_flow(session, url, actions, close_after=True)


# ---------------------------------------------------------------------------
# 동기 래퍼
# ---------------------------------------------------------------------------
_PLAYWRIGHT_LOOP: asyncio.AbstractEventLoop | None = None
_PLAYWRIGHT_LOOP_THREAD: threading.Thread | None = None


def _get_playwright_loop() -> asyncio.AbstractEventLoop:
    global _PLAYWRIGHT_LOOP, _PLAYWRIGHT_LOOP_THREAD
    if _PLAYWRIGHT_LOOP is not None:
        return _PLAYWRIGHT_LOOP
    _PLAYWRIGHT_LOOP = asyncio.new_event_loop()
    _PLAYWRIGHT_LOOP_THREAD = threading.Thread(target=_PLAYWRIGHT_LOOP.run_forever, daemon=True)
    _PLAYWRIGHT_LOOP_THREAD.start()
    return _PLAYWRIGHT_LOOP


def run_playwright_mcp_login_sync(
    url: str,
    user_id: str | None,
    password: str | None,
    detect_fn: Any,
    wait_after_ms: int = 3000,
    actions: list[dict] | None = None,
) -> dict[str, Any]:
    loop = _get_playwright_loop()
    coro = _playwright_mcp_flow(url, actions or [])
    fut = asyncio.run_coroutine_threadsafe(coro, loop)
    try:
        return fut.result(timeout=300)
    except Exception as e:
        logger.exception("[Playwright MCP] 실행 실패: %s", e)
        return {"ok": False, "error": str(e), "url": url}
