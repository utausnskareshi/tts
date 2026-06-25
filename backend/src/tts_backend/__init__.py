"""TTS Voice Studio バックエンドパッケージ。

各TTSエンジン(VOICEVOX, Irodori-TTS, VoxCPM2, ZONOS2)を
統合管理するオーケストレーション層を提供する。
"""

import os
import sys

# HuggingFace Hub のキャッシュは既定で blobs→snapshots をシンボリックリンクで張るが、Windows で
# 開発者モードOFF・非管理者だと os.symlink が WinError 1314(特権不足)で失敗する。さらに
# snapshot_download は複数ファイルを並列取得するため、huggingface_hub の are_symlinks_supported が
# 「対応可否テスト」完了前に楽観的に True をキャッシュし、別スレッドがその瞬間 True を読んで
# os.symlink を試み 1314 になるレースがある。HF_HUB_DISABLE_SYMLINKS=1 を立てると同関数が即 False を
# 返し常にコピーへフォールバックするため、このレース/特権エラーを根絶できる。
# 重要: huggingface_hub の import 前(=この最初期)に設定する必要がある(定数は import 時に env を読む)。
if sys.platform == "win32":
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS", "1")

__version__ = "1.0.0"
