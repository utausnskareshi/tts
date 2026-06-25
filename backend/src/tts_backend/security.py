"""入力パスの安全性検証。

参照音声などクライアント由来のパスが、許可ディレクトリ(data_dir/refs)配下に
あることを保証し、任意ファイル読込(パストラバーサル)を防ぐ。
"""

from __future__ import annotations

from pathlib import Path

from .config import get_settings
from .errors import EngineError


def validate_reference_path(path: str) -> str:
    """参照音声パスが data_dir/refs 配下にあることを保証し、解決済みパスを返す。

    範囲外・不正なパスは ``EngineError`` を送出する(API層で400として返る)。
    """
    refs_dir = (get_settings().data_dir / "refs").resolve()
    try:
        resolved = Path(path).resolve()
    except (OSError, ValueError) as exc:
        # resolve() は不正パスで OSError だけでなく ValueError(NUL バイト埋め込み等)も送出しうる。
        # 両方を捕捉して EngineError に正規化し、呼び出し側(cleanup_reference の best-effort 等)の
        # 「EngineError のみ捕捉」コントラクトを満たす(素の ValueError が 500 で漏れるのを防ぐ)。
        raise EngineError("参照音声のパスが不正です。") from exc
    try:
        resolved.relative_to(refs_dir)
    except ValueError as exc:
        raise EngineError(
            "参照音声は許可されたディレクトリ(refs)配下のみ指定できます。"
        ) from exc
    return str(resolved)
