"""
Playwright MCP 에이전트 클라이언트 (gpt-4.1 기반).

기존 playwright_mcp_client.py 방식과의 차이:
  - 기존: Python 코드가 툴 순서를 하드코딩 (snapshot→LLM→click)
  - 이 파일: LLM이 직접 Playwright MCP 툴을 선택/호출 (ReAct 에이전트 패턴)

env: AGENT_API_KEY, AGENT_BASE_URL, AGENT_MODEL
     MCP_PLAYWRIGHT_CMD, MCP_PLAYWRIGHT_ARGS
"""

import asyncio
import json
import logging
import os
import threading
from typing import Any

import httpx

logger = logging.getLogger(__name__)

_TOOL_RESULT_MAX_CHARS = 30000  # 툴 결과 최대 크기 (gpt-4.1 128k context 기준)


# ---------------------------------------------------------------------------
# 환경변수
# ---------------------------------------------------------------------------
def _env(key: str, default: str = "") -> str:
    return os.environ.get(key, default).strip()


def _agent_config() -> tuple[str, str, str]:
    """(api_key, base_url, model) 반환."""
    api_key = _env("AGENT_API_KEY") or _env("LLM_API_KEY")
    base_url = _env("AGENT_BASE_URL") or "https://api.openai.com/v1/chat/completions"
    model = _env("AGENT_MODEL") or "gpt-4.1"
    return api_key, base_url, model


def _playwright_args() -> tuple[str, list[str]]:
    cmd = _env("MCP_PLAYWRIGHT_CMD", "npx")
    args_str = _env("MCP_PLAYWRIGHT_ARGS", "-y,@playwright/mcp@latest")
    args_list = [a.strip() for a in args_str.split(",") if a.strip()]
    return cmd, args_list or ["-y", "@playwright/mcp@latest"]


# ---------------------------------------------------------------------------
# OpenAI API (function calling)
# ---------------------------------------------------------------------------
def _openai_chat(
    messages: list,
    tools: list,
    model: str,
    api_key: str,
    base_url: str,
) -> dict:
    """OpenAI chat completions with tool calling."""
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "tools": tools,
        "tool_choice": "auto",
        "max_tokens": 4096,
    }
    with httpx.Client(timeout=120.0, verify=False) as client:
        resp = client.post(
            base_url,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json=payload,
        )
    resp.raise_for_status()
    return resp.json()


# ---------------------------------------------------------------------------
# MCP 툴 → OpenAI function calling 형식 변환
# ---------------------------------------------------------------------------
def _mcp_tools_to_openai(mcp_tools: list) -> list:
    """MCP tool list를 OpenAI tools 형식으로 변환."""
    result = []
    for tool in mcp_tools:
        schema = dict(tool.inputSchema or {"type": "object", "properties": {}})
        result.append({
            "type": "function",
            "function": {
                "name": tool.name,
                "description": tool.description or tool.name,
                "parameters": schema,
            },
        })
    return result


