"""長文ナレーション(話者固定)のAPIルータ。

長文を行単位で生成・連結し、全区間を同一話者にする(参照音声クローン)。
処理本体は EngineService.narrate に集約し、ここは入出力と例外正規化のみを担う。
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException

from ..domain.synthesis import NarrateRequest, NarrateResult
from ..service import engine_service

router = APIRouter(tags=["narrate"])


@router.post("/narrate", response_model=NarrateResult)
async def narrate(request: NarrateRequest) -> NarrateResult:
    """長文を同一話者のまま行単位で生成・連結し、連結音声・SRT・使用seed・基準音声を返す。"""
    try:
        return await engine_service.narrate(request)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except NotImplementedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
