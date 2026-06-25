"""パラメータ値の型強制(coercion)ユーティリティ。

リクエスト/JSON 由来のパラメータは、本来 bool であっても文字列 ("false"/"0" 等) や
数値で渡ってくることがある。Python の素の ``bool("false")`` は非空文字列のため True に
なってしまうため、こうした値を安全に真偽へ解釈する共通関数をここに集約する。

editor.py(パッケージ直下)と adapters/* の双方から import できるよう、特定の層に
依存しない中立なモジュールとして配置する。
"""

from __future__ import annotations

# 文字列として渡された真偽の語彙。strip().lower() 済みの値と突き合わせる。
# 重要: このトークン集合と coerce_bool の分岐ロジックは、独立 uv venv で動く各ワーカー
# (workers/voxcpm_worker.py・workers/irodori_worker.py)のローカル _as_bool に
# 同一実装として複製されている(ワーカーは tts_backend を import できないため共有不可)。
# ここを変更したら、両ワーカーの _as_bool も必ず同じ契約へ同期すること。
_TRUE_TOKENS = frozenset({"true", "1", "yes", "on"})
_FALSE_TOKENS = frozenset({"false", "0", "no", "off", ""})


def coerce_bool(value: object, default: bool) -> bool:
    """パラメータを bool として安全に解釈する。

    JSON/再生成由来で文字列 ("false"/"0" 等) や数値が渡っても正しく解釈する。
    素の ``bool("false")`` は非空文字列のため True になってしまうため、文字列は
    明示的に真偽の語彙で判定する。解釈不能な値は ``default`` を返す。

    - bool      → そのまま(bool は int の派生型のため、必ず int/float より先に判定する)
    - int/float → ``bool(value)``(0 のみ False。NaN/Infinity も非0扱いで True になる点に注意)
    - str       → strip().lower() が真偽語彙(_TRUE_TOKENS/_FALSE_TOKENS)に一致すれば
                  対応する真偽。真偽語彙以外の文字列(数値文字列 "2" 等を含む)は数値解釈
                  せず ``default`` を返す(int の ``bool()`` とは非対称になる)。
    - その他     → ``default``
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        v = value.strip().lower()
        if v in _TRUE_TOKENS:
            return True
        if v in _FALSE_TOKENS:
            return False
    return default
