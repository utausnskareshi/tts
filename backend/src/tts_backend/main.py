"""FastAPI アプリのエントリポイント。

デスクトップシェル(Tauri)から起動され、ローカルホスト上でフロントエンド(React)
からのAPIリクエストを受け付ける。
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from .api import (
    batch,
    dictionary,
    editor,
    engines,
    library,
    narrate,
    synthesis,
    system,
    uploads,
    voicelib,
    voicevox,
)
from .config import get_settings
from .errors import EngineError
from .registry import registry

logger = logging.getLogger("tts_backend")

APP_VERSION = "1.0.0"

# デスクトップシェル(Tauri)および Vite 開発サーバの許可オリジン。
# CORSMiddleware と、未処理例外(500)ハンドラの双方で使う(後者が CORS ヘッダを
# 自前付与するため、両者で同一の許可集合を参照する必要がある)。
ALLOWED_ORIGINS = (
    "http://localhost:1420",  # Vite 開発サーバ
    "http://127.0.0.1:1420",
    "tauri://localhost",  # Tauri 本番(macOS/Linux)
    "http://tauri.localhost",  # Tauri 本番(Windows の WebView オリジン)
)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """アプリのライフサイクル管理。

    起動時にデータディレクトリを準備し、エンジンマニフェストの読み込みと
    実装済みアダプタの登録を行う。
    """
    settings = get_settings()
    settings.ensure_dirs()
    logger.info("データディレクトリを初期化しました: %s", settings.data_dir)
    registry.load_manifests()
    logger.info("エンジンマニフェストを読み込みました: %d 件", len(registry.list_infos()))
    _register_adapters()
    yield
    # 終了時: 生成済みアダプタの常駐ワーカー(GPU/WSL)とログハンドルを解放する。
    for adapter in registry.loaded_adapters():
        try:
            await adapter.unload()
        except Exception:  # noqa: BLE001
            logger.exception("アダプタ %s の終了処理に失敗しました", adapter.engine_id)
    # 本アプリが起動した VOICEVOX エンジンも停止する(子プロセスのためツリー停止で確実に片付ける)。
    try:
        from .voicevox_setup import voicevox_process

        voicevox_process.stop()
    except Exception:  # noqa: BLE001
        logger.exception("VOICEVOX エンジンの停止に失敗しました")


def _register_adapters() -> None:
    """実装済みのエンジンアダプタをレジストリに登録する。

    各アダプタは循環import回避のため、この関数内で遅延importする。
    """
    # VOICEVOX(接続方式: アプリが起動・停止を管理する単体エンジン)。
    from .adapters.http_engines import VoicevoxAdapter

    registry.register_adapter(
        "voicevox", lambda info, install: VoicevoxAdapter(info, install)
    )

    # Irodori-TTS / VoxCPM2(独立uv環境の常駐ワーカー)。
    from .adapters.py_worker import IrodoriAdapter, VoxCPM2Adapter

    registry.register_adapter(
        "irodori", lambda info, install: IrodoriAdapter(info, install)
    )
    registry.register_adapter(
        "voxcpm2", lambda info, install: VoxCPM2Adapter(info, install)
    )

    # ZONOS2(WSL2 上の Zonos2 内蔵サーバ)。
    from .adapters.wsl_zonos import WslZonosAdapter

    registry.register_adapter(
        "zonos2", lambda info, install: WslZonosAdapter(info, install)
    )


app = FastAPI(title="TTS Voice Studio Backend", version=APP_VERSION, lifespan=lifespan)


@app.exception_handler(EngineError)
async def _engine_error_handler(request: Request, exc: EngineError) -> JSONResponse:
    """エンジンの想定内エラーを HTTP 400 + メッセージとして返す。"""
    return JSONResponse(status_code=400, content={"detail": str(exc)})


def _cors_headers_for(request: Request) -> dict[str, str]:
    """リクエストの Origin が許可集合に含まれるとき、付与すべき CORS ヘッダを返す。

    CORSMiddleware は許可オリジンに ``Access-Control-Allow-Origin`` を付けるが、それは
    リクエストが正常に CORS ミドルウェアを通過して応答が返る経路のみ。未処理例外は最外周の
    ServerErrorMiddleware が CORS ミドルウェアの外側で 500 応答を生成するため、ヘッダが付かない。
    """
    origin = request.headers.get("origin")
    if origin and origin in ALLOWED_ORIGINS:
        return {
            "Access-Control-Allow-Origin": origin,
            "Access-Control-Allow-Credentials": "true",
            "Vary": "Origin",
        }
    return {}


@app.exception_handler(Exception)
async def _unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
    """未処理例外を 500 + 日本語メッセージで返す(CORS ヘッダ付き)。

    本ハンドラが無いと、未処理例外時の 500 応答は CORS ヘッダを欠き、Tauri の WebView が
    クロスオリジン応答をブロックする。すると fetch が throw し、フロントは実際の 500(原因あり)
    を『バックエンドに接続できません』と誤表示してしまう(原因不明の到達不能に化ける)。ここで
    CORS ヘッダ付きの 500 を返すことで、フロントに『APIエラー 500: 原因』を正しく表示させ、
    かつ全文スタックトレースを backend.log に記録する(エラーを握りつぶさず意味を残す)。
    """
    logger.exception("未処理の例外: %s %s", request.method, request.url.path)
    return JSONResponse(
        status_code=500,
        content={"detail": f"サーバ内部エラー: {type(exc).__name__}: {exc}"},
        headers=_cors_headers_for(request),
    )


# デスクトップシェルおよびVite開発サーバからのアクセスのみを許可する。
app.add_middleware(
    CORSMiddleware,
    allow_origins=list(ALLOWED_ORIGINS),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class HealthResponse(BaseModel):
    """ヘルスチェックの応答スキーマ。"""

    status: str
    version: str


@app.get("/health", response_model=HealthResponse)
async def health() -> HealthResponse:
    """バックエンドの稼働確認用エンドポイント。"""
    return HealthResponse(status="ok", version=APP_VERSION)


# 各APIルータを登録する。
app.include_router(engines.router)
app.include_router(synthesis.router)
app.include_router(library.router)
app.include_router(system.router)
app.include_router(uploads.router)
app.include_router(dictionary.router)
app.include_router(voicelib.router)
app.include_router(batch.router)
app.include_router(narrate.router)
app.include_router(editor.router)
app.include_router(voicevox.router)


def main() -> None:
    """uvicorn を起動するエントリポイント関数。"""
    import asyncio
    import sys

    import uvicorn

    # Windows では asyncio のサブプロセス(uv sync / ffmpeg 等)に
    # ProactorEventLoop が必要なため、明示的に設定する。
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

    settings = get_settings()
    uvicorn.run(
        "tts_backend.main:app",
        host=settings.host,
        port=settings.port,
        log_level="info",
    )


if __name__ == "__main__":
    main()
