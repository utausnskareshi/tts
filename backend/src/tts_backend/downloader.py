"""モデル/アセットのダウンロード管理。

HuggingFace リポジトリと直接URLの両方に対応し、進捗を通知する。
ダウンロード済みアセットは ``models_dir/<engine_id>/`` に格納し、完全オフラインで
利用できる(初回ダウンロード後はネットワーク不要)。
"""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import Awaitable, Callable
from functools import lru_cache
from pathlib import Path

import httpx

from .config import Settings, get_settings

# (完了割合 0.0-1.0, メッセージ) を受け取る進捗コールバック。
ProgressCallback = Callable[[float, str], Awaitable[None]]


class DownloadError(RuntimeError):
    """ダウンロード失敗を表す例外。"""


class Downloader:
    """モデル/アセットのダウンロードと削除を担う。"""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def model_dir(self, engine_id: str) -> Path:
        """エンジンのモデル格納ディレクトリ。"""
        return self._settings.models_dir / engine_id

    async def download_url(
        self,
        engine_id: str,
        url: str,
        filename: str,
        on_progress: ProgressCallback | None = None,
    ) -> Path:
        """単一URLをストリーミングダウンロードし、保存先パスを返す。

        一時ファイル(.part)へ書き出してから原子的にリネームする。低速・不安定なミラー
        (例: Ubuntu cloud-images の数百MB rootfs)でも完遂できるよう、HTTPエラー(接続/
        読取タイムアウト・途中切断)時は **HTTP Range で続きから再開** して数回リトライする。
        """
        dest_dir = self.model_dir(engine_id)
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / filename
        # 一時ファイル名は with_name で堅牢に組み立てる(拡張子の有無に依存しない)。
        tmp = dest.with_name(dest.name + ".part")
        # サーバが接続を保持したまま無応答(ストール)になっても永久ハングしないよう read/write/connect
        # タイムアウトを設ける。大容量DLを考慮し total(全体)タイムアウトは設けず、無応答検知に留める。
        # read は短めにして死んだ接続を早く検知し、リトライ(Range 再開)へ早く移れるようにする。
        timeout = httpx.Timeout(connect=30.0, read=120.0, write=300.0, pool=30.0)
        max_attempts = 4
        last_exc: httpx.HTTPError | None = None

        for attempt in range(max_attempts):
            # 既存の .part があれば続きから再開する(リトライ時の再DLを避ける)。
            resume_from = tmp.stat().st_size if tmp.exists() else 0
            headers = {"Range": f"bytes={resume_from}-"} if resume_from > 0 else {}
            try:
                async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
                    async with client.stream("GET", url, headers=headers) as resp:
                        # Range 要求に 416(範囲不正=.part が既に全体サイズ以上)なら、壊れている
                        # 可能性もあるため最初から取り直す(.part を破棄して次の試行へ)。
                        if resume_from > 0 and resp.status_code == 416:
                            tmp.unlink(missing_ok=True)
                            raise DownloadError("range-restart")  # 下の except で次試行へ
                        resp.raise_for_status()
                        # 206(部分)なら Content-Range の総サイズ、200(サーバが Range 無視)なら
                        # 全体を最初から書き直す(resume 無効化)。
                        if resp.status_code == 206:
                            content_range = resp.headers.get("content-range", "")
                            # Content-Range の末尾トークンが総サイズ。ただし RFC7233 上
                            # 総サイズ未確定('*')も正当で、その場合 int("*") は ValueError と
                            # なり except BaseException に落ちて .part 破棄+即 raise となり
                            # resume が中断する。数字のときのみ int 変換し、それ以外
                            # (総サイズ未確定 '*' 等)は total=0(進捗非表示)で続行する。
                            size_token = (
                                content_range.rsplit("/", 1)[-1] if "/" in content_range else ""
                            )
                            total = int(size_token) if size_token.isdigit() else 0
                            mode = "ab"
                        else:
                            total = int(resp.headers.get("content-length", 0))
                            resume_from = 0
                            mode = "wb"
                        downloaded = resume_from
                        with tmp.open(mode) as f:
                            async for chunk in resp.aiter_bytes(chunk_size=1024 * 256):
                                f.write(chunk)
                                downloaded += len(chunk)
                                if on_progress is not None and total > 0:
                                    await on_progress(downloaded / total, f"{filename} を取得中")
                tmp.replace(dest)  # 原子的に確定
                return dest
            except DownloadError:
                # 416 による取り直し指示。次の試行へ(.part は破棄済み)。
                continue
            except httpx.HTTPError as exc:
                # 接続/読取タイムアウト・途中切断など。.part は残し、次の試行で Range 再開する。
                # 例外メッセージが空になりがちな型(ReadTimeout 等)に備え、最終的に型名を併記する。
                last_exc = exc
                if attempt < max_attempts - 1:
                    await asyncio.sleep(2.0 * (attempt + 1))  # 指数的バックオフ(2,4,6秒)
                continue
            except BaseException:
                # HTTP 以外(OSError でのディスク書込失敗・replace 失敗・on_progress 例外・
                # CancelledError など)は再開で直らないため、.part 残骸を消して即送出する。
                tmp.unlink(missing_ok=True)
                raise

        # 全試行が失敗。.part を片付け、原因(型名+メッセージ)を明示して送出する。
        tmp.unlink(missing_ok=True)
        detail = f"{type(last_exc).__name__}: {last_exc}" if last_exc else "原因不明"
        raise DownloadError(
            f"ダウンロードに失敗しました: {url} ({detail})。"
            "ネットワークが不安定か、配布元(ミラー)が混雑している可能性があります。"
            "時間をおいて再度お試しください。"
        ) from last_exc

    def remove(self, engine_id: str) -> None:
        """エンジンのモデルを削除し、ディスクを回収する。"""
        target = self.model_dir(engine_id)
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)

    def disk_usage(self, engine_id: str) -> int:
        """モデルディレクトリの占有容量(バイト)を概算する。"""
        root = self.model_dir(engine_id)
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


@lru_cache
def get_downloader() -> Downloader:
    """ダウンローダのシングルトンを返す。"""
    return Downloader(get_settings())
