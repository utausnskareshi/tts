"""uv ベースの環境マネージャ。

py_worker 型エンジン(Irodori/VoxCPM2)のために、エンジンごとに独立した
uv 仮想環境を作成・削除する。各エンジンの依存衝突(torch/CUDAバージョン差)を
完全に分離することが目的。
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import sys
from collections.abc import Awaitable, Callable
from functools import lru_cache
from pathlib import Path

from .config import Settings, get_settings

# サブプロセスの出力1行を受け取るコールバック(進捗表示用)。
LineCallback = Callable[[str], Awaitable[None]]


class EnvCommandError(RuntimeError):
    """uv コマンドが失敗したことを表す例外。"""


class EnvManager:
    """エンジン専用の uv 仮想環境を管理する。"""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def engine_dir(self, engine_id: str) -> Path:
        """エンジンの環境一式を格納するディレクトリ。"""
        return self._settings.engines_dir / engine_id

    def venv_dir(self, engine_id: str) -> Path:
        """エンジンの仮想環境(.venv)ディレクトリ。"""
        return self.engine_dir(engine_id) / ".venv"

    def python_exe(self, engine_id: str) -> Path:
        """仮想環境内の python 実行ファイルのパス(OS差を吸収)。"""
        venv = self.venv_dir(engine_id)
        if sys.platform == "win32":
            return venv / "Scripts" / "python.exe"
        return venv / "bin" / "python"

    def is_installed(self, engine_id: str) -> bool:
        """仮想環境の python が存在するか。"""
        return self.python_exe(engine_id).exists()

    def disk_usage(self, engine_id: str) -> int:
        """エンジンディレクトリの占有容量(バイト)を概算する。"""
        root = self.engine_dir(engine_id)
        if not root.exists():
            return 0
        total = 0
        for path in root.rglob("*"):
            if path.is_file():
                try:
                    total += path.stat().st_size
                except OSError:
                    # 一時的にアクセスできないファイルは無視する。
                    continue
        return total

    async def _run(self, args: list[str], on_line: LineCallback | None = None) -> None:
        """サブプロセスを実行し、標準出力/標準エラーを行単位で通知する。

        失敗時(終了コード != 0)は ``EnvCommandError`` を送出する。
        """
        # UV_LINK_MODE=copy: ハードリンク警告を避ける。
        # UV_HTTP_TIMEOUT=300: torch 等の大容量DLが低速/不安定回線で uv 既定の30秒HTTPタイムアウトに
        #   当たって失敗するのを防ぐ(VoxCPM2 等の導入失敗対策)。
        env = {**os.environ, "UV_LINK_MODE": "copy", "UV_HTTP_TIMEOUT": "300"}
        process = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=env,
        )
        tail: list[str] = []  # 失敗時に原因を示すため直近の出力(末尾のみ)を保持する
        try:
            assert process.stdout is not None
            async for raw in process.stdout:
                line = raw.decode("utf-8", errors="replace").rstrip()
                if line:
                    tail.append(line)
                    if len(tail) > 40:
                        del tail[0]
                    if on_line is not None:
                        await on_line(line)
            return_code = await process.wait()
            if return_code != 0:
                # exit code だけでは原因不明なため、uv の実出力(末尾)を併記する。
                detail = "\n".join(tail).strip()
                raise EnvCommandError(
                    f"コマンドが失敗しました(終了コード {return_code}): {' '.join(args)}"
                    + (f"\n--- 出力(末尾) ---\n{detail}" if detail else "")
                )
        finally:
            # on_line 例外・キャンセル時でも子プロセスを確実に回収する。
            if process.returncode is None:
                process.kill()
                with contextlib.suppress(ProcessLookupError):
                    await process.wait()

    async def create_venv(
        self,
        engine_id: str,
        python_version: str,
        on_line: LineCallback | None = None,
    ) -> None:
        """指定バージョンの Python で仮想環境を作成する。"""
        self.engine_dir(engine_id).mkdir(parents=True, exist_ok=True)
        await self._run(
            ["uv", "venv", str(self.venv_dir(engine_id)), "--python", python_version],
            on_line,
        )

    async def pip_install(
        self,
        engine_id: str,
        packages: list[str],
        extra_index_urls: list[str] | None = None,
        on_line: LineCallback | None = None,
        torch_backend: str | None = None,
    ) -> None:
        """仮想環境へ pip パッケージを導入する(CUDA index/torch-backend に対応)。"""
        if not packages:
            return
        args = ["uv", "pip", "install", "--python", str(self.python_exe(engine_id))]
        if torch_backend:
            # PyTorch系を適切なバックエンド(例: cu128 / auto)から取得する。
            args += ["--torch-backend", torch_backend]
        for url in extra_index_urls or []:
            args += ["--extra-index-url", url]
        if extra_index_urls:
            # 複数の index から最適なバージョンを選べるようにする。
            args += ["--index-strategy", "unsafe-best-match"]
        args += packages
        await self._run(args, on_line)

    async def install_git(
        self,
        engine_id: str,
        git_url: str,
        git_ref: str | None = None,
        on_line: LineCallback | None = None,
    ) -> None:
        """git リポジトリから直接インストールする。"""
        spec = f"git+{git_url}"
        if git_ref:
            spec += f"@{git_ref}"
        await self._run(
            ["uv", "pip", "install", "--python", str(self.python_exe(engine_id)), spec],
            on_line,
        )

    def remove(self, engine_id: str) -> None:
        """エンジンの環境ディレクトリを丸ごと削除し、ディスクを回収する。"""
        root = self.engine_dir(engine_id)
        if root.exists():
            shutil.rmtree(root, ignore_errors=True)


@lru_cache
def get_env_manager() -> EnvManager:
    """環境マネージャのシングルトンを返す。"""
    return EnvManager(get_settings())
