"""ZONOS2 用アダプタ(WSL2 上で Zonos2 内蔵サーバを動かし、Windows から制御)。

ZONOS2 は Linux 専用のため、WSL2(Ubuntu)内で ``python -m zonos2`` の内蔵HTTPサーバを
起動し、WSL2 の localhost フォワーディング経由で Windows 側から呼び出す。
WSL2 自体の有効化(`wsl --install`)は管理者権限+再起動が必要なため、未導入時は
分かりやすいメッセージで案内する。
"""

from __future__ import annotations

import array
import asyncio
import base64
import contextlib
import io
import math
import re
import shutil
import subprocess
import sys
import time
import wave
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx

from ..coercion import coerce_bool
from ..config import get_settings
from ..domain.engine import EngineInfo, EngineStatus, InstallState, RunState
from ..domain.install import InstallSpec, WslWorkerInstallSpec
from ..domain.synthesis import SynthesisRequest
from ..domain.voice import Voice
from ..downloader import get_downloader
from ..errors import EngineError
from ..wsl import distro_registered, feature_ready, import_distro, unregister_distro
from .base import EngineAdapter, ProgressCallback

_CREATE_NO_WINDOW = 0x0800_0000 if sys.platform == "win32" else 0

LineCallback = Callable[[str], Awaitable[None]]

# WSL内でのインストール先(ユーザーのホーム配下)。
_REPO_PATH = "$HOME/.tts-voice-studio/zonos2"
# git_ref(ブランチ/タグ)としてシェルへ埋め込んでよい文字種(英数と / . _ - のみ)。
_SAFE_GIT_REF = re.compile(r"^[A-Za-z0-9._/-]+$")
# git_url(クローン元)としてシェル(bash -lc)へ埋め込んでよい形式。git_ref と同様にシェル埋め込みの
# ため文字種を厳格に検証する。シェルメタ文字(; $ & ( ) ' ` 空白 等)は一切許可せず、通常の git リポジトリ
# URL に必要な文字(英数と . _ ~ : @ / -)のみに限定する(注入・誤動作を実際に防ぐため)。
_SAFE_GIT_URL = re.compile(r"^https?://[A-Za-z0-9._~:@/-]+$")
# uv が ~/.local/bin に入るため、各コマンドで PATH を明示する(login shell でも確実に解決)。
_PATH_PREFIX = 'export PATH="$HOME/.local/bin:$PATH"; '
# load() でサーバ応答(モデルロード完了)を待つ上限秒数(1秒間隔でポーリング)。ユーザー要望により
# 約2分とし、8GB級GPUに載らない大型モデル等で延々と待たされるのを防ぐ(早期に打ち切る)。
_HEALTH_WAIT_SECONDS = 120

# ZONOS2 サーバ(/tts/generate)が受け付ける言語コード。
_VALID_LANGUAGES = {
    "en_us",
    "en_gb",
    "fr_fr",
    "de",
    "es",
    "it",
    "pt_br",
    "ja",
    "cmn",
    "ko",
}
# よくある別表記(ISO 短縮形など)から ZONOS2 の正規コードへのエイリアス。
# 例: "en" は ZONOS2 では無効なため "en_us" に、"zh" は "cmn"(北京語)に寄せる。
_LANGUAGE_ALIASES = {
    "en": "en_us",
    "zh": "cmn",
    "zh_cn": "cmn",
    "cmn_hans": "cmn",
    "pt": "pt_br",
    "fr": "fr_fr",
}


