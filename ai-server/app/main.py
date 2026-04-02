"""FastAPI 서버 - 웹 자동화 (Playwright MCP + LLM)"""

import asyncio
import logging
import sys

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from dotenv import load_dotenv
load_dotenv()

from fastapi import FastAPI
from app.schema.dto import AutomationRequest
from app.client.playwright_mcp_client import run_playwright_mcp_login_sync
from app.client.playwright_agent_client import run_playwright_agent_sync

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    stream=sys.stdout,
)
logger = logging.getLogger(__name__)

app = FastAPI(title="Web Automation Server")


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/playwright/snapshot")
async def playwright_snapshot():
    """현재 열린 브라우저 페이지 스냅샷 반환 (디버깅용)."""
    import os
    if not os.environ.get("MCP_PLAYWRIGHT_CMD", "").strip():
        return {"ok": False, "error": "MCP_PLAYWRIGHT_CMD 미설정"}
    from app.client.playwright_mcp_client import _get_or_create_persistent_session, _tool_text

    async def _snap():
        session = await _get_or_create_persistent_session()
        r = await session.call_tool("browser_snapshot", {})
        return {"ok": not r.isError, "snapshot": _tool_text(r)}

    return await _snap()


@app.post("/login/agent")
async def login_agent(req: AutomationRequest):
    """LLM 에이전트 기반 브라우저 자동화 (gpt-4.1 + Playwright MCP 툴 직접 호출)."""
    import concurrent.futures
    loop = asyncio.get_event_loop()
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=2)
    return await loop.run_in_executor(
        executor,
        run_playwright_agent_sync,
        req.url,
        req.actions,
    )


@app.post("/login/playwright")
async def login_playwright(req: AutomationRequest):
    """JSON 기록 기반 브라우저 자동화 실행."""
    from app.client.playwright_mcp_client import close_persistent_session, _get_playwright_loop
    import concurrent.futures

    # 매 요청마다 이전 세션 초기화 (로그인 상태 제거)
    pl_loop = _get_playwright_loop()
    await asyncio.wrap_future(
        asyncio.run_coroutine_threadsafe(close_persistent_session(), pl_loop)
    )

    loop = asyncio.get_event_loop()
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=2)
    return await loop.run_in_executor(
        executor,
        run_playwright_mcp_login_sync,
        req.url,
        req.user_id,
        req.password,
        None,
        3000,
        req.actions,
    )
