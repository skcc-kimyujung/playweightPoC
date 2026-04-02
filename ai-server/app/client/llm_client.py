"""OpenRouter API 호출 (LLM). 환경변수: LLM_API_KEY, LLM_BASE_URL, LLM_MODEL."""

import logging
import os
import time
from typing import Any

import httpx

logger = logging.getLogger(__name__)

_LLM_CALL_COUNT = 0


def _env(key: str, default: str = "") -> str:
    return os.environ.get(key, default).strip()


class LlmClient:
    """OpenRouter 호환 chat/completions API."""

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
    ):
        self._api_key = (api_key or _env("LLM_API_KEY")) or ""
        self._base_url = (base_url or _env("LLM_BASE_URL")) or "https://openrouter.ai/api/v1/chat/completions"
        self._model = (model or _env("LLM_MODEL")) or "qwen/qwen3-coder-next"

    def complete(self, prompt: str, max_tokens: int = 300, timeout: float = 120.0) -> str:
        """한 번의 사용자 메시지로 완성 요청. 응답 텍스트만 반환."""
        if not self._api_key:
            logger.warning("LLM 호출 스킵: LLM_API_KEY 미설정")
            return ""

        global _LLM_CALL_COUNT
        _LLM_CALL_COUNT += 1
        call_no = _LLM_CALL_COUNT

        started = time.perf_counter()
        logger.info(
            "🤖 [LLM #%d] 호출 시작 | model=%s | prompt_len=%d | max_tokens=%d",
            call_no,
            self._model,
            len(prompt),
            max_tokens,
        )

        try:
            payload: dict[str, Any] = {
                "model": self._model,
                "messages": [{"role": "user", "content": prompt}],
                "max_tokens": max_tokens,
            }
            with httpx.Client(timeout=timeout, verify=False) as client:
                resp = client.post(
                    self._base_url,
                    headers={
                        "Authorization": f"Bearer {self._api_key}",
                        "Content-Type": "application/json",
                    },
                    json=payload,
                )
            resp.raise_for_status()
            data = resp.json()
            text = ""
            for choice in data.get("choices") or []:
                msg = choice.get("message") or {}
                if isinstance(msg, dict):
                    # content 우선, 없으면 reasoning_content (thinking 모델 대응)
                    content = msg.get("content") or msg.get("reasoning_content") or ""
                    text += content
                elif isinstance(choice.get("text"), str):
                    text += choice["text"]
            if not text:
                logger.warning("[LLM] 응답 content 비어있음. raw=%s", data)
            elapsed = time.perf_counter() - started
            logger.info(
                "🤖 [LLM #%d] 호출 완료 | elapsed=%.2fs | response_len=%d",
                call_no,
                elapsed,
                len(text),
            )
            return text
        except Exception as e:
            elapsed = time.perf_counter() - started
            logger.exception("🤖 [LLM #%d] 호출 실패 | elapsed=%.2fs | error=%s", call_no, elapsed, e)
            raise
