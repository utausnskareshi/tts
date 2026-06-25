"""システム情報(GPU/診断)のAPIルータ。"""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

from fastapi import APIRouter
from pydantic import BaseModel

from .. import voicevox_setup
from ..config import get_settings
from ..domain.engine import InstallState
from ..downloader import get_downloader
from ..envman import get_env_manager
from ..errors import EngineError
from ..registry import registry
from ..service import engine_service
from ..vram import GpuInfo, load_manager, query_gpu
from ..wsl import (
    WslPrereqReport,
    app_enabled_wsl2,
    check_prerequisites,
    clear_app_enabled_wsl2,
    disable_feature_elevated,
    distro_registered,
    feature_ready,
    install_feature_elevated,
)

router = APIRouter(prefix="/system", tags=["system"])


def _zonos2_distro_name() -> str:
    """ZONOS2 マニフェストの専用ディストロ名を取得する(既定: TTSVoiceStudio-Zonos2)。"""
    try:
        spec = registry.get_manifest("zonos2").install
        return getattr(spec, "distro_name", "TTSVoiceStudio-Zonos2") or "TTSVoiceStudio-Zonos2"
    except KeyError:
        return "TTSVoiceStudio-Zonos2"


class EngineDiskInfo(BaseModel):
    """エンジンごとのディスク使用状況とVRAM適合性。"""

    id: str
    name: str
    runtime: str
    installed: bool
    disk_bytes: int
    requires_gpu: bool = False
    approx_vram_mb: int | None = None
    # 推定VRAMがGPU総容量に収まるか(GPU/推定値が不明なら True=警告しない)。
    vram_fits: bool = True


class Diagnostics(BaseModel):
    """診断画面・初回ウィザード向けのシステム情報。"""

    gpu: GpuInfo | None
    ffmpeg_available: bool
    wsl_available: bool
    loaded_engine_ids: list[str]
    data_dir: str
    engines: list[EngineDiskInfo]


@router.get("/gpu", response_model=GpuInfo | None)
async def get_gpu() -> GpuInfo | None:
    """GPU の VRAM 状況を返す(非搭載時は null)。"""
    # query_gpu は pynvml の同期C-API(init/query/shutdown)集合体で数十〜数百ms要し得る。
    # 同ファイルの disk_usage と同様にスレッドへ逃がし、イベントループ阻害(進捗配信の固着)を防ぐ。
    return await asyncio.to_thread(query_gpu)


@router.get("/diagnostics", response_model=Diagnostics)
async def get_diagnostics() -> Diagnostics:
    """GPU・ffmpeg・WSL・各エンジンの導入状況をまとめて返す。"""
    settings = get_settings()
    downloader = get_downloader()
    envman = get_env_manager()
    # 同期NVML呼び出しはスレッドへ逃がす(disk_usage と同方針。イベントループ阻害を防ぐ)。
    gpu = await asyncio.to_thread(query_gpu)

    def _dir_size(root: Path) -> int:
        """ディレクトリ配下の総バイト数(存在しなければ0)。"""
        if not root.exists():
            return 0
        total = 0
        for path in root.rglob("*"):
            if path.is_file():
                try:
                    total += path.stat().st_size
                except OSError:
                    continue
        return total

    # disk_usage は rglob による全ファイル走査(py_worker venv は数万ファイル規模)で重く、
    # 同期実行するとイベントループを占有して合成/インストールの進捗配信を妨げる。別スレッドへ逃がす。
    # エンジン別に資産の置き場が異なるため(models_dir / engines_dir / VOICEVOX専用 / WSLのVHDX)、
    # 種別に応じて加算し、導入済みでも「0 B」と誤表示しないようにする。
    def _disk_for(engine_id: str) -> int:
        total = downloader.disk_usage(engine_id) + envman.disk_usage(engine_id)
        if engine_id == "voicevox":
            total += voicevox_setup.disk_usage()  # 自動DLした単体エンジン(data_dir/voicevox)
        if engine_id == "zonos2":
            total += _dir_size(settings.wsl_dir / "zonos2")  # 専用ディストロの ext4.vhdx
        return total

    # 導入済み判定は DownloadsPage/EnginePage と同一の真偽源(adapter.status())に揃える。
    # 旧 `envman.is_installed or disk>0` はマーカー未作成の中途状態や残骸でも True となり、
    # 「診断=導入済み / DL管理=未導入」の画面間不整合を起こしていた(VoxCPM2/Irodori/ZONOS2)。
    infos = registry.list_infos()
    # 1エンジンの status() が例外/ハングしても診断全体を巻き込まないよう、例外は値として受け取り
    # (return_exceptions=True)、失敗エンジンは未導入扱いにフォールバックする。
    statuses = await asyncio.gather(
        *(engine_service.status(info.id) for info in infos), return_exceptions=True
    )

    # ディスク使用量は各エンジンの巨大 venv(数万ファイル規模)を rglob するため1件あたり数秒かかる。
    # エンジン順の逐次 await だと合計で十数秒に達するので、全エンジン分を並行(別スレッド)で走らせて
    # 待ち時間を最長1件分に短縮する(診断/ウィザードは受動的に必ず叩かれるため体感が重要)。
    disks = await asyncio.gather(*(asyncio.to_thread(_disk_for, info.id) for info in infos))

    engines: list[EngineDiskInfo] = []
    for info, st, disk in zip(infos, statuses, disks):
        if info.id == "voicevox":
            # VOICEVOX は汎用 http アダプタ(到達性=起動中)ではなく、自動DLした単体エンジンの
            # 導入有無(run.exe 展開済みか)で判定する(VoicevoxSetup パネルと一致させる)。
            installed = voicevox_setup.is_installed()
        else:
            installed = (
                not isinstance(st, BaseException) and st.install_state == InstallState.INSTALLED
            )
        engines.append(
            EngineDiskInfo(
                id=info.id,
                name=info.name,
                runtime=info.runtime.value,
                installed=installed,
                disk_bytes=disk,
                requires_gpu=info.requires_gpu,
                approx_vram_mb=info.approx_vram_mb,
                # 推定VRAMがGPU総容量に収まるか(8GB環境での不足を画面で警告する)。
                vram_fits=load_manager.fits(info, gpu),
            )
        )

    return Diagnostics(
        gpu=gpu,
        ffmpeg_available=shutil.which("ffmpeg") is not None,
        # WSL2 利用可否は Wizard/ダウンロード管理と同じ feature_ready(WSL2機能の有無)に統一する。
        # 旧 `wsl -- true` は既定ディストロ前提で、専用ディストロ方式では誤検出していた。
        wsl_available=await feature_ready(),
        loaded_engine_ids=load_manager.loaded_ids,
        data_dir=str(settings.data_dir),
        engines=engines,
    )