def _normalize_language(lang: str | None) -> str:
    """UI/別表記の言語コードを ZONOS2 の正規コードへ正規化する。

    空/未指定は既定の "ja"(UI の「日本語(既定)」と整合する意図的な既定)。ハイフン表記("en-US")は
    アンダースコアへ寄せ、ISO 短縮形などのよくある別表記はエイリアスで正規コードへ寄せる。
    いずれにも該当しない未対応コードは、黙って "ja" に倒さず EngineError を送出する。理由は2つ:
    (1) 公式サーバも未対応コードを ValueError→HTTP 400 で拒否し、フォールバックしないため挙動を合わせる。
    (2) 未対応言語を無言で日本語の音素系に当てると、別言語のような崩壊出力になりユーザが原因に
        気付けない(CLAUDE.md: エラーは握りつぶさない)。
    """
    if not lang or not lang.strip():
        return "ja"
    key = lang.strip().lower().replace("-", "_")
    if key in _VALID_LANGUAGES:
        return key
    if key in _LANGUAGE_ALIASES:
        return _LANGUAGE_ALIASES[key]
    raise EngineError(
        f"ZONOS2 が対応していない言語コードです: {lang!r}。"
        "対応言語: " + "、".join(sorted(_VALID_LANGUAGES))
    )


def pcm_f32_to_wav(pcm: bytes, sample_rate: int, channels: int = 1) -> bytes:
    """float32 PCM(リトルエンディアン)を 16bit PCM WAV に変換する(標準ライブラリのみ)。"""
    floats = array.array("f")
    usable = len(pcm) - (len(pcm) % 4)
    floats.frombytes(pcm[:usable])
    # NaN/±Inf はクランプ(max/min)より先に int() が ValueError/OverflowError を送出するため、
    # クランプ前に無音(0.0)へ正規化する(±32767 への張り付きはクリックノイズになり得るため 0 が妥当)。
    # ローカルサーバ由来の PCM だが、生成途中のモデル不安定で非有限値が混じっても落ちないようにする。
    ints = array.array(
        "h",
        (
            max(-32768, min(32767, int((sample if math.isfinite(sample) else 0.0) * 32767.0)))
            for sample in floats
        ),
    )
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(ints.tobytes())
    return buf.getvalue()


