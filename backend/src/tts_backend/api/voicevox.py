"""VOICEVOX ENGINE(単体)の自動セットアップ・起動制御 API。

ダウンロード/展開/起動/停止/削除と、UI がポーリングする状態取得を提供する。
ダウンロードは長時間(~1.8-2.4GB)のためバックグラウンドタスクで実行し、
進捗は ``voicevox_setup.setup_state`` を ``GET /voicevox/status`` で返す。
"""

from __future__ import annotations

import asyncio
import logging

import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from .. import voicevox_setup
from ..errors import EngineError

router = APIRouter(prefix="/voicevox", tags=["voicevox"])
logger = logging.getLogger("tts_backend")

# バックグラウンドのセットアップタスク参照(GC 防止 + 後始末)。
# 単一参照だと、ほぼ同時の2要求が is_installing() を共に通過した場合に後発タスクが先発を
# 上書きして先発が GC 対象になり得るため、集合で保持し done コールバックで discard する。
_setup_tasks: set[asyncio.Task[None]] = set()


class InstallInput(BaseModel):
    """セットアップ要求。variant = "cpu" | "gpu"。"""

    variant: str


class VariantInfo(BaseModel):
    key: str
    label: str
    use_gpu: bool


class VoicevoxStatus(BaseModel):
    installed: bool  # run.exe が展開済みか
    installed_variant: str | None  # 導入済み版(cpu/gpu)
    running: bool  # 本アプリが起動したプロセスが生存しているか
    reachable: bool  # :50021 に到達できるか(外部起動含む)
    installing: bool  # セットアップ実行中か
    disk_bytes: int  # 占有容量
    phase: str  # idle|downloading|extracting|done|error
    progress: float  # 0.0-1.0
    message: str
    error: str | None
    variants: list[VariantInfo]


async def _reachable() -> bool:
    host, port, health = voicevox_setup._engine_host_port()
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(5.0, connect=2.0)) as client:
            resp = await client.get(f"http://{host}:{port}{health}")
            return resp.status_code < 500
    except httpx.HTTPError:
        return False


@router.get("/status", response_model=VoicevoxStatus)
async def get_status() -> VoicevoxStatus:
    """VOICEVOX エンジンの導入/起動/セットアップ状態を返す。"""
    s = voicevox_setup.setup_state
    return VoicevoxStatus(
        installed=voicevox_setup.is_installed(),
        installed_variant=voicevox_setup.installed_variant(),
        running=voicevox_setup.voicevox_process.is_running(),
        reachable=await _reachable(),
        installing=voicevox_setup.is_installing(),
        disk_bytes=voicevox_setup.disk_usage(),
        phase=s.phase,
        progress=s.progress,
        message=s.message,
        error=s.error,
        variants=[
            VariantInfo(key=v.key, label=v.label, use_gpu=v.use_gpu)
            for v in voicevox_setup.VARIANTS.values()
        ],
    )


@router.post("/install")
async def install(body: InstallInput) -> dict[str, bool]:
    """指定版のダウンロード・展開をバックグラウンドで開始する(起動はしない)。

    起動はホーム画面のランチャ(`POST /engines/voicevox/activate`)に一元化したため、ここでは
    自動起動しない(複数エンジンの同時起動を防ぐ『1エンジン運用』との整合を保つ)。
    """
    if body.variant not in voicevox_setup.VARIANTS:
        raise HTTPException(status_code=400, detail=f"不明な版です: {body.variant}")
    if voicevox_setup.is_installing():
        raise HTTPException(status_code=409, detail="VOICEVOX のセットアップが既に実行中です。")
    # 起動中の再インストールは、稼働中 run.exe がロックする engine ディレクトリの rmtree(展開前)に失敗し、
    # 旧版残骸と混在した壊れたツリーを生む。uninstall と同じく「engine_dir を触る前に停止済み」を不変条件と
    # し、起動中は明確に拒否する(正規UIからは到達しないが、localhost 直叩き等への多層防御)。
    if voicevox_setup.voicevox_process.is_running():
        raise HTTPException(
            status_code=409,
            detail="VOICEVOX が起動中は再インストールできません。先にホーム画面で停止してください。",
        )

    # 背景タスクが lock を取得して setup_state を更新するまで僅かに遅延があり、その間に UI が状態取得すると
    # 「前回失敗の error が残存」したまま観測され、フロントの進捗ポーリングが誤って停止しうる。ここで
    # (is_installing()==False を確認済み=タスク未走行で競合なし)同期的に初期化し、error を先にクリアする。
    voicevox_setup.setup_state.phase = "downloading"
    voicevox_setup.setup_state.progress = 0.0
    voicevox_setup.setup_state.message = "準備中…"
    voicevox_setup.setup_state.error = None

    async def _run() -> None:
        # ダウンロード+展開のみ行う(自動起動しない)。失敗は install 側で setup_state に記録される。
        try:
            await voicevox_setup.install(body.variant)
        except voicevox_setup.AlreadyInstallingError:
            # 並行2要求の後発タスク。先発タスクが進行中の setup_state を error で上書きしない
            # (set 化で二重要求が共存しうるため、二重起動検知だけは状態を一切触らず黙って終える)。
            return
        except Exception:  # noqa: BLE001
            logger.exception("VOICEVOX のダウンロード/展開に失敗しました")

    task = asyncio.create_task(_run())
    _setup_tasks.add(task)
    task.add_done_callback(_setup_tasks.discard)
    return {"ok": True}


@router.post("/start")
async def start() -> dict[str, bool]:
    """導入済みエンジンを起動する。"""
    # 既に :50021 に到達できる(外部公式アプリ/オーファン run.exe)場合は、ポート競合する
    # 二重 spawn を避ける(新プロセスは bind 失敗で即終了し原因が見えなくなるため)。
    if await _reachable():
        return {"ok": True}
    try:
        # find_run_exe の FS 走査・Popen を含む同期処理。イベントループ占有(全API固着)を避けるため
        # スレッドへ逃がす(system.py の確立済み標準に揃える)。thread 内の EngineError も伝播し 400 化される。
        await asyncio.to_thread(voicevox_setup.voicevox_process.start)
    except EngineError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True}


@router.post("/stop")
async def stop() -> dict[str, bool]:
    """本アプリが起動したエンジンを停止する。"""
    # taskkill 同期実行 + proc.wait(最大10秒)を含む。イベントループ占有を避けスレッドへ逃がす。
    await asyncio.to_thread(voicevox_setup.voicevox_process.stop)
    return {"ok": True}


@router.delete("")
async def uninstall() -> dict[str, bool]:
    """エンジンを停止し、展開済みファイルを削除する。"""
    if voicevox_setup.is_installing():
        raise HTTPException(status_code=409, detail="セットアップ実行中は削除できません。")
    # 停止(taskkill+wait)と削除(~1.8-2.4GB の rmtree)はいずれも長い同期処理。イベントループ占有で
    # 状態ポーリングを含む全APIが固着するのを避け、スレッドへ逃がす(system.py の確立済み標準に揃える)。
    await asyncio.to_thread(voicevox_setup.voicevox_process.stop)
    await asyncio.to_thread(voicevox_setup.remove)
    return {"ok": True}
