"""エンジン関連のAPIルータ(一覧・状態・話者・アクセント・導入/削除・ロード)。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, WebSocket
from pydantic import BaseModel
from starlette.websockets import WebSocketDisconnect, WebSocketState

from ..domain.engine import EngineInfo, EngineStatus
from ..domain.voice import Voice
from ..registry import registry
from ..service import engine_service

router = APIRouter(prefix="/engines", tags=["engines"])


class AccentQueryRequest(BaseModel):
    """アクセント編集用クエリの取得リクエスト。"""

    text: str
    voice_id: str
    is_kana: bool = False  # 真のとき text を AquesTalk 風カナ記法として解釈する


@router.get("", response_model=list[EngineInfo])
async def list_engines() -> list[EngineInfo]:
    """全エンジンの静的記述子を返す。"""
    return registry.list_infos()


@router.get("/active")
async def get_active_engine() -> dict[str, str | None]:
    """現在『起動中』のエンジンID(常に高々1つ)。無ければ null。

    ホーム画面のランチャと、起動中エンジン以外の画面ロックに用いる単一の真実源。
    注: ``/{engine_id}`` より前に定義し、``active`` がエンジンID扱いで捕捉されないようにする。
    """
    return {"active_id": engine_service.active_engine_id()}


@router.post("/deactivate")
async def deactivate_engine() -> dict[str, bool]:
    """現在起動中のエンジンを停止してアイドルに戻す。"""
    # 生成中の停止は推論中の GPU エンジンを退避して生成を壊すため弾く(load/unload と HTTP 409 で統一)。
    if engine_service.is_generating():
        raise HTTPException(
            status_code=409, detail="現在、音声生成を実行中です。完了までお待ちください。"
        )
    await engine_service.deactivate()
    return {"ok": True}


@router.get("/{engine_id}", response_model=EngineInfo)
async def get_engine(engine_id: str) -> EngineInfo:
    """指定エンジンの記述子を返す。"""
    try:
        return registry.get_manifest(engine_id).info
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/{engine_id}/status", response_model=EngineStatus)
async def get_status(engine_id: str) -> EngineStatus:
    """エンジンのインストール/実行状態を返す。"""
    try:
        return await engine_service.status(engine_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/{engine_id}/voices", response_model=list[Voice])
async def get_voices(engine_id: str) -> list[Voice]:
    """エンジンの内蔵話者一覧を返す。"""
    try:
        return await engine_service.list_voices(engine_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except NotImplementedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/{engine_id}/accent-query")
async def get_accent_query(engine_id: str, body: AccentQueryRequest) -> dict[str, Any]:
    """アクセント編集用のエンジン固有クエリ(VOICEVOXのaudio_query等)を返す。"""
    try:
        query = await engine_service.accent_query(
            engine_id, body.text, body.voice_id, body.is_kana
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except NotImplementedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if query is None:
        raise HTTPException(
            status_code=409, detail="このエンジンはアクセント編集に対応していません。"
        )
    return query


@router.get("/{engine_id}/morphable-targets")
async def get_morphable_targets(engine_id: str, voice_id: str) -> dict[str, list[str] | None]:
    """2話者モーフィングでブレンド可能な話者ID一覧を返す。

    ``targets`` が ``null`` のときは非対応または判定不能(フロントはフィルタせず全候補を出す)。
    リスト(空含む)のときはブレンド先候補をその集合に限定する(不可ペアの選択=生成時400を防ぐ)。
    """
    try:
        targets = await engine_service.morphable_targets(engine_id, voice_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"targets": targets}


@router.post("/{engine_id}/activate")
async def activate_engine(engine_id: str) -> dict[str, bool]:
    """『常に1エンジン』の原則で対象を起動し、他を全停止する(起動確認まで待つ)。

    ホーム画面のランチャから呼ぶ。GPU不足(ZONOS2 等)や未導入は EngineError(400)/関連例外になる。
    """
    # 生成中の起動/切替は推論中の GPU エンジンを退避して生成を壊すため弾く(load/unload と HTTP 409 で統一)。
    if engine_service.is_generating():
        raise HTTPException(
            status_code=409, detail="現在、音声生成を実行中です。完了までお待ちください。"
        )
    try:
        await engine_service.activate(engine_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except NotImplementedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"ok": True}


@router.post("/{engine_id}/load")
async def load_engine(engine_id: str) -> dict[str, bool]:
    """エンジンをロードする。"""
    # 生成中の外部ロード要求は、退避(eviction)で推論中の GPU エンジンを巻き込み生成を壊しうる。
    # synthesize/activate と同じ _generation_lock の不変条件を、この外部起動口でも守る(409で弾く)。
    # ※synthesize 内部の load() は本ハンドラを経由しないため自己拒否しない。
    if engine_service.is_generating():
        raise HTTPException(
            status_code=409, detail="現在、音声生成を実行中です。完了までお待ちください。"
        )
    try:
        await engine_service.load(engine_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except NotImplementedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"ok": True}


@router.post("/{engine_id}/unload")
async def unload_engine(engine_id: str) -> dict[str, bool]:
    """エンジンをアンロードする。"""
    # 生成中のアンロードは推論中の GPU エンジンを停止して生成を壊すため弾く(load と同じ不変条件)。
    if engine_service.is_generating():
        raise HTTPException(
            status_code=409, detail="現在、音声生成を実行中です。完了までお待ちください。"
        )
    try:
        await engine_service.unload(engine_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except NotImplementedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"ok": True}


@router.delete("/{engine_id}")
async def uninstall_engine(engine_id: str) -> dict[str, bool]:
    """エンジンをアンインストールする。"""
    # 生成中のアンインストールは adapter.unload()/mark_unloaded() で推論中の GPU エンジンを退避し
    # 生成を壊すため弾く(load/unload/activate/deactivate と同じ _generation_lock の不変条件・HTTP 409)。
    if engine_service.is_generating():
        raise HTTPException(
            status_code=409, detail="現在、音声生成を実行中です。完了までお待ちください。"
        )
    try:
        await engine_service.uninstall(engine_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except NotImplementedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"ok": True}


@router.websocket("/{engine_id}/install")
async def install_engine(websocket: WebSocket, engine_id: str) -> None:
    """エンジンのインストールを実行し、進捗をWebSocketで配信する。

    注: 重い subprocess 段階(git clone / uv sync 等)は progress 送出間隔が空くため、その間に
    クライアントが切断しても検知できず、インストールは背景で最後まで継続する(キャンセルはしない)。
    ただし service.install は _mutate_lock で同一エンジンの二重実行を直列化し、当該段階の完了時に
    自然終了するため孤児作業が無限に居座ることはない(再度開くと完了までロック待ちになるのみ)。
    """
    await websocket.accept()

    async def progress(fraction: float, message: str) -> None:
        await websocket.send_json(
            {"type": "progress", "fraction": fraction, "message": message}
        )

    try:
        await engine_service.install(engine_id, progress)
        if websocket.application_state == WebSocketState.CONNECTED:
            await websocket.send_json({"type": "done"})
    except WebSocketDisconnect:
        # クライアントが切断した。通知先が無いので静かに終了する(以降の send/close を試みない)。
        return
    except Exception as exc:  # 進捗配信のため、ここでは広めに捕捉してUIへ通知する。
        # 切断済みソケットへの送信は二次例外(元エラーを隠す)になるため、接続中のみ送る。
        if websocket.application_state == WebSocketState.CONNECTED:
            try:
                await websocket.send_json({"type": "error", "message": str(exc)})
            except (WebSocketDisconnect, RuntimeError):
                pass
    finally:
        if websocket.application_state == WebSocketState.CONNECTED:
            try:
                await websocket.close()
            except (WebSocketDisconnect, RuntimeError):
                pass
