"""バッチ/プロジェクト合成のAPIルータ(小説朗読・マルチ話者タイムライン)。"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException

from ..domain.synthesis import BatchRequest, BatchResult
from ..service import engine_service

router = APIRouter(tags=["batch"])


@router.post("/synthesize-batch", response_model=BatchResult)
async def synthesize_batch(request: BatchRequest) -> BatchResult:
    """複数セグメントを生成・連結し、連結音声とSRT字幕を返す。"""
    try:
        return await engine_service.synthesize_batch(request)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except NotImplementedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
