"""Pythonワーカー型エンジン(独立uv環境で動作)の共通アダプタと各エンジン実装。

各エンジンは自身の uv 仮想環境で「ワーカープロセス」を常駐させ、本体バックエンドは
ローカルHTTPでそのワーカーを制御する。これによりエンジン間の依存衝突(torch/CUDA等)を
完全に分離する。

- Irodori-TTS : git clone + uv sync(リポジトリ内の .venv)
- VoxCPM2     : uv venv + uv pip install voxcpm(エンジン直下の .venv)
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import shutil
import stat
import subprocess
import sys
from abc import abstractmethod
from collections.abc import Awaitable, Callable
from importlib import resources
from pathlib import Path
from typing import IO, Any

import httpx

from ..coercion import coerce_bool
from ..config import get_settings
from ..domain.engine import EngineInfo, EngineStatus, InstallState, RunState
from ..domain.install import InstallSpec, PyWorkerInstallSpec
from ..domain.synthesis import SynthesisRequest
from ..domain.voice import Voice
from ..envman import get_env_manager
from ..errors import EngineError
from .base import EngineAdapter, ProgressCallback

# Windows でコンソールウィンドウを出さずにプロセスを起動するフラグ。
_CREATE_NO_WINDOW = 0x0800_0000 if sys.platform == "win32" else 0

LineCallback = Callable[[str], Awaitable[None]]

# git_ref(ブランチ/タグ)として git の引数へ渡してよい文字種(英数と / . _ - のみ)。
# wsl_zonos.py と同形。リポジトリ同梱の設定値でユーザ入力ではないが、外部コマンドへ渡すため検証する。
_SAFE_GIT_REF = re.compile(r"^[A-Za-z0-9._/-]+$")


def _on_rm_error(func: Callable[..., Any], path: str, _exc: BaseException) -> None:
    """``shutil.rmtree`` 失敗時のハンドラ。読み取り専用属性が原因で削除に失敗した場合
    (git クローンの ``.git/objects`` などは Windows では読み取り専用で作られる)に、
    書き込み可能へ変更してから同じ操作を再試行する。それでも失敗したら握りつぶし、
    呼び出し側の存在チェック＋リトライに委ねる(ファイル使用中の一時ロック等)。"""
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except OSError:
        pass

# インストール完了マーカーのレイアウト版。v2 はモデルを engine_root/hf-cache に隔離した版。
# 旧版(版数なし "ok")はモデルがグローバルHFキャッシュにあり engine_root/hf-cache から読めないため、
# 未導入扱いにして再導入で修復させる(オフライン実行時のロード失敗・回収漏れを防ぐ)。
_INSTALL_MARKER_VERSION = "2"


def _venv_python(venv_dir: Path) -> Path:
    """仮想環境内の python 実行ファイルのパス(OS差を吸収)。"""
    if sys.platform == "win32":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


class PyWorkerAdapter(EngineAdapter):
    """独立uv環境上のワーカープロセスをHTTPで制御する共通基底。"""

    def __init__(self, info: EngineInfo, install: InstallSpec) -> None:
        super().__init__(info)
        if not isinstance(install, PyWorkerInstallSpec):
            raise TypeError("PyWorkerAdapter には PyWorkerInstallSpec が必要です。")
        self._spec: PyWorkerInstallSpec = install
        settings = get_settings()
        self._engine_root: Path = settings.engines_dir / info.id
        self._repo_dir: Path = self._engine_root / "repo"
        self._port: int = install.port
        self._worker_url = f"http://127.0.0.1:{install.port}"
        self._proc: subprocess.Popen[bytes] | None = None
        self._log: IO[bytes] | None = None
        # ワーカー起動の二重実行を防ぐためのロック。
        self._load_lock = asyncio.Lock()

    # ---- パス(エンジンごとに上書き可能) ----
    def _venv_dir(self) -> Path:
        """仮想環境ディレクトリ(既定: リポジトリ内 .venv)。"""
        return self._repo_dir / ".venv"

    def _worker_cwd(self) -> Path:
        """ワーカー起動時の作業ディレクトリ(既定: リポジトリ)。"""
        return self._repo_dir

    def venv_python(self) -> Path:
        return _venv_python(self._venv_dir())

    def _install_marker(self) -> Path:
        """インストール完全完了マーカー(全段=venv作成＋依存導入＋モデルDL の後に作成する)。"""
        return self._engine_root / ".install_complete"

    def _mark_installed(self) -> None:
        """インストール完了マーカーを作成する(各 install() の最後に呼ぶ)。レイアウト版を記録する。"""
        self._engine_root.mkdir(parents=True, exist_ok=True)
        self._install_marker().write_text(_INSTALL_MARKER_VERSION, encoding="utf-8")

    def is_installed(self) -> bool:
        # venv の python だけでなく完了マーカーの存在も要求する。これにより、
        # 依存導入(pip)やモデルDLの途中失敗(venv だけ出来た中途状態)を「導入済み」と
        # 誤判定せず、ダウンロード管理から再インストールして修復できるようにする。
        marker = self._install_marker()
        if not (self.venv_python().exists() and marker.exists()):
            return False
        # 旧形式マーカー(版数なし/不一致)はキャッシュレイアウトが現行と異なる(モデルが
        # グローバルHFキャッシュにあり engine_root/hf-cache から読めない)ため未導入扱いにし、
        # 再導入で engine_root 配下へ落とし直して修復させる。
        try:
            return marker.read_text(encoding="utf-8").strip() == _INSTALL_MARKER_VERSION
        except OSError:
            return False

    def _hf_cache_dir(self) -> Path:
        """このエンジン専用の HuggingFace ハブキャッシュ(モデル本体の保存先)。

        既定のグローバルキャッシュ(~/.cache/huggingface)へ落とすとアンインストール
        (engine_root の rmtree)で回収できず数GBのモデルが残るため、engine_root 配下へ隔離する。
        これにより DL先・ロード元・回収対象を engine_root 内で一致させ、完全削除を成立させる。
        """
        return self._engine_root / "hf-cache"

    def _worker_env(self) -> dict[str, str]:
        """ワーカープロセスの環境変数。HFキャッシュをエンジン専用ディレクトリに固定し、
        from_pretrained のロード元を install 時の保存先(engine_root/hf-cache)と一致させる。

        huggingface_hub は新しい ``HF_HUB_CACHE`` を優先参照し、未設定時のみ旧 ``HUGGINGFACE_HUB_CACHE``
        にフォールバックする。利用者環境に ``HF_HUB_CACHE`` が設定済みだと engine 専用キャッシュが
        上書きされ、ロード元が保存先とズレて(オフラインで)再DL失敗・回収漏れになるため、新旧両方を明示する。
        """
        cache = str(self._hf_cache_dir())
        # Windows でシンボリックリンク特権が無くてもモデルをコピーでキャッシュできるよう、
        # HF_HUB_DISABLE_SYMLINKS=1 をワーカーにも明示継承する(主プロセスは __init__ で設定済みだが、
        # ワーカーが別経路で起動されても確実に効かせるため明示する。WinError 1314 のレースを根絶)。
        return {
            **os.environ,
            "HF_HUB_CACHE": cache,
            "HUGGINGFACE_HUB_CACHE": cache,
            "HF_HUB_DISABLE_SYMLINKS": "1",
        }

    # ---- 状態 ----
    async def _healthy(self) -> bool:
        try:
            async with httpx.AsyncClient(timeout=2.0) as client:
                resp = await client.get(f"{self._worker_url}/health")
                return resp.status_code == 200
        except httpx.HTTPError:
            return False

    async def status(self) -> EngineStatus:
        # 注: ディスク使用量は診断画面(envman.disk_usage)で集計するため、
        # 頻繁に呼ばれる status() では重い rglob を行わない。
        if not self.is_installed():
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

    # ---- 抽象(エンジン固有) ----
    @abstractmethod
    def _spawn_command(self) -> list[str]:
        """ワーカー起動コマンド(venv python + worker script + 引数)を返す。"""

    @abstractmethod
    def _build_payload(self, request: SynthesisRequest) -> dict[str, Any]:
        """合成リクエストをワーカーAPIのJSONペイロードへ変換する。"""

    # ---- ライフサイクル ----
    async def load(self) -> None:
        if not self.is_installed():
            raise EngineError(
                f"{self.info.name} はインストールされていません。"
                "ダウンロード管理から導入してください。"
            )
        if await self._healthy():
            return
        # 二重起動を防ぐため直列化する。ロック取得後に再確認する。
        async with self._load_lock:
            if await self._healthy():
                return
            self._engine_root.mkdir(parents=True, exist_ok=True)
            log_path = self._engine_root / "worker.log"
            if self._log is not None:
                self._log.close()
            self._log = open(log_path, "ab")  # noqa: SIM115 (プロセス寿命と同じ)
            try:
                self._proc = subprocess.Popen(  # noqa: S603
                    self._spawn_command(),
                    cwd=str(self._worker_cwd()),
                    stdout=self._log,
                    stderr=self._log,
                    creationflags=_CREATE_NO_WINDOW,
                    env=self._worker_env(),
                )
            except OSError as exc:
                # 起動失敗時はプロセス/ログハンドルを確実に回収し、意味のあるエラーに変換する。
                await self._cleanup_proc_log()
                raise EngineError(
                    f"{self.info.name} のワーカー起動に失敗しました: {exc}(ログ: {log_path})"
                ) from exc
            # モデルロード完了(=health 200)まで待つ。初回はモデルDLで時間がかかる。
            # health 待ち失敗(異常終了/タイムアウト/キャンセル)時は OSError パスと対称に、
            # 起動済みプロセスとログハンドルを必ず回収してから例外送出する。後始末を怠ると
            # 孤児プロセスが VRAM/ポートを保持し続け(VRAM8GB単一モデル前提で後続生成がOOM)、
            # 再入時に self._proc が上書きされて追跡不能化する。
            try:
                for _ in range(180):
                    if self._proc.poll() is not None:
                        raise EngineError(
                            f"{self.info.name} のワーカーが起動に失敗しました(ログ: {log_path})。"
                        )
                    if await self._healthy():
                        return
                    await asyncio.sleep(1.0)
                raise EngineError(
                    f"{self.info.name} のワーカー起動がタイムアウトしました(ログ: {log_path})。"
                )
            except BaseException:
                await self._cleanup_proc_log()
                raise

    async def unload(self) -> None:
        # ワーカーへ shutdown を要求し、応答が無ければプロセスを停止する。
        # shutdown POST はロック外でよい(到達不能でも待たせない)。
        try:
            async with httpx.AsyncClient(timeout=2.0) as client:
                await client.post(f"{self._worker_url}/shutdown")
        except httpx.HTTPError:
            pass
        # _proc/_log の参照・終了・None代入は load() と同じ _load_lock 配下で行い、
        # load() のヘルス待ち中に _proc が None 化される競合や、起動直後プロセスの孤児化を防ぐ。
        async with self._load_lock:
            await self._cleanup_proc_log()

    async def _cleanup_proc_log(self) -> None:
        """起動済みワーカープロセスとログハンドルを確実に回収する(孤児化・ハンドルリーク防止)。

        load() の失敗経路と unload() で共通して使う。必ず _load_lock 配下、または
        ロックを保持している load() のスポーン直後に呼ぶこと。
        _terminate_proc は taskkill / proc.wait(最長10秒) の同期ブロッキングを含むため、
        別スレッドへ逃がしてイベントループ停止(他リクエストの待たせ)を避ける。
        """
        proc = self._proc
        if proc is not None:
            self._proc = None
            await asyncio.to_thread(self._terminate_proc, proc)
        if self._log is not None:
            self._log.close()
            self._log = None

    def _terminate_proc(self, proc: subprocess.Popen[bytes]) -> None:
        if proc.poll() is not None:
            return
        if sys.platform == "win32":
            subprocess.run(  # noqa: S603, S607
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                creationflags=_CREATE_NO_WINDOW,
                check=False,
            )
        else:
            proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()

    async def uninstall(self) -> None:
        await self.unload()
        # 削除が一時的に失敗しうる2要因に対処する:
        #  1) git クローンの .git/objects 等は読み取り専用で作られ、rmtree が PermissionError で
        #     一部を残す → onexc で読み取り専用を解除して再試行する(_on_rm_error)。
        #  2) ワーカー停止直後は Windows がファイルハンドルを解放しきれず一時ロックが残りうる →
        #     残ったら短い待機(指数バックオフ)を挟んで数回リトライする。
        # rmtree はブロッキングなのでスレッドへ逃がす(イベントループ阻害を防ぐ)。HFモデルは
        # hf-cache が engine_root 配下のため、この rmtree で本体ごと回収される。
        for attempt in range(5):
            if not self._engine_root.exists():
                return
            await asyncio.to_thread(shutil.rmtree, self._engine_root, onexc=_on_rm_error)
            if not self._engine_root.exists():
                return
            await asyncio.sleep(0.4 * (attempt + 1))
        # ここまでで消えなければ完全削除を保証できない旨を明示する(残骸を握りつぶさない)。
        raise EngineError(
            f"{self.info.name} の一部ファイルを削除できませんでした"
            "(ファイルが使用中か、読み取り専用の可能性があります)。"
            "アプリを再起動してからもう一度お試しください。"
        )

    async def list_voices(self) -> list[Voice]:
        # ワーカー型エンジンは内蔵話者を持たない(クローン/ボイスデザインで音色を決める)。
        return []

    async def synthesize(self, request: SynthesisRequest) -> bytes:
        await self.load()
        payload = self._build_payload(request)
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(300.0, connect=5.0)) as client:
                resp = await client.post(f"{self._worker_url}/synthesize", json=payload)
        except httpx.HTTPError as exc:
            # 通信失敗は到達不能だけでなく、生成中にワーカー(エンジン)が停止/クラッシュした場合にも起きる。
            # 原因切り分けの手掛かりとして、その可能性を文言で明示する(ロジックは変えず文言のみ追記)。
            raise EngineError(
                f"{self.info.name} のワーカーと通信できません"
                f"(生成中にエンジンが停止された可能性があります): {exc}"
            ) from exc
        if resp.status_code >= 400:
            # ワーカーが返したエラー本文(OOM等)をできるだけ拾って提示する。
            detail = resp.text
            try:
                detail = str(resp.json().get("error", detail))
            except Exception:  # noqa: BLE001
                pass
            raise EngineError(f"{self.info.name} の合成に失敗しました: {detail}")
        return resp.content

    # ---- インストール補助 ----
    async def _run_cmd(
        self, args: list[str], on_line: LineCallback, cwd: str | None = None
    ) -> None:
        """サブプロセスを実行し、出力を行単位で通知する。失敗時は EngineError。"""
        # UV_LINK_MODE=copy: venv へのハードリンク失敗/警告を回避する。
        # UV_HTTP_TIMEOUT=300: torch cu128(~数GB)等の大容量DLが低速/不安定回線で uv 既定の
        #   30秒HTTPタイムアウトに当たって失敗するのを防ぐ(Irodori 等の導入失敗の主因対策)。
        env = {**os.environ, "UV_LINK_MODE": "copy", "UV_HTTP_TIMEOUT": "300"}
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            cwd=cwd,
            env=env,
        )
        tail: list[str] = []  # 失敗時に原因を示すため直近の出力(末尾のみ)を保持する
        try:
            assert proc.stdout is not None
            async for raw in proc.stdout:
                line = raw.decode("utf-8", errors="replace").rstrip()
                if line:
                    tail.append(line)
                    if len(tail) > 40:
                        del tail[0]
                    await on_line(line)
            code = await proc.wait()
            if code != 0:
                # exit code だけでは原因不明なため、uv/git の実出力(末尾)を併記する。
                detail = "\n".join(tail).strip()
                raise EngineError(
                    f"コマンドが失敗しました(code {code}): {' '.join(args)}"
                    + (f"\n--- 出力(末尾) ---\n{detail}" if detail else "")
                )
        finally:
            # on_line 例外・キャンセル時でも子プロセスを確実に回収する。
            if proc.returncode is None:
                proc.kill()
                with contextlib.suppress(ProcessLookupError):
                    await proc.wait()


class IrodoriAdapter(PyWorkerAdapter):
    """Irodori-TTS(git clone + uv sync, 常駐ワーカー)。"""

    def _worker_env(self) -> dict[str, str]:
        # irodori_tts はリポジトリ直下(repo/irodori_tts)に在り venv へはインストールされない
        # (uv sync は依存のみ導入)。ワーカースクリプトの実体は配布時 PyInstaller の一時展開先
        # (_MEIxxxx)に置かれ sys.path[0] では irodori_tts を解決できないため、リポジトリを
        # PYTHONPATH に載せてエンジン venv の python が import できるようにする。
        env = super()._worker_env()
        repo = str(self._repo_dir)
        existing = env.get("PYTHONPATH")
        env["PYTHONPATH"] = repo + (os.pathsep + existing if existing else "")
        return env

    def _worker_script(self) -> str:
        return str(resources.files("tts_backend.workers").joinpath("irodori_worker.py"))

    def _spawn_command(self) -> list[str]:
        return [
            str(self.venv_python()),
            self._worker_script(),
            "--port",
            str(self._port),
            "--checkpoint",
            self._spec.checkpoint or "",
            "--codec-repo",
            self._spec.codec_repo or "",
            "--device",
            "cuda",
        ]

    def _num_param(self, request: SynthesisRequest, key: str, default: float) -> float:
        value = request.params.get(key, default)
        # bool は int の派生型で float(True)=1.0/float(False)=0.0 として黙って受理され、数値パラメータに
        # 化けてしまう(WslZonosAdapter._num と同じ防御)。float 変換より前で弾き、既定値に倒す。
        if isinstance(value, bool):
            return default
        try:
            return float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return default

    def _build_payload(self, request: SynthesisRequest) -> dict[str, Any]:
        speed = self._num_param(request, "speed", 1.0) or 1.0
        seed_value = request.params.get("seed", -1)
        try:
            seed = int(seed_value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            seed = -1
        ref = request.reference_audio_path
        payload: dict[str, Any] = {
            "text": request.text,
            # 絵文字はテキストに含めることで感情が反映される。
            "caption": request.voice_design_prompt or None,
            "ref_wav": ref or None,
            "no_ref": ref is None,
            "num_steps": int(self._num_param(request, "num_steps", 40)),
            "cfg_scale": self._num_param(request, "cfg_scale", 3.0),
            # 話者CFG(クローン忠実度)。text/caption の cfg_scale とは別軸。公式推奨5.0。
            "cfg_scale_speaker": self._num_param(request, "cfg_scale_speaker", 5.0),
            # 話速(speed)は予測長の逆数として duration_scale に反映する。
            "duration_scale": 1.0 / speed if speed > 0 else 1.0,
            # サンプリングスケジュール(linear/sway)と Sway 係数。
            "t_schedule_mode": str(request.params.get("t_schedule_mode") or "linear"),
            "sway_coeff": self._num_param(request, "sway_coeff", -1.0),
            "seed": None if seed < 0 else seed,
        }
        # 切詰め(0で無効)。
        truncation = self._num_param(request, "truncation_factor", 0.0)
        if truncation > 0:
            payload["truncation_factor"] = truncation
        # 出力秒数の固定(0で自動=話速に従う。指定時は話速を無視)。
        seconds = self._num_param(request, "seconds", 0.0)
        if seconds > 0:
            payload["seconds"] = seconds
        # 話者K/V強調(0で無効。参照音声クローン時の話者再現を強める)。
        kv_scale = self._num_param(request, "speaker_kv_scale", 0.0)
        if kv_scale > 0:
            payload["speaker_kv_scale"] = kv_scale
        # LoRAアダプタ(HF ID/パス。空で無効)。
        lora = request.params.get("lora_adapter")
        if isinstance(lora, str) and lora.strip():
            payload["lora_adapter"] = lora.strip()
        return payload

    async def install(self, progress: ProgressCallback) -> None:
        if not self._spec.git_url:
            raise EngineError("Irodori-TTS の git_url が設定されていません。")
        self._engine_root.mkdir(parents=True, exist_ok=True)

        # 1) リポジトリを取得する。
        # 中断(切断・エラー・プロセスkill)で残った不完全な repo(.git 無し)を検出したら
        # 削除して取得し直す。これをしないと clone がスキップされ uv sync が永続的に失敗し、
        # かつ未導入扱いのため UI の削除ボタンも無効で、ユーザーが手動削除以外で復旧できない。
        if self._repo_dir.exists() and not (self._repo_dir / ".git").exists():
            await progress(0.04, "不完全なリポジトリを検出。削除して取得し直します…")
            shutil.rmtree(self._repo_dir, ignore_errors=True)
        if not self._repo_dir.exists():
            await progress(0.05, "Irodori-TTS を取得中(git clone)…")
            # git_ref(ブランチ/タグ)が指定されていれば固定ブランチ/タグを取得する。
            # これを無視すると upstream の HEAD が流れ「ピン留めしたつもりの版」が取れない。
            # --depth 1 は任意SHA非対応のため、ここで受け付けるのはブランチ/タグのみ(SHAは別運用)。
            # git の引数へ渡すため文字種を検証する(空なら従来通り depth 1 で HEAD を取得)。
            git_ref = (self._spec.git_ref or "").strip()
            if git_ref and not _SAFE_GIT_REF.match(git_ref):
                raise EngineError(
                    f"Irodori-TTS の git_ref の形式が不正です(英数と / . _ - のみ許可): {git_ref}"
                )
            branch_args = ["--branch", git_ref] if git_ref else []
            await self._run_cmd(
                ["git", "clone", "--depth", "1", *branch_args, self._spec.git_url, str(self._repo_dir)],
                lambda line: progress(0.1, line),
            )

        # 2) 依存関係を構築する(uv sync --extra cu128 等)。
        # torch cu128(~数GB)の大容量DLを伴い、低速/不安定回線で一過性に失敗しうる。最大3回まで
        # 指数バックオフで再試行する(uv のキャッシュにより成功済み分は再DLされないため再試行は安価)。
        await progress(0.25, "依存関係を構築中(uv sync)… 数分かかることがあります")
        # Python を明示指定する。理由は2つ:
        # (1) uv の自動選択は minor版エイリアス(例: cpython-3.10-…)= reparse point 経由の管理 Python を
        #     選ぶことがあり、それが壊れている環境では「信頼されていないマウントポイント」(OS error 448)
        #     としてスキャン拒否され uv sync が失敗する。明示指定で実体ディレクトリの Python を使わせる。
        # (2) Irodori は sentencepiece>=0.1.99,<0.2 を要求するが、0.1.99 には Python 3.12 用の wheel が
        #     無く、3.12 ではソースビルドに落ちてビルドツール不在で失敗する(WinError 2)。3.11 なら wheel
        #     が提供されるため、manifest で python_version="3.11" に固定している(VoxCPM2 は 3.12 のまま)。
        sync_args = ["uv", "sync", "--python", self._spec.python_version]
        if self._spec.sync_extra:
            sync_args += ["--extra", self._spec.sync_extra]
        last_err: EngineError | None = None
        for attempt in range(3):
            try:
                await self._run_cmd(
                    sync_args, lambda line: progress(0.45, line), cwd=str(self._repo_dir)
                )
                last_err = None
                break
            except EngineError as exc:
                last_err = exc
                if attempt < 2:
                    await progress(0.3, f"依存構築に失敗しました。再試行します（{attempt + 2}/3）…")
                    await asyncio.sleep(3.0 * (attempt + 1))
        if last_err is not None:
            raise last_err

        # 3) モデル/コーデックを事前ダウンロードする(HFキャッシュ)。
        from huggingface_hub import snapshot_download

        repos = self._spec.hf_repos
        for index, repo in enumerate(repos):
            base = 0.7 + (0.25 * index / max(1, len(repos)))
            await progress(base, f"{repo} をダウンロード中…")
            # engine_root 配下の専用キャッシュへ落とす(アンインストールで完全回収するため)。
            await asyncio.to_thread(
                snapshot_download, repo_id=repo, cache_dir=str(self._hf_cache_dir())
            )

        # 全段(取得・依存構築・モデルDL)完了後にマーカーを作成する。
        self._mark_installed()
        await progress(1.0, "インストールが完了しました。")


class VoxCPM2Adapter(PyWorkerAdapter):
    """VoxCPM2(uv venv + pip install voxcpm, 常駐ワーカー)。"""

    # pip 導入型のため、仮想環境はエンジン直下に作る(リポジトリ不要)。
    def _venv_dir(self) -> Path:
        return self._engine_root / ".venv"

    def _worker_cwd(self) -> Path:
        return self._engine_root

    def _worker_script(self) -> str:
        return str(resources.files("tts_backend.workers").joinpath("voxcpm_worker.py"))

    def _spawn_command(self) -> list[str]:
        cmd = [
            str(self.venv_python()),
            self._worker_script(),
            "--port",
            str(self._port),
            "--checkpoint",
            self._spec.checkpoint or "",
            "--device",
            "cuda",
        ]
        # Windows では torch.compile(optimize)が不安定なことがあるため無効化して安定性を優先する。
        if sys.platform == "win32":
            cmd.append("--no-optimize")
        return cmd

    def _num_param(self, request: SynthesisRequest, key: str, default: float) -> float:
        value = request.params.get(key, default)
        # bool は int の派生型で float(True)=1.0/float(False)=0.0 として黙って受理され、数値パラメータに
        # 化けてしまう(WslZonosAdapter._num と同じ防御)。float 変換より前で弾き、既定値に倒す。
        if isinstance(value, bool):
            return default
        try:
            return float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return default

    def _build_payload(self, request: SynthesisRequest) -> dict[str, Any]:
        ref = request.reference_audio_path
        # 空白のみの書き起こしは「未指定」とみなす(フロント/バックの判定基準を揃える)。
        transcript = (request.reference_transcript or "").strip()
        # Hi-Fiクローン(参照音声 + 書き起こし)では括弧内の制御指示は無視されるため、
        # ボイスデザイン記述を付与しない(無視される括弧文字列が本文へ混入するのを防ぐ)。
        hifi = bool(ref and transcript)

        # ボイスデザイン/制御指示: VoxCPM2 はテキスト先頭の括弧内に音色・話し方の記述を置く。
        # 公式例は括弧の直後にスペースを入れない(例: "(A young woman, gentle and sweet voice)Hello")。
        text = request.text
        if request.voice_design_prompt and not hifi:
            text = f"({request.voice_design_prompt}){text}"

        payload: dict[str, Any] = {
            "text": text,
            "cfg_value": self._num_param(request, "cfg_value", 2.0),
            "inference_timesteps": int(self._num_param(request, "inference_timesteps", 10)),
            # テキスト正規化(既定OFF。数字/日付/記号を読み上げ向けに整形する)。
            # 注: ASCII括弧 "(...)" のボイスデザイン記述は normalize でも温存される(公式挙動)。
            # 文字列 "false"/"0" 等で渡っても正しく解釈する(素の bool() では誤判定するため)。
            "normalize": coerce_bool(request.params.get("normalize", False), False),
            # 異常に長い生成の自動リトライ(既定ON)。OFFで確定的・低レイテンシ。
            "retry_badcase": coerce_bool(request.params.get("retry_badcase", True), True),
            "retry_badcase_max_times": int(self._num_param(request, "retry_badcase_max_times", 3)),
            "retry_badcase_ratio_threshold": self._num_param(
                request, "retry_badcase_ratio_threshold", 6.0
            ),
            "reference_wav_path": None,
            "prompt_wav_path": None,
            "prompt_text": None,
        }
        if ref:
            if transcript:
                # Hi-Fiクローン(最高忠実度): 公式の "ultimate cloning" 推奨に従い、
                # prompt_wav_path + prompt_text(音声継続モード)に加え、同じ参照音声を
                # reference_wav_path にも渡して話者類似度を最大化する。
                payload["prompt_wav_path"] = ref
                payload["prompt_text"] = transcript
                payload["reference_wav_path"] = ref
            else:
                # コントローラブル・クローン: 参照音声のみ(括弧の制御指示が有効)。
                payload["reference_wav_path"] = ref
        return payload

    async def install(self, progress: ProgressCallback) -> None:
        envman = get_env_manager()
        engine_id = self.engine_id

        # 1) 仮想環境を作成する。
        await progress(0.05, "仮想環境を作成中(uv venv)…")
        await envman.create_venv(
            engine_id, self._spec.python_version, lambda line: progress(0.1, line)
        )

        # 2) 依存(voxcpm, soundfile, PyTorch CUDA)を導入する。
        await progress(0.2, "依存関係(voxcpm / PyTorch CUDA)を導入中… 数分かかります")
        await envman.pip_install(
            engine_id,
            self._spec.pip_packages,
            self._spec.extra_index_urls,
            lambda line: progress(0.5, line),
            torch_backend=self._spec.torch_backend,
        )

        # 3) モデルを事前ダウンロードする(HFキャッシュ)。
        from huggingface_hub import snapshot_download

        repos = self._spec.hf_repos
        for index, repo in enumerate(repos):
            base = 0.8 + (0.15 * index / max(1, len(repos)))
            await progress(base, f"{repo} をダウンロード中…")
            # engine_root 配下の専用キャッシュへ落とす(アンインストールで完全回収するため)。
            await asyncio.to_thread(
                snapshot_download, repo_id=repo, cache_dir=str(self._hf_cache_dir())
            )

        # 全段(venv作成・依存導入・モデルDL)完了後にマーカーを作成する。
        self._mark_installed()
        await progress(1.0, "インストールが完了しました。")
