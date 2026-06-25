"""アプリ全体の設定とパス解決を担うモジュール。

環境変数 ``TTS_`` プレフィックスで上書き可能。デスクトップシェル(Tauri)から
バックエンドを起動する際に、ポートやデータディレクトリを環境変数で渡す想定。
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


def _default_data_dir() -> Path:
    """OSごとの既定データディレクトリを返す。

    Windowsでは ``%LOCALAPPDATA%`` 配下を用いる。未設定環境(テスト等)では
    カレントディレクトリ配下の ``.data`` にフォールバックする。
    """
    base = os.environ.get("LOCALAPPDATA")
    if base:
        return Path(base) / "TTSVoiceStudio"
    return Path.cwd() / ".data"


class Settings(BaseSettings):
    """バックエンドの実行時設定。

    すべての項目は環境変数(例: ``TTS_PORT``)で上書きできる。
    """

    model_config = SettingsConfigDict(env_prefix="TTS_", extra="ignore")

    # FastAPI が listen するローカルアドレス・ポート(デスクトップシェルと合わせる)。
    host: str = "127.0.0.1"
    port: int = 8769

    # 生成物・モデル・各エンジン環境を格納するルートディレクトリ。
    data_dir: Path = Field(default_factory=_default_data_dir)

    @property
    def engines_dir(self) -> Path:
        """各TTSエンジンの独立環境(uv venv)を格納するディレクトリ。"""
        return self.data_dir / "engines"

    @property
    def models_dir(self) -> Path:
        """ダウンロードしたモデル資産を格納するディレクトリ。"""
        return self.data_dir / "models"

    @property
    def outputs_dir(self) -> Path:
        """生成した音声ファイルを格納するディレクトリ。"""
        return self.data_dir / "outputs"

    @property
    def wsl_dir(self) -> Path:
        """アプリ専用WSLディストロ(ext4.vhdx)の格納先。

        data_dir 配下に置くことで、アンインストール時の data_dir 一括削除
        (NSIS フック)に連動して VHDX も回収される。
        """
        return self.data_dir / "wsl"

    @property
    def imports_dir(self) -> Path:
        """音声編集で取り込んだ外部音声ファイルの格納先。"""
        return self.data_dir / "imports"

    @property
    def db_path(self) -> Path:
        """出力ライブラリのSQLite DBファイルパス。"""
        return self.data_dir / "library.db"

    def ensure_dirs(self) -> None:
        """必要なディレクトリ群を作成する(冪等)。"""
        for directory in (
            self.data_dir,
            self.engines_dir,
            self.models_dir,
            self.outputs_dir,
            self.wsl_dir,
            self.imports_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)


@lru_cache
def get_settings() -> Settings:
    """設定のシングルトンを返す(プロセス内キャッシュ)。"""
    return Settings()
