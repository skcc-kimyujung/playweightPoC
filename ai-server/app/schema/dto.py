"""Request/Response DTOs."""

from typing import Any
from pydantic import BaseModel, Field


class AutomationRequest(BaseModel):
    url: str = Field(description="자동화 시작 페이지 URL")
    user_id: str | None = Field(default=None)
    password: str | None = Field(default=None)
    actions: list[dict] | None = Field(default=None, description="전체 액션 목록 (JSON 기록)")


class AutomationResponse(BaseModel):
    ok: bool
    url: str
    message: str = ""
    final_url: str = ""
    error: str | None = None
    detail: dict[str, Any] | None = None
