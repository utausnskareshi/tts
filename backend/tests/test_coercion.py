"""``tts_backend.coercion.coerce_bool`` の契約を固定する回帰テスト。

真偽値ハードニング(JSON 由来の "false"/"0" 等を素の bool() で誤判定しない)の
中核ロジックを golden として固定する。特に以下の縁を回帰から守る:
  - bool は int の派生型のため、bool 判定を int/float より先に行う順序依存
  - 真偽語彙以外の文字列(数値文字列 "2" 等)は数値解釈せず default に倒れる非対称
  - 解釈不能な型(None/list/dict)は default に倒れる

加えて、独立 venv 制約のため複製されている各ワーカーのローカル ``_as_bool`` が
``coerce_bool`` と同一契約を保っている(ドリフトしていない)ことも検証する。
"""

from __future__ import annotations

import math
import os
import re
import tempfile
from pathlib import Path
from typing import Callable

# tts_backend パッケージ import 前にデータディレクトリを一時領域へ向ける(副作用回避)。
os.environ.setdefault("TTS_DATA_DIR", tempfile.mkdtemp(prefix="tts_test_"))

import pytest

from tts_backend.coercion import coerce_bool

# --- coerce_bool 単体: 真偽透過・数値・文字列・default フォールバック ---


def test_real_bool_passes_through() -> None:
    """実 bool は default に関わらずそのまま返る(bool が int 派生である順序依存を固定)。"""
    assert coerce_bool(True, False) is True
    assert coerce_bool(False, True) is False


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, False),
        (1, True),
        (5, True),
        (-1, True),
        (0.0, False),
        (1.5, True),
        # NaN/Infinity は Python の bool() 規則により非0扱いで True になる。
        (float("nan"), True),
        (float("inf"), True),
        (float("-inf"), True),
    ],
)
def test_numeric_uses_python_bool(value: float, expected: bool) -> None:
    """int/float は bool(value)(0 のみ False、nan/inf は True)。default に依存しない。"""
    assert coerce_bool(value, True) is expected
    assert coerce_bool(value, False) is expected


@pytest.mark.parametrize(
    "value",
    ["true", "True", "TRUE", " true ", "True\n", "1", "yes", "YES", "on"],
)
def test_truthy_strings(value: str) -> None:
    """真の語彙(前後空白・大文字小文字を正規化)は default に関わらず True。"""
    assert coerce_bool(value, False) is True
    assert coerce_bool(value, True) is True


@pytest.mark.parametrize(
    "value",
    ["false", "False", "FALSE", " false ", "0", "no", "NO", "off", ""],
)
def test_falsy_strings(value: str) -> None:
    """偽の語彙(空文字含む)は default に関わらず False。"""
    assert coerce_bool(value, True) is False
    assert coerce_bool(value, False) is False


@pytest.mark.parametrize("value", ["2", "-1", "0.0", "1.5", "maybe", "はい", "y", "t"])
def test_non_vocabulary_strings_fall_to_default(value: str) -> None:
    """真偽語彙以外の文字列(数値文字列含む)は数値解釈せず default に倒れる。

    int の 2 は bool(2)==True だが、文字列 "2" は default 依存になる非対称を固定する。
    """
    assert coerce_bool(value, True) is True
    assert coerce_bool(value, False) is False


def test_numeric_string_vs_int_asymmetry() -> None:
    """数値型と数値文字列の非対称(契約)を明示的に固定する。"""
    assert coerce_bool(2, False) is True  # int は bool() で True
    assert coerce_bool("2", False) is False  # 文字列 "2" は語彙外 → default


@pytest.mark.parametrize("value", [None, [], [1], {}, {"a": 1}, (1, 2), object()])
def test_unsupported_types_fall_to_default(value: object) -> None:
    """bool/int/float/str 以外の型は default を返す。"""
    assert coerce_bool(value, True) is True
    assert coerce_bool(value, False) is False


# --- ワーカー複製のパリティ検証(coerce_bool との契約一致を担保) ---

_WORKERS_DIR = Path(__file__).resolve().parent.parent / "src" / "tts_backend" / "workers"


def _extract_worker_as_bool(filename: str) -> Callable[[object, bool], bool]:
    """ワーカー実ソースから ``_as_bool`` 定義のみを抽出して exec する。

    ワーカーは soundfile/voxcpm 等エンジン専用依存をトップレベルで import するため
    モジュールごとは import できない。関数定義部分だけを切り出して評価する。
    """
    src = (_WORKERS_DIR / filename).read_text(encoding="utf-8")
    match = re.search(r"\ndef _as_bool\(.*?(?=\n(?:def |class )|\Z)", src, re.DOTALL)
    assert match is not None, f"{filename} から _as_bool を抽出できませんでした。"
    namespace: dict[str, object] = {}
    exec(match.group(0), namespace)  # noqa: S102 (抽出した純標準ライブラリ関数の評価)
    fn = namespace["_as_bool"]
    assert callable(fn)
    return fn  # type: ignore[return-value]


# coerce_bool と突き合わせる入力マトリクス(全分岐を網羅)。
_PARITY_VALUES: list[object] = [
    True,
    False,
    0,
    1,
    -1,
    0.0,
    1.5,
    math.nan,
    math.inf,
    "true",
    "True",
    " false ",
    "1",
    "0",
    "yes",
    "off",
    "",
    "2",
    "maybe",
    None,
    [1],
    {"a": 1},
    (1,),
]


@pytest.mark.parametrize("filename", ["voxcpm_worker.py", "irodori_worker.py"])
def test_worker_as_bool_matches_coerce_bool(filename: str) -> None:
    """各ワーカーのローカル _as_bool が coerce_bool と全入力で一致する(ドリフト検出)。"""
    worker_fn = _extract_worker_as_bool(filename)
    for value in _PARITY_VALUES:
        for default in (True, False):
            assert worker_fn(value, default) == coerce_bool(value, default), (
                f"{filename}: 入力 {value!r}/default={default} で coerce_bool と不一致"
            )