# ---------------------------------------------------------------------------
# 에이전트 메인 루프
# ---------------------------------------------------------------------------
async def _agent_flow(
    session: Any,
    url: str,
    actions: list[dict],
) -> dict[str, Any]:
    api_key, base_url, model = _agent_config()
    if not api_key:
        return {"ok": False, "error": "AGENT_API_KEY 미설정"}

    # MCP 툴 목록 가져오기
    tools_result = await session.list_tools()
    mcp_tools = tools_result.tools
    openai_tools = _mcp_tools_to_openai(mcp_tools)
    logger.info("[Agent] MCP 툴 %d개: %s", len(mcp_tools), [t.name for t in mcp_tools])

    # request 타입 액션 제외 (API 호출은 브라우저가 자동 처리)
    filtered = [a for a in actions if a.get("action_type") != "request"]
    actions_text = json.dumps(filtered, ensure_ascii=False, indent=2)

    system_prompt = (
        "You are a browser automation agent. "
        "Replay recorded user actions on a website using the provided browser tools.\n\n"
        "Rules:\n"
        "1. Start by navigating to the target URL\n"
        "2. Take a snapshot to see the current page state before each interaction\n"
        "3. Follow the action list in order (action_sequence field)\n"
        "4. For 'click' actions: find the element by label/description in the snapshot and click it\n"
        "5. For 'type' actions: find the input field and type the value\n"
        "6. For 'navigate' actions: use browser_navigate with the http_url\n"
        "7. When ALL actions are completed, respond with text only: DONE\n"
        "8. If a click fails, take a new snapshot and retry once\n"
        "9. Do not explain your steps. Just call tools and act."
    )

    user_message = (
        f"Target URL: {url}\n\n"
        f"Actions to replay:\n{actions_text}"
    )

    messages: list[dict] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_message},
    ]

    max_iterations = 80
    for iteration in range(max_iterations):
        logger.info("[Agent] 반복 %d/%d | messages=%d개", iteration + 1, max_iterations, len(messages))

        # LLM 호출
        response = await asyncio.to_thread(
            _openai_chat, messages, openai_tools, model, api_key, base_url
        )

        choice = response["choices"][0]
        msg = choice["message"]
        finish_reason = choice.get("finish_reason", "")
        tool_calls = msg.get("tool_calls") or []

        # assistant 메시지 기록
        messages.append(msg)

        # 툴 호출 없음 = LLM이 완료 판단
        if finish_reason == "stop" or not tool_calls:
            content = (msg.get("content") or "").strip()
            logger.info("[Agent] 완료 | %s", content)
            return {"ok": True, "message": content or "자동화 완료"}

        # 툴 호출 실행
        for tc in tool_calls:
            fn = tc["function"]
            tool_name = fn["name"]
            try:
                tool_args = json.loads(fn.get("arguments") or "{}")
            except Exception:
                tool_args = {}

            logger.info("[Agent] 🎭 %s | %s", tool_name, tool_args)

            try:
                result = await session.call_tool(tool_name, tool_args)
                parts = []
                if result.content:
                    for part in result.content:
                        parts.append(getattr(part, "text", None) or str(part))
                tool_text = "\n".join(parts)
                if result.isError:
                    tool_text = f"ERROR: {tool_text}"
            except Exception as e:
                tool_text = f"ERROR: {e}"

            # 긴 결과(스냅샷 등) 잘라내기
            if len(tool_text) > _TOOL_RESULT_MAX_CHARS:
                tool_text = tool_text[:_TOOL_RESULT_MAX_CHARS] + "\n...(truncated)"

            logger.info("[Agent] 결과 %d chars | %.100s", len(tool_text), tool_text)

            messages.append({
                "role": "tool",
                "tool_call_id": tc["id"],
                "content": tool_text,
            })

    return {"ok": False, "error": f"최대 반복({max_iterations}) 초과"}


# ---------------------------------------------------------------------------
# 메인 진입점 (매 요청마다 새 MCP 세션)
# ---------------------------------------------------------------------------
async def _playwright_agent_mcp_flow(
    url: str,
    actions: list[dict],
) -> dict[str, Any]:
    cmd, args_list = _playwright_args()
    if not cmd:
        return {"ok": False, "error": "MCP_PLAYWRIGHT_CMD 미설정"}

    try:
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
    except ImportError:
        return {"ok": False, "error": "pip install mcp"}

    async with stdio_client(
        StdioServerParameters(command=cmd, args=args_list, env=None)
    ) as (r, w):
        from mcp import ClientSession
        async with ClientSession(r, w) as session:
            await session.initialize()
            return await _agent_flow(session, url, actions)


# ---------------------------------------------------------------------------
# 동기 래퍼 (FastAPI threadpool에서 호출)
# ---------------------------------------------------------------------------
_AGENT_LOOP: asyncio.AbstractEventLoop | None = None
_AGENT_LOOP_THREAD: threading.Thread | None = None


def _get_agent_loop() -> asyncio.AbstractEventLoop:
    global _AGENT_LOOP, _AGENT_LOOP_THREAD
    if _AGENT_LOOP is not None:
        return _AGENT_LOOP
    _AGENT_LOOP = asyncio.new_event_loop()
    _AGENT_LOOP_THREAD = threading.Thread(target=_AGENT_LOOP.run_forever, daemon=True)
    _AGENT_LOOP_THREAD.start()
    return _AGENT_LOOP


def run_playwright_agent_sync(
    url: str,
    actions: list[dict] | None = None,
) -> dict[str, Any]:
    loop = _get_agent_loop()
    coro = _playwright_agent_mcp_flow(url, actions or [])
    fut = asyncio.run_coroutine_threadsafe(coro, loop)
    try:
        return fut.result(timeout=600)
    except Exception as e:
        logger.exception("[Agent] 실행 실패: %s", e)
        return {"ok": False, "error": str(e), "url": url}