@router.get("/wsl-check", response_model=WslPrereqReport)
async def get_wsl_check() -> WslPrereqReport:
    """専用WSLディストロ上の ZONOS2 前提パッケージ(uv/git/build-essential/CUDA/GPU)を点検する。"""
    return await check_prerequisites(_zonos2_distro_name())


class WslStatus(BaseModel):
    """WSL2 セットアップ状態(UI のボタン分岐に用いる)。"""

    feature_ready: bool  # WSL2 機能(カーネル/VMプラットフォーム)が利用可能か
    distro_registered: bool  # アプリ専用ディストロが作成済みか
    distro_name: str


@router.get("/wsl-status", response_model=WslStatus)
async def get_wsl_status() -> WslStatus:
    """WSL2 機能の有無と専用ディストロの作成状況を返す。"""
    name = _zonos2_distro_name()
    ready = await feature_ready()
    registered = await distro_registered(name) if ready else False
    return WslStatus(feature_ready=ready, distro_registered=registered, distro_name=name)


@router.post("/wsl-install")
async def post_wsl_install() -> dict[str, bool]:
    """WSL2 機能を有効化する(管理者昇格・UAC・要再起動)。

    昇格プロセスの起動のみを行う。完了後は Windows 再起動が必要(UI で案内)。
    """
    await install_feature_elevated()
    return {"ok": True}


class WslUninstallResult(BaseModel):
    """WSL2 機能の無効化結果(UI の再起動案内に用いる)。"""

    disabled: bool  # WSL2 機能を無効化したか(アプリが導入した場合のみ True)
    reboot_required: bool  # 無効化を完了するため再起動が必要か


@router.post("/wsl-uninstall", response_model=WslUninstallResult)
async def post_wsl_uninstall() -> WslUninstallResult:
    """このアプリが導入した WSL2 機能を無効化する(管理者UAC・要再起動)。

    ZONOS2 の「削除」と一緒に呼ばれる。``app_enabled_wsl2()`` が False(=ユーザーが元々
    WSL2 を持っていた/このアプリは入れていない)の場合は **無効化しない**(他用途を壊さない)。
    """
    if not app_enabled_wsl2():
        return WslUninstallResult(disabled=False, reboot_required=False)
    await disable_feature_elevated()
    # 無効化を開始した(再起動で完了)。マーカーを消し、再導入時は再度マーカーを書き直す。
    clear_app_enabled_wsl2()
    return WslUninstallResult(disabled=True, reboot_required=True)


@router.post("/reboot")
async def post_reboot() -> dict[str, bool]:
    """Windows を再起動する(UI で確認のうえ呼ばれる)。猶予 5 秒。"""
    try:
        proc = await asyncio.create_subprocess_exec(
            "shutdown",
            "/r",
            "/t",
            "5",
            "/c",
            "TTS Voice Studio: WSL2 セットアップ完了のため再起動します。",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.STDOUT,
        )
        code = await proc.wait()
    except (OSError, ValueError) as exc:
        raise EngineError(
            "再起動コマンドを実行できませんでした。手動で PC を再起動してください。"
        ) from exc
    # shutdown /r は再起動を予約して即座に戻る。非ゼロは予約失敗(別シャットダウン保留=1190、
    # ポリシー制限等)。握り潰すと UI が来ない再起動を待ち続けるため、明示的に通知する。
    if code != 0:
        raise EngineError(
            f"再起動コマンドが失敗しました(コード {code})。別の再起動が保留中か、"
            "ポリシーで制限されている可能性があります。手動で PC を再起動してください。"
        )
    return {"ok": True}


class SaveTextRequest(BaseModel):
    """クライアント生成テキスト(例: SRT字幕)の保存リクエスト。"""

    dest_path: str  # ユーザーがネイティブ保存ダイアログで選んだ絶対パス
    content: str


@router.post("/save-text")
async def post_save_text(req: SaveTextRequest) -> dict[str, bool]:
    """テキストを、ユーザーが保存ダイアログで選んだ保存先へ UTF-8 で書き込む。

    Tauri WebView では ``<a download>`` が機能せず、クライアント生成テキスト(SRT字幕等)を
    保存できない。``/library/{id}/save`` と同様に、保存先パスはフロント(Tauri dialog)が返した
    絶対パスを受け取り、バックエンドが書き込む。
    """
    try:
        path = Path(req.dest_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(path.write_text, req.content, encoding="utf-8")
    except OSError as exc:
        raise EngineError(f"ファイルの保存に失敗しました: {exc}") from exc
    return {"ok": True}
