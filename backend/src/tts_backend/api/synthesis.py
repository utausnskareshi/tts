"""音声合成のAPIルータ。"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException

from ..domain.synthesis import SynthesisRequest, SynthesisResult
from ..service import engine_service

router = APIRouter(tags=["synthesis"])


@router.post("/synthesize", response_model=SynthesisResult)
async def synthesize(request: SynthesisRequest) -> SynthesisResult:
    """音声を合成し、ライブラリに保存して結果を返す。"""
    try:
        return await engine_service.synthesize(request)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except NotImplementedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
