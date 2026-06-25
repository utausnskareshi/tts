"""VOICEVOX ENGINE(単体)の自動ダウンロード・展開・起動・停止。

VOICEVOX は GUI エディタ(公式インストーラ)とは別に「VOICEVOX ENGINE」が単体配布されており
(GitHub: VOICEVOX/voicevox_engine の Releases)、これが本アプリの通信相手(:50021 の HTTP API)
そのものである。本モジュールは利用者が選んだ版(CPU/GPU)を GitHub から取得し、7z を展開して
``run.exe`` を**バックエンドの子プロセス**として起動・停止する(アプリ終了時はバックエンドの
プロセスツリー停止で一緒に片付く)。

配布物は分割7z(例: ``...7z.001`` / ``...7z.002``)で、展開には ``py7zr`` + ``multivolumefile`` を用いる
(Windows標準ツールは7z非対応のため)。重い依存は実際の展開時のみ遅延importする。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import shutil
import subprocess
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from .config import get_settings
from .errors import EngineError
from .registry import registry

logger = logging.getLogger("tts_backend")


class AlreadyInstallingError(EngineError):
    """VOICEVOX セットアップが既に実行中のときに送出する(二重起動検知)。

    並行2要求のうち後発タスクがこれを受け取る。呼び出し側(API)はこの型を捕捉し、
    先発タスクの進行中 setup_state を error で上書きしないこと(正常進行を潰さないため)。
    """

# 進捗コールバック (0.0-1.0, メッセージ)。
ProgressCallback = Callable[[float, str], Awaitable[None]]

REPO = "VOICEVOX/voicevox_engine"
RELEASES_API = f"https://api.github.com/repos/{REPO}/releases/latest"

# 分割7zパートの命名(例: voicevox_engine-windows-cpu-0.25.2.7z.001)。
_PART_RE = re.compile(r"\.7z\.(\d{3})$")


@dataclass(frozen=True)
class Variant:
    """ダウンロード版の定義。"""

    key: str  # "cpu" / "gpu"
    asset_match: str  # アセット名に含まれるOS/版識別子(windows-{これ}-)
    use_gpu: bool  # run.exe に --use_gpu を渡すか
    label: str


VARIANTS: dict[str, Variant] = {
    "cpu": Variant("cpu", "cpu", False, "CPU版"),
    "gpu": Variant("gpu", "nvidia", True, "GPU版(NVIDIA)"),
}


@dataclass
class Asset:
    """GitHub リリースアセット(必要分のみ)。"""

    name: str
    url: str
    size: int


@dataclass
class SetupState:
    """セットアップ進捗(UI ポーリング用の単一状態)。"""

    phase: str = "idle"  # idle | resolving | downloading | extracting | done | error
    progress: float = 0.0  # 0.0-1.0
    message: str = ""
    variant: str | None = None
    error: str | None = None


def _base_dir() -> Path:
    return get_settings().data_dir / "voicevox"


def _dl_dir() -> Path:
    return _base_dir() / "dl"


def _engine_dir() -> Path:
    return _base_dir() / "engine"


def _marker() -> Path:
    """導入済み版を記録するファイル(中身は variant キー)。"""
    return _base_dir() / "variant.txt"


def build_run_command(run_exe: Path, use_gpu: bool, host: str, port: int) -> list[str]:
    """run.exe の起動コマンドを組み立てる(テスト容易化のため分離)。

    VOICEVOX ENGINE の run.exe は ``--use_gpu`` を「フラグ」として受け付ける(値なし)。
    ``--no-use_gpu`` という引数は存在せず、渡すと "unrecognized arguments" で即終了する。
    したがって GPU 版のみ ``--use_gpu`` を付け、CPU 版は何も付けない(= CPU 実行)。
    """
    cmd = [str(run_exe), "--host", host, "--port", str(port)]
    if use_gpu:
        cmd.append("--use_gpu")
    return cmd


def find_run_exe() -> Path | None:
    """展開済みツリーから ``run.exe`` を探す(無ければ None)。"""
    root = _engine_dir()
    if not root.exists():
        return None
    # PyInstaller onedir 構成。トップ近くにある run.exe を採用する。
    candidates = sorted(root.rglob("run.exe"), key=lambda p: len(p.parts))
    return candidates[0] if candidates else None


def is_installed() -> bool:
    """エンジンが展開済み(run.exe 存在)か。"""
    return find_run_exe() is not None


def installed_variant() -> str | None:
    """導入済み版(cpu/gpu)。未導入なら None。"""
    m = _marker()
    if not m.is_file():
        return None
    try:
        v = m.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return v if v in VARIANTS else None


def _engine_host_port() -> tuple[str, int, str]:
    """VOICEVOX マニフェストから host/port/health_path を取得する(単一の真実源)。"""
    from .domain.install import HttpInstallSpec

    spec = registry.get_manifest("voicevox").install
    if isinstance(spec, HttpInstallSpec):
        return spec.host, spec.port, spec.health_path
    return "127.0.0.1", 50021, "/version"


async def resolve_parts(variant: str) -> list[Asset]:
    """最新リリースから、指定版の分割7zパートを番号順に解決する。

    バージョン差・分割数の変化に追従するため URL を固定せず、GitHub API で都度解決する。
    """
    v = VARIANTS.get(variant)
    if v is None:
        raise ValueError(f"不明な版です: {variant}")
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=30.0) as client:
            resp = await client.get(RELEASES_API, headers={"Accept": "application/vnd.github+json"})
            resp.raise_for_status()
            data = resp.json()
    except httpx.HTTPError as exc:
        raise RuntimeError(f"VOICEVOX のリリース情報を取得できませんでした: {exc}") from exc
    except json.JSONDecodeError as exc:
        # 非JSON応答(HTMLエラーページ・レート制限・切り詰め等)を意味ある日本語にする
        # (素の "Expecting value: ..." を利用者に見せない)。
        raise RuntimeError(
            "VOICEVOX のリリース情報の解析に失敗しました(GitHub から想定外の応答)。"
        ) from exc
    needle = f"windows-{v.asset_match}-"
    parts: list[Asset] = []
    for a in data.get("assets", []):
        name = str(a.get("name", ""))
        if needle in name and _PART_RE.search(name):
            parts.append(
                Asset(name=name, url=str(a.get("browser_download_url", "")), size=int(a.get("size", 0)))
            )
    if not parts:
        raise RuntimeError(
            f"VOICEVOX {v.label} の配布アセットが見つかりませんでした(リリース形式が変わった可能性)。"
        )
    # ".7z.001", ".7z.002" の番号で昇順に並べる。
    parts.sort(key=lambda a: int(_PART_RE.search(a.name).group(1)))  # type: ignore[union-attr]
    return parts


async def _download_part(client: httpx.AsyncClient, asset: Asset, dest: Path, on_bytes: Callable[[int], Awaitable[None]]) -> None:
    """1パートをストリーミング取得する。完全サイズで既存ならスキップ(再開耐性)。"""
    if dest.is_file() and asset.size > 0 and dest.stat().st_size == asset.size:
        await on_bytes(asset.size)  # 既存分を進捗に加算
        return
    tmp = dest.with_name(dest.name + ".part")
    try:
        async with client.stream("GET", asset.url) as resp:
            resp.raise_for_status()
            with tmp.open("wb") as f:
                async for chunk in resp.aiter_bytes(chunk_size=1024 * 512):
                    f.write(chunk)
                    await on_bytes(len(chunk))
        tmp.replace(dest)  # 成功時のみ確定
    except BaseException:
        # 途中失敗(ReadTimeout・切断・キャンセル等)で部分DLの .part 断片を残さない
        # (別 variant 切替やアセット名変化で孤児 .part が disk_usage に計上されるのを防ぐ)。
        tmp.unlink(missing_ok=True)
        raise


def _extract_7z(parts: list[Path], target: Path) -> None:
    """分割7z(parts[0] が ``....7z.001``)を target へ展開する(同期・別スレッド実行前提)。

    ``py7zr`` / ``multivolumefile`` は重いので遅延importする。未導入なら明確なエラーにする。
    """
    try:
        import multivolumefile
        import py7zr
    except ImportError as exc:  # 多層: deps に含めるが念のため
        raise RuntimeError(
            "7z 展開ライブラリ(py7zr / multivolumefile)が見つかりません。アプリの再インストールが必要です。"
        ) from exc
    # multivolumefile は "{base}.001" 形式を想定する。parts[0] 名から ".001" を取り除いた base を渡す。
    base = parts[0].with_suffix("")  # "....7z.001" -> "....7z"
    if target.exists():
        shutil.rmtree(target, ignore_errors=True)
    target.mkdir(parents=True, exist_ok=True)
    with multivolumefile.open(str(base), mode="rb") as mv:
        with py7zr.SevenZipFile(mv, mode="r") as archive:
            archive.extractall(path=str(target))


async def download_and_extract(variant: str, on_progress: ProgressCallback) -> Path:
    """指定版をダウンロードして展開し、run.exe のパスを返す。

    進捗配分: ダウンロード 0.0-0.85、展開 0.85-1.0。
    """
    v = VARIANTS.get(variant)
    if v is None:
        raise ValueError(f"不明な版です: {variant}")
    await on_progress(0.0, "リリース情報を確認中…")
    parts = await resolve_parts(variant)
    total_bytes = sum(p.size for p in parts) or 1
    _dl_dir().mkdir(parents=True, exist_ok=True)

    downloaded = 0
    last_emit = -1.0

    async def on_bytes(n: int) -> None:
        nonlocal downloaded, last_emit
        downloaded += n
        frac = 0.85 * min(1.0, downloaded / total_bytes)
        # 進捗通知は1%刻みに間引く(WS/ポーリング負荷とログ過多を避ける)。
        if frac - last_emit >= 0.01:
            last_emit = frac
            mb = downloaded / (1024 * 1024)
            total_mb = total_bytes / (1024 * 1024)
            await on_progress(frac, f"ダウンロード中… {mb:.0f}/{total_mb:.0f} MB")

    local_parts: list[Path] = []
    # 巨大DLでも途中のサイレント断(スリープ復帰・無線断・経路消失)を検知する。read は長めだが
    # 無限にはしない(120秒間1バイトも来なければ実質ソケット死=ReadTimeout を送出)。これにより
    # install() の except で setup_state.error に記録され、UI ポーリングが phase=error で停止できる。
    # 転送が流れている間は read タイムアウトはチャンク毎にリセットされるため正常DLは妨げない。
    timeout = httpx.Timeout(None, connect=30.0, read=120.0, write=60.0)
    async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
        for asset in parts:
            dest = _dl_dir() / asset.name
            await _download_part(client, asset, dest, on_bytes)
            local_parts.append(dest)

    await on_progress(0.85, "展開中…(数分かかる場合があります)")
    # py7zr 展開は同期・CPU/IO重のため別スレッドへ逃がす(イベントループを塞がない)。
    await asyncio.to_thread(_extract_7z, local_parts, _engine_dir())

    run_exe = find_run_exe()
    if run_exe is None:
        raise RuntimeError("展開後に run.exe が見つかりませんでした(配布物の構造が想定と異なります)。")
    # 導入版を記録し、展開済みなのでダウンロード済み7zは破棄してディスクを回収する。
    _base_dir().mkdir(parents=True, exist_ok=True)
    _marker().write_text(variant, encoding="utf-8")
    shutil.rmtree(_dl_dir(), ignore_errors=True)
    await on_progress(1.0, f"VOICEVOX {v.label} の準備ができました。")
    return run_exe


def remove() -> None:
    """展開済みエンジンとダウンロードを削除する。"""
    shutil.rmtree(_base_dir(), ignore_errors=True)


def disk_usage() -> int:
    """VOICEVOX エンジンの占有容量(バイト)を概算する。"""
    root = _base_dir()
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


class VoicevoxProcess:
    """run.exe を子プロセスとして起動・停止する管理。"""

    def __init__(self) -> None:
        self._proc: subprocess.Popen[bytes] | None = None
        self._log: object | None = None  # run.exe の出力ログハンドル(IO[bytes])

    def is_running(self) -> bool:
        """プロセスが生存しているか(本アプリが起動したものに限る)。"""
        return self._proc is not None and self._proc.poll() is None

    def start(self) -> None:
        """導入済みエンジンを起動する。既に起動済みなら何もしない。"""
        if self.is_running():
            return
        # 前回プロセスが stop() を経ずに死んだ(bind失敗/AV隔離/OOM等)場合、self._log に
        # 旧 run.log ハンドルが残ったまま再度 start() されうる。新ハンドルで上書きする前に
        # 残存ハンドルを閉じることで、再起動時の旧 run.log ハンドルのリーク/累積を防ぐ
        # (stop() と同じ contextlib.suppress(OSError) パターンで安全に閉じる)。
        if self._log is not None:
            with contextlib.suppress(OSError):
                self._log.close()  # type: ignore[attr-defined]
            self._log = None
        run_exe = find_run_exe()
        if run_exe is None:
            from .errors import EngineError

            raise EngineError("VOICEVOX エンジンが未導入です。先にダウンロードしてください。")
        variant = installed_variant()
        if variant is None:
            # marker(variant.txt)が欠落/破損。GPU版を CPU モードで黙って動かすと「遅いが動く」
            # 状態になり原因に気づきにくいため、握りつぶさず警告を出した上で安全側(CPU)で起動する。
            logger.warning(
                "VOICEVOX の導入版(variant.txt)を判別できませんでした。CPU モードで起動します。"
                "GPU 版を導入したのに遅い場合は、ダウンロード管理から再セットアップしてください。"
            )
            variant = "cpu"
        use_gpu = VARIANTS[variant].use_gpu
        host, port, _ = _engine_host_port()
        cmd = build_run_command(run_exe, use_gpu, host, port)
        # Windows ではコンソール窓を出さない。run.exe の作業ディレクトリは自身の場所にする。
        creationflags = 0x0800_0000 if sys.platform == "win32" else 0  # CREATE_NO_WINDOW
        # run.exe の出力は DEVNULL で捨てず run.log に保存する。起動失敗・到達不可(到達待ち
        # タイムアウト)時に bind 失敗・依存欠落(VCランタイム等)・ポート競合などの原因を追えるようにする。
        log_path = _base_dir() / "run.log"
        try:
            _base_dir().mkdir(parents=True, exist_ok=True)
            log = open(log_path, "ab")  # noqa: SIM115 (プロセス寿命と同じ)
        except OSError:
            log = None  # ログを開けなくても起動自体は妨げない
        try:
            self._proc = subprocess.Popen(  # noqa: S603
                cmd,
                cwd=str(run_exe.parent),
                stdout=log or subprocess.DEVNULL,
                stderr=subprocess.STDOUT if log else subprocess.DEVNULL,
                creationflags=creationflags,
            )
            self._log = log
        except OSError as exc:
            if log is not None:
                log.close()
            # run.exe の起動失敗(実行不可・権限・破損・AV隔離等)を握りつぶさず意味あるエラーへ。
            # /start 経由なら 400 に正規化される。
            from .errors import EngineError

            raise EngineError(
                f"VOICEVOX エンジンの起動に失敗しました: {exc}(ログ: {log_path})。ファイルが破損"
                "している可能性があります。ダウンロード管理から再セットアップしてください。"
            ) from exc

    def stop(self) -> None:
        """起動したエンジンを子孫ごと停止する。"""
        proc = self._proc
        self._proc = None
        log = self._log
        self._log = None
        if log is not None:
            with contextlib.suppress(OSError):
                log.close()  # type: ignore[attr-defined]
        if proc is None or proc.poll() is not None:
            return
        if sys.platform == "win32":
            # 孫プロセスを含むツリーごと停止する(run.exe はワーカーを spawn しうる)。
            subprocess.run(  # noqa: S603
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],  # noqa: S607
                creationflags=0x0800_0000,
                capture_output=True,
            )
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


# プロセス内シングルトン。
voicevox_process = VoicevoxProcess()

# セットアップ進捗の単一状態(UI ポーリング用)。
setup_state = SetupState()
_install_lock = asyncio.Lock()


def is_installing() -> bool:
    return _install_lock.locked()


async def install(variant: str) -> None:
    """指定版をダウンロード・展開する(進捗は ``setup_state`` に反映)。

    二重実行は ``_install_lock`` で防ぐ。完了後の起動は呼び出し側(API)で行う。
    """
    if variant not in VARIANTS:
        from .errors import EngineError

        raise EngineError(f"不明な版です: {variant}")
    if _install_lock.locked():
        # 専用型で送出し、API 側が進行中状態を error 上書きしない判別を可能にする。
        raise AlreadyInstallingError("VOICEVOX のセットアップが既に実行中です。")
    async with _install_lock:
        setup_state.phase = "downloading"
        setup_state.progress = 0.0
        setup_state.variant = variant
        setup_state.error = None
        setup_state.message = "開始中…"

        async def progress(frac: float, msg: str) -> None:
            setup_state.progress = frac
            setup_state.message = msg
            setup_state.phase = "extracting" if frac >= 0.85 and frac < 1.0 else setup_state.phase

        try:
            await download_and_extract(variant, progress)
            setup_state.phase = "done"
            setup_state.progress = 1.0
            setup_state.message = "完了"
        except Exception as exc:  # noqa: BLE001 - 失敗は state に記録しUIへ通知(握りつぶさない)
            setup_state.phase = "error"
            setup_state.error = str(exc)
            setup_state.message = "セットアップに失敗しました"
            raise
