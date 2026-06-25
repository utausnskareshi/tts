"""エンジンのインストール仕様とマニフェスト定義。

マニフェスト(``manifests/*.json``)は、UI表示用の ``EngineInfo`` と、
インストール手順を表す ``InstallSpec`` を束ねた ``EngineManifest`` で表現する。
``InstallSpec`` は実行形態ごとに異なるため、``kind`` で判別する判別共用体とする。
"""

from __future__ import annotations

from typing import Annotated, Literal, Union

from pydantic import BaseModel, Field

from .engine import EngineInfo


class AssetDownload(BaseModel):
    """ダウンロードする単一アセット(ZIP/インストーラ/モデル等)。"""

    url: str
    filename: str
    sha256: str | None = None  # 整合性検証用(任意)


class HttpInstallSpec(BaseModel):
    """ローカルHTTPサーバ型(VOICEVOX)のインストール仕様。"""

    kind: Literal["http_server"] = "http_server"
    downloads: list[AssetDownload] = []  # 公式エンジンの取得物
    host: str = "127.0.0.1"
    port: int
    start_command: list[str] = []  # 起動コマンド(実行ファイル+引数)
    health_path: str = "/version"  # 起動確認用エンドポイント


class PyWorkerInstallSpec(BaseModel):
    """独立uv環境のPythonワーカー型(Irodori/VoxCPM2)のインストール仕様。"""

    kind: Literal["py_worker"] = "py_worker"
    python_version: str = "3.12"
    pip_packages: list[str] = []  # venvへ導入するpip依存
    extra_index_urls: list[str] = []  # PyTorch(CUDA)等の追加index
    git_url: str | None = None  # gitから導入する場合
    git_ref: str | None = None
    hf_repos: list[str] = []  # 事前ダウンロードするHuggingFaceリポジトリ
    sync_extra: str | None = None  # `uv sync --extra X` の X(クローンしたリポジトリ用)
    port: int = 0  # ワーカーHTTPがlistenするローカルポート
    checkpoint: str | None = None  # 推論に使うモデルのHF ID/ローカルパス
    codec_repo: str | None = None  # コーデックのHF ID
    torch_backend: str | None = None  # uv --torch-backend(例: "auto","cu128")。CUDA torch導入用


class WslWorkerInstallSpec(BaseModel):
    """WSL2上で動作するワーカー型(ZONOS2)のインストール仕様。

    アプリ専用の WSL ディストロ(``distro_name``)を ``wsl --import`` で作成して使う。
    これにより他用途と共有しない隔離環境となり、アンインストール時に
    ``wsl --unregister`` で自分のディストロだけを安全・確実に削除できる。
    """

    kind: Literal["wsl_worker"] = "wsl_worker"
    distro: str = "Ubuntu"  # 後方互換: 旧来の共有ディストロ名(現在は未使用の保持値)
    distro_name: str = "TTSVoiceStudio-Zonos2"  # アプリ専用に import するディストロ名
    rootfs_url: str | None = None  # 専用ディストロ作成用 Ubuntu WSL rootfs(tar.gz)のURL
    rootfs_filename: str = "ubuntu-wsl.rootfs.tar.gz"  # ダウンロード時のローカルファイル名
    apt_packages: list[str] = []  # WSL内で apt 導入する前提パッケージ(build-essential 等)
    auto_cuda: bool = True  # CUDA Toolkit(nvidia-cuda-toolkit)も自動導入を試みるか
    git_url: str | None = None
    git_ref: str | None = None
    hf_repos: list[str] = []
    port: int = 0  # WSL内サーバがlistenするポート(Windowsからlocalhostで到達)
    checkpoint: str | None = None  # ZONOS2 のモデルID(--model-path)


# kind による判別共用体(pydantic v2のdiscriminated union)。
InstallSpec = Annotated[
    Union[HttpInstallSpec, PyWorkerInstallSpec, WslWorkerInstallSpec],
    Field(discriminator="kind"),
]


class EngineManifest(BaseModel):
    """エンジンの完全なマニフェスト(UI記述子 + インストール仕様)。"""

    info: EngineInfo
    install: InstallSpec
