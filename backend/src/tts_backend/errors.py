"""アプリ共通の例外定義。"""

from __future__ import annotations


class EngineError(RuntimeError):
    """エンジン操作の想定内エラー(未起動・入力不備・削除不可など)。

    API層ではこの例外を捕捉し、HTTP 400 として分かりやすいメッセージを返す。
    予期しないバグ(その他の例外)とは区別する。
    """