class WslZonosAdapter(EngineAdapter):
    """ZONOS2(WSL2上の内蔵サーバ)を制御するアダプタ。"""

    SAMPLE_RATE = 44100

    def __init__(self, info: EngineInfo, install: InstallSpec) -> None:
        super().__init__(info)
        if not isinstance(install, WslWorkerInstallSpec):
            raise TypeError("WslZonosAdapter には WslWorkerInstallSpec が必要です。")
        self._spec: WslWorkerInstallSpec = install
        # アプリ専用ディストロ(wsl --import で作成・他用途と共有しない隔離環境)。
        self._distro_name = install.distro_name
        self._port = install.port or 1919
        self._url = f"http://127.0.0.1:{self._port}"
        self._proc: subprocess.Popen[bytes] | None = None
        self._load_lock = asyncio.Lock()
        # 解決済みの wsl 起動プレフィックス(専用ディストロを root で実行)。
        self._prefix: list[str] | None = None

    def _distro_dir(self) -> Path:
        """専用ディストロの ext4.vhdx 格納先(data_dir/wsl/zonos2)。"""
        return get_settings().wsl_dir / "zonos2"

    # ---- WSL 実行補助 ----
    async def _ok(self, prefix: list[str]) -> bool:
        """指定プレフィックスで WSL が利用可能か(`<prefix> -- true`)。"""
        try:
            proc = await asyncio.create_subprocess_exec(
                *prefix,
                "--",
                "true",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except (OSError, ValueError):
            return False
        # WSL(破損ディストロ・サービス停止・VHDXマウントstall 等)がハングしても status()/診断が
        # 無限待ちにならないようタイムアウトする(wsl.py の20秒規約に合わせる)。超過時は kill して不可に倒す。
        try:
            return (await asyncio.wait_for(proc.wait(), 20.0)) == 0
        except asyncio.TimeoutError:
            proc.kill()
            with contextlib.suppress(ProcessLookupError):
                await proc.wait()
            return False

    async def _wsl_prefix(self) -> list[str] | None:
        """専用ディストロを root で実行するプレフィックスを解決する。

        専用ディストロ(distro_name)が登録済み・応答すれば
        ``["wsl","-d",<name>,"-u","root"]`` を返す。既定ディストロへの
        フォールバックは行わない(他用途の環境を巻き込まないため)。成功時のみキャッシュ。
        ``-u root`` 固定により、import 直後でも対話ユーザー設定なしで操作できる。
        """
        if self._prefix is not None:
            return self._prefix
        prefix = ["wsl", "-d", self._distro_name, "-u", "root"]
        if await self._ok(prefix):
            self._prefix = prefix
            return self._prefix
        return None

    async def _run_wsl(self, script: str, on_line: LineCallback | None = None) -> None:
        """WSL内でスクリプトを実行し、出力を行単位で通知する。失敗時は EngineError。"""
        prefix = await self._wsl_prefix()
        if prefix is None:
            raise EngineError("WSL2(Ubuntu)が見つかりません。")
        cmd = [*prefix, "--", "bash", "-lc", _PATH_PREFIX + script]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            assert proc.stdout is not None
            async for raw in proc.stdout:
                line = raw.decode("utf-8", errors="replace").rstrip()
                if line and on_line is not None:
                    await on_line(line)
            code = await proc.wait()
            if code != 0:
                raise EngineError(f"WSL コマンドが失敗しました(code {code}): {script}")
        finally:
            # on_line 例外・キャンセル時でも子プロセスを確実に回収する。
            if proc.returncode is None:
                proc.kill()
                with contextlib.suppress(ProcessLookupError):
                    await proc.wait()

    async def _installed_in_wsl(self) -> bool:
        """WSL内に ZONOS2 の環境が完全に構築済みか。

        .venv の存在だけでは、中断で残った不完全な環境を『導入済み』と誤判定する。
        install() が全段(clone・uv sync)完了後に書く ``.install_complete`` マーカーの
        存在も必須とする(py_worker の方式に合わせる)。
        """
        prefix = await self._wsl_prefix()
        if prefix is None:
            return False
        try:
            proc = await asyncio.create_subprocess_exec(
                *prefix,
                "--",
                "bash",
                "-lc",
                f"test -d {_REPO_PATH}/.venv && test -f {_REPO_PATH}/.install_complete",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except (OSError, ValueError):
            return False
        # ディストロ起動 stall 時も有限時間で返す(診断/ウィザードを巻き込まない)。
        try:
            return (await asyncio.wait_for(proc.wait(), 20.0)) == 0
        except asyncio.TimeoutError:
            proc.kill()
            with contextlib.suppress(ProcessLookupError):
                await proc.wait()
            return False

    async def _healthy(self) -> bool:
        """ZONOS2 内蔵サーバが起動済みかを ZONOS2 固有の応答で確認する。

        127.0.0.1:port に応答するだけの無関係プロセスを「起動済み」と誤判定しないよう、ZONOS2 の
        内蔵サーバ(FastAPI)だけが返す OpenAPI スキーマの info.title("Zonos2 API Server")を検証する。
        /openapi.json はモデルロード前(=FastAPI 起動直後)から応答するため、READY 判定のタイミングは
        従来のルート到達確認と同等(生成可否=モデルロードの待機は load() の待ちループが担う)。
        ※ title 文字列は upstream(Zyphra/ZONOS2 の server/api_server.py)のソース由来。最終的な
          挙動は WSL/GPU 実機での結合検証で確認する。
        """
        try:
            async with httpx.AsyncClient(timeout=2.0) as client:
                resp = await client.get(f"{self._url}/openapi.json")
            if resp.status_code != 200:
                return False
            data = resp.json()
            info = data.get("info") if isinstance(data, dict) else None
            return isinstance(info, dict) and info.get("title") == "Zonos2 API Server"
        except (httpx.HTTPError, ValueError):
            return False

    # ---- 状態 ----
    async def status(self) -> EngineStatus:
        # WSL2 機能自体が未導入/未有効化(管理者での自動セットアップ＋再起動が必要)。
        if not await feature_ready():
            return EngineStatus(
                engine_id=self.engine_id,
                install_state=InstallState.NOT_INSTALLED,
                run_state=RunState.STOPPED,
                message="WSL2 が見つかりません。ダウンロード管理から「WSL2を自動セットアップ」を実行してください。",
            )
        # 専用ディストロ未作成、または ZONOS2 未導入 = 未インストール。
        if await self._wsl_prefix() is None or not await self._installed_in_wsl():
            return EngineStatus(
                engine_id=self.engine_id,
                install_state=InstallState.NOT_INSTALLED,
                run_state=RunState.STOPPED,
            )
        ready = await self._healthy()
        return EngineStatus(
            engine_id=self.engine_id,
            install_state=InstallState.INSTALLED,
            run_state=RunState.READY if ready else RunState.STOPPED,
            vram_loaded=ready,
        )

    # ---- インストール ----
    async def install(self, progress: ProgressCallback) -> None:
        # WSL2 機能が未導入なら、UI 側の「WSL2を自動セットアップ」(管理者＋再起動)へ誘導する。
        if not await feature_ready():
            raise EngineError(
                "WSL2 が有効化されていません。ダウンロード管理から「WSL2を自動セットアップ」を"
                "実行し、PC再起動後に再度お試しください。"
            )
        if not self._spec.git_url:
            raise EngineError("ZONOS2 の git_url が設定されていません。")
        # git_url は後段で bash -lc スクリプトへ埋め込むため、git_ref と同様に文字種を検証する
        # (検証の非対称を解消し、不正な URL でのシェル注入・誤動作を防ぐ)。
        if not _SAFE_GIT_URL.match(self._spec.git_url):
            raise EngineError(
                "git_url の形式が不正です(http/httpsのURLのみ許可): " + self._spec.git_url
            )

        # 専用ディストロが無ければ Ubuntu rootfs を取得して import する(管理者不要)。
        if not await distro_registered(self._distro_name):
            if not self._spec.rootfs_url:
                raise EngineError("専用ディストロ作成用の rootfs_url が設定されていません。")
            await progress(0.05, "Ubuntu ベースイメージを取得中…")
            rootfs = await get_downloader().download_url(
                "zonos2",
                self._spec.rootfs_url,
                self._spec.rootfs_filename,
                lambda frac, msg: progress(0.05 + 0.15 * frac, msg),
            )
            await progress(0.2, "専用WSLディストロを作成中(wsl --import)…")
            await import_distro(self._distro_name, self._distro_dir(), rootfs)
            self._prefix = None  # 登録されたので次回 _wsl_prefix で解決し直す
            # 不要になった rootfs アーカイブ(数百MB)を削除する。
            with contextlib.suppress(OSError):
                Path(rootfs).unlink()

        # 前提パッケージ(build-essential/git/curl 等)を apt で導入する(root 実行のため sudo 不要)。
        apt_packages = self._spec.apt_packages or ["build-essential", "git", "curl", "ca-certificates"]
        await progress(0.25, "前提パッケージを導入中(apt)…")
        await self._run_wsl(
            "export DEBIAN_FRONTEND=noninteractive; apt-get update && "
            "apt-get install -y " + " ".join(apt_packages),
            lambda line: progress(0.35, line),
        )

        # CUDA Toolkit を自動導入する(ユーザー選択により有効)。失敗時は手順を案内して中断。
        if self._spec.auto_cuda:
            await progress(0.4, "CUDA Toolkit を導入中(大容量・時間がかかります)…")
            try:
                await self._run_wsl(
                    "export DEBIAN_FRONTEND=noninteractive; apt-get install -y nvidia-cuda-toolkit",
                    lambda line: progress(0.5, line),
                )
            except EngineError as exc:
                raise EngineError(
                    "CUDA Toolkit の自動導入に失敗しました。WSL内で NVIDIA の手順に従い、"
                    "ドライバと整合する CUDA Toolkit を導入してから再度お試しください。"
                    "元のエラー: " + str(exc)
                ) from exc

        await progress(0.55, "WSL内に uv を準備中…")
        await self._run_wsl(
            "command -v uv >/dev/null 2>&1 || curl -LsSf https://astral.sh/uv/install.sh | sh",
            lambda line: progress(0.6, line),
        )

        await progress(0.65, "ZONOS2 を取得中(git clone)…")
        # マニフェストで git_ref(ブランチ/タグ)が指定されていれば固定リビジョンを取得し、
        # upstream の破壊的変更で「ピン留めしたつもりの版」が無視され HEAD が流れるのを防ぐ。
        # git_ref はリポジトリ同梱の設定値でユーザ入力ではないが、シェルへ埋め込むため文字種を検証する。
        git_ref = (self._spec.git_ref or "").strip()
        if git_ref and not _SAFE_GIT_REF.match(git_ref):
            raise EngineError(f"git_ref の形式が不正です(英数と / . _ - のみ許可): {git_ref}")
        branch_flag = f"--branch {git_ref} " if git_ref else ""
        # 中断(切断・kill・電源断)で残った未完了/破損のクローンは削除して取得し直す。
        # .git ディレクトリの有無では不十分(中断で .git だけ作られ HEAD 未確定の状態がある)。
        # rev-parse --verify HEAD は有効なコミットまで完了したクローンでのみ成功するため、
        # これを完了判定に用いる。これをしないと clone がスキップされ uv sync が永続的に失敗する。
        await self._run_wsl(
            f"mkdir -p $(dirname {_REPO_PATH}) && "
            f"(git -C {_REPO_PATH} rev-parse --verify HEAD >/dev/null 2>&1 || "
            f"(rm -rf {_REPO_PATH} && git clone {branch_flag}--depth 1 {self._spec.git_url} {_REPO_PATH}))",
            lambda line: progress(0.7, line),
        )

        await progress(0.75, "依存関係を構築中(uv sync)… 時間がかかることがあります")
        try:
            await self._run_wsl(
                f"cd {_REPO_PATH} && uv sync",
                lambda line: progress(0.9, line),
            )
        except EngineError as exc:
            raise EngineError(
                "ZONOS2 の依存構築(uv sync)に失敗しました。CUDA Toolkit とビルドツールが"
                "整合しているか確認のうえ再度お試しください。元のエラー: " + str(exc)
            ) from exc
        # 全段(clone・uv sync)完了後にのみ完了マーカーを書く。中断で残った不完全な .venv が
        # 『導入済み』と誤判定されるのを防ぐ(_installed_in_wsl がこのマーカーを要求する)。
        await self._run_wsl(f"touch {_REPO_PATH}/.install_complete")
        await progress(1.0, "インストールが完了しました。")

    async def uninstall(self) -> None:
        # サーバ停止 → 専用ディストロを登録解除(VHDXロック解除)→ ディレクトリ削除。
        # 専用ディストロ全体を消すため、ZONOS2 の WSL 内資産も丸ごと回収される。
        await self.unload()
        await unregister_distro(self._distro_name)
        self._prefix = None
        distro_dir = self._distro_dir()
        if distro_dir.exists():
            shutil.rmtree(distro_dir, ignore_errors=True)
        # 導入時に download_url が作った models_dir/zonos2(rootfs tar は import 後に削除済みで
        # 通常は空)も回収し、ディスク表示・残骸を完全にクリーンにする。
        get_downloader().remove(self.engine_id)

    # ---- ライフサイクル ----
    async def load(self) -> None:
        # 既に起動していれば何もしない(WSLチェックより先に行うことでモック検証も可能)。
        if await self._healthy():
            return
        prefix = await self._wsl_prefix()
        if prefix is None:
            raise EngineError(
                "ZONOS2 の専用WSLディストロが見つかりません。"
                "ダウンロード管理から ZONOS2 を導入してください。"
            )
        if not await self._installed_in_wsl():
            raise EngineError(
                "ZONOS2 はインストールされていません。ダウンロード管理から導入してください。"
            )
        async with self._load_lock:
            if await self._healthy():
                return
            # VRAM が不足していても即エラーにはせず、まず起動を試みる(共有メモリ退避で動作する
            # 場合もあるため、ユーザー要望により試行優先)。VRAM 不足は診断画面で警告表示される。
            # モデルロードが停止/失敗した場合は、下のヘルス待ち(最大120秒=約2分)で打ち切り、WSL内
            # プロセスも _kill_wsl_server で確実に停止する(orphan 化させない)。
            checkpoint = self._spec.checkpoint or "Zyphra/ZONOS2"
            script = (
                _PATH_PREFIX
                + f"cd {_REPO_PATH} && uv run --no-sync python -m zonos2 "
                f"--model-path {checkpoint} --tts-default-voices-dir ./default_voices/"
            )
            cmd = [*prefix, "--", "bash", "-lc", script]
            self._proc = subprocess.Popen(  # noqa: S603
                cmd,
                creationflags=_CREATE_NO_WINDOW,
            )
            # モデルロード完了(=サーバ応答)まで待つ。上限はユーザー要望により約2分(120秒)とし、
            # 長時間ハングさせない(ZONOS2 は約16GB級で、8GB級GPUでは載らず延々と待たされるため
            # 早期に打ち切る)。注意: 初回起動でモデル(数GB〜十数GB)が未キャッシュだと、この2分内に
            # ダウンロードが終わらずタイムアウトしうる。その場合は再度「起動」すると HF キャッシュから
            # 続きが進む(_HEALTH_WAIT_SECONDS を増やせば猶予を伸ばせる)。
            # 成功するまでに抜ける経路(タイムアウト/失敗/キャンセル)では、起動中の
            # 子プロセスがリークしないよう finally で確実に回収する。
            started = False
            try:
                # 反復回数ではなく経過時刻で打ち切る。各反復は _healthy()(httpx 最大2秒)+
                # sleep(1.0) を要するため、回数ベースだと実上限が約2分を大きく超過しうる。
                # ヘルスチェック所要時間も含めて経過時刻で約2分(_HEALTH_WAIT_SECONDS 秒)上限に
                # 打ち切る。
                deadline = time.monotonic() + _HEALTH_WAIT_SECONDS
                while time.monotonic() < deadline:
                    if self._proc.poll() is not None:
                        raise EngineError(
                            "ZONOS2 サーバの起動に失敗しました(WSLログを確認してください)。"
                        )
                    if await self._healthy():
                        started = True
                        return
                    await asyncio.sleep(1.0)
                raise EngineError(
                    "ZONOS2 サーバの起動が約2分で完了しませんでした(タイムアウト)。"
                    "GPUメモリに対してモデルが大きすぎる可能性があります"
                    "(ZONOS2 は約16GB級。8GB級GPUでは不足します)。"
                    "初回起動でモデル未取得の場合は、もう一度「起動」すると続きから進みます。"
                )
            finally:
                # 起動失敗/タイムアウト/キャンセル時は、Windows側 wsl.exe ラッパー(taskkill)に加えて
                # **WSL内のLinuxサーバプロセスも停止**する。taskkill は wsl.exe(Windowsプロセス)しか
                # 殺せず、WSL内の python -m zonos2 は WSL VM 管理下のため生き残る(orphan化し VRAM/
                # ポートを保持、12分超ハングを実機で確認)。両方を確実に止める。
                if not started:
                    # 停止順は WSL内→Windows側を維持しつつ、_kill_wsl_server() が再キャンセル/例外で
                    # 抜けても Windows 側 wsl.exe ラッパー停止(_kill_proc)を必ず実行する。片方が
                    # 失敗しても両方を確実に停止し、orphan/ラッパーのリークを防ぐ。
                    try:
                        await self._kill_wsl_server()
                    finally:
                        await asyncio.to_thread(self._kill_proc)

    def _kill_proc(self) -> None:
        """起動中の WSL ラッパー子プロセスを停止し、参照を破棄する。

        load() のタイムアウト/失敗/キャンセル時と unload() の双方から呼ぶ。
        既に終了済み(poll() is not None)なら kill は行わず参照のみ破棄する。
        """
        proc = self._proc
        if proc is not None and proc.poll() is None:
            if sys.platform == "win32":
                subprocess.run(  # noqa: S603, S607
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    creationflags=_CREATE_NO_WINDOW,
                    check=False,
                )
            else:
                proc.terminate()
            # プロセス消滅を確認してから参照を捨てる(回収・一貫性)。
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
        # to_thread 越しの実行中に別コルーチンの load() が self._proc を新しい Popen に
        # 差し替えている可能性がある。捕捉した proc と同一の時のみ破棄し、新プロセス参照を
        # クロバーして孤児化(VRAMリーク)させないようにする。
        if self._proc is proc:
            self._proc = None

    async def _kill_wsl_server(self) -> None:
        """WSL内の ZONOS2 サーバプロセスを停止する。

        Windows側の taskkill(_kill_proc)は wsl.exe ラッパーしか殺せず、WSL内の
        ``python -m zonos2``(WSL VM 管理下)は生き残る。ここで WSL 内で pkill する。
        pkill のパターンは正規表現の文字クラス ``[z]`` を使い、**この pkill を起動した
        bash 自身のコマンドラインにマッチして自滅しない**ようにする(``-f`` は全コマンドラインを
        対象にするため、素の 'zonos2' だと起動シェルもヒットして取りこぼす)。
        """
        if await self._wsl_prefix() is None:
            return
        try:
            await self._run_wsl("pkill -9 -f '[z]onos2' || true")
        except EngineError:
            pass

    async def unload(self) -> None:
        # WSL内のサーバプロセス → Windows側 wsl.exe ラッパーの順に停止する。
        await self._kill_wsl_server()
        # 同期的な taskkill/wait をスレッドへ退避してイベントループのブロックを避ける。
        await asyncio.to_thread(self._kill_proc)

    async def list_voices(self) -> list[Voice]:
        return []

    def _num(self, request: SynthesisRequest, key: str, default: float) -> float:
        value = request.params.get(key, default)
        # bool は int の派生型で float(True)=1.0 として黙って受理され、温度/速度等のパラメータに
        # 化けてしまう。float 変換より前で弾き、既定値に倒す(意図しない値の混入を防ぐ)。
        if isinstance(value, bool):
            return default
        try:
            return float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _header_int(resp: httpx.Response, name: str, default: int) -> int:
        """応答ヘッダの整数値を取得する(欠落/不正時は既定値)。"""
        try:
            return int(resp.headers.get(name, default))
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _error_detail(resp: httpx.Response) -> str:
        """エラー応答から人間可読なメッセージを取り出す。

        ZONOS2 サーバは FastAPI のため、エラーは ``{"detail": ...}``(422 は
        ``{"detail": [{...}]}``)で返る。"detail" を優先し、無ければ生テキストを返す。
        """
        try:
            body = resp.json()
        except Exception:  # noqa: BLE001
            return resp.text
        if not isinstance(body, dict):
            return resp.text
        detail = body.get("detail", resp.text)
        if isinstance(detail, list):
            # バリデーションエラー配列を可読に整形する。
            return "; ".join(
                str(e.get("msg", e)) if isinstance(e, dict) else str(e) for e in detail
            )
        return str(detail)

    def _build_payload(self, request: SynthesisRequest) -> dict[str, Any]:
        """/tts/generate のリクエストボディを公式スキーマに沿って組み立てる。"""
        payload: dict[str, Any] = {
            "text": request.text,
            "language": _normalize_language(request.language),
            "text_normalization": True,
            # 単一レスポンスで完全なPCMを受け取るため非ストリームで呼ぶ。
            "stream": False,
            "temperature": self._num(request, "temperature", 1.15),
            "topk": int(self._num(request, "topk", 106)),
            "top_p": self._num(request, "top_p", 0.0),
            "min_p": self._num(request, "min_p", 0.18),
            # 繰り返し抑制(長文での同一音の反復を防ぐ)。
            "repetition_penalty": self._num(request, "repetition_penalty", 1.2),
            "repetition_window": int(self._num(request, "repetition_window", 50)),
            "repetition_codebooks": int(self._num(request, "repetition_codebooks", 8)),
            # 忠実(accurate) ⇔ 表現力重視。公式既定は true だが、本アプリは
            # 朗読/キャラ用途を想定し既定OFF(表現力重視)とする(意図的な設計判断)。
            # 文字列 "false"/"0" 等で渡っても正しく解釈する(素の bool() では誤判定するため)。
            "accurate_mode": coerce_bool(request.params.get("accurate_mode", False), False),
            # クローン時、参照音声を「背景音なし」として扱うか。
            "clean_speaker_background": coerce_bool(
                request.params.get("clean_speaker_background", False), False
            ),
        }
        # 話速は OpenAI 互換の "speed"(倍率、1.0=中立)で渡す。
        # ZONOS2 の "speaking_rate" は bytes/sec 指定のため UI の倍率指定には用いない。
        # 重要: サーバは speaking_rate_enabled=false(既定)だと speed/ speaking_rate を
        # 一切無視する(_resolve_speaking_rate_bucket が即 None を返す)ため、speed を
        # 送るときは speaking_rate_enabled=true を必ず併送する。等倍(1.0)時は既定に委ねて送らない。
        rate = self._num(request, "speaking_rate", 1.0)
        if abs(rate - 1.0) > 1e-6:
            payload["speed"] = rate
            payload["speaking_rate_enabled"] = True
        # シード(-1 はランダム=未指定扱い)。
        try:
            seed = int(request.params.get("seed", -1))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            seed = -1
        if seed >= 0:
            payload["seed"] = seed
        # ボイスクローン: 参照音声を base64 で渡す(/tts/generate の speaker_audio_base64)。
        # 参照パスは service 層で refs 配下に検証済み。
        if request.reference_audio_path:
            ref = Path(request.reference_audio_path)
            try:
                audio_bytes = ref.read_bytes()
            except OSError as exc:
                raise EngineError(f"参照音声を読み込めません: {exc}") from exc
            if not audio_bytes:
                raise EngineError("参照音声ファイルが空です。")
            payload["speaker_audio_base64"] = base64.b64encode(audio_bytes).decode("ascii")
            payload["speaker_audio_name"] = ref.name
        return payload

    async def synthesize(self, request: SynthesisRequest) -> bytes:
        await self.load()
        payload = self._build_payload(request)

        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(300.0, connect=5.0)) as client:
                resp = await client.post(f"{self._url}/tts/generate", json=payload)
        except httpx.HTTPError as exc:
            raise EngineError(f"ZONOS2 サーバと通信できません: {exc}") from exc
        if resp.status_code >= 400:
            raise EngineError(f"ZONOS2 の合成に失敗しました: {self._error_detail(resp)}")

        content = resp.content
        # 空/極端に短い応答を無音WAVとして成功扱いにせず、明示的にエラーとする。
        if not content or len(content) < 4:
            raise EngineError(
                "ZONOS2 が空の応答を返しました。WSL内のサーバログを確認してください。"
            )
        # 応答が既に WAV(RIFF) ならそのまま返す。
        if content[:4] == b"RIFF":
            return content
        # 生PCM(float32)はWAVへ変換する。サンプルレートはヘッダ優先(既定 44100)。
        # 不正/欠落/改ざんヘッダでも wave.Error を出さないよう安全側へクランプする。
        sample_rate = self._header_int(resp, "X-Audio-Sample-Rate", self.SAMPLE_RATE)
        if sample_rate <= 0:
            sample_rate = self.SAMPLE_RATE
        # 公式 ZONOS2 は常に mono。pcm_f32_to_wav は L/R インターリーブ整形を行わず、
        # float サンプル数が奇数の stereo だと int16 バイト列がフレーム境界に整列せず
        # 不正WAV(getnframes 不整合)になるため、チャンネル数は常に 1 へ寄せる。
        channels = 1
        return pcm_f32_to_wav(content, sample_rate, channels)
