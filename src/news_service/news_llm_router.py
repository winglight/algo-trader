"""Routes for configuring and testing the news LLM workflow."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status

from .dependencies import (
    NewsLlmConfigStoreDependency,
    NewsLlmPayloadBuilderDependency,
    RepositoryDependency,
)
from .news_llm import (
    NewsLlmConfigResponse,
    NewsLlmConfigStore,
    NewsLlmConfigUpdateRequest,
    NewsLlmPayloadBuilder,
    NewsLlmPromptTestRequest,
    NewsLlmPromptTestResult,
)

router = APIRouter(prefix="/news-llm", tags=["News LLM"])


@router.get("/config", response_model=NewsLlmConfigResponse)
def get_llm_config(
    store: NewsLlmConfigStore = NewsLlmConfigStoreDependency,
) -> NewsLlmConfigResponse:
    config = store.get_config()
    return NewsLlmConfigResponse(config=config, updated_at=store.updated_at)


@router.put("/config", response_model=NewsLlmConfigResponse)
def update_llm_config(
    request: NewsLlmConfigUpdateRequest,
    store: NewsLlmConfigStore = NewsLlmConfigStoreDependency,
) -> NewsLlmConfigResponse:
    return store.save_config(request.config)


@router.post("/prompts/test", response_model=NewsLlmPromptTestResult)
async def test_prompt(
    request: NewsLlmPromptTestRequest,
    store: NewsLlmConfigStore = NewsLlmConfigStoreDependency,
    builder: NewsLlmPayloadBuilder = NewsLlmPayloadBuilderDependency,
    repository=RepositoryDependency,
) -> NewsLlmPromptTestResult:
    config = store.get_config()
    prompt_id = request.prompt_id or config.active_prompt_id
    if not prompt_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Prompt template is not configured",
        )
    prompt = next((entry for entry in config.prompts if entry.id == prompt_id), None)
    if prompt is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Prompt template not found",
        )

    symbol = None
    for entry in config.symbols:
        if entry.enabled and entry.symbol:
            symbol = entry.symbol.upper()
            break

    news_items = repository.list_news(symbol=symbol, limit=10)
    payload = await builder.build_payload(
        template=prompt,
        symbol=symbol,
        news_items=news_items,
        market_data_override=config.market_data,
        position_data=config.position_data,
        sample=request.sample,
    )

    message = "Prompt payload assembled."
    response_snippet = payload.prompt[:500] if payload.prompt else None
    return NewsLlmPromptTestResult(ok=True, message=message, response_snippet=response_snippet)


__all__ = ["router"]
