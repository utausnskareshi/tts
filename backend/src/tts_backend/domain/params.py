"""エンジンのパラメータ定義(ケイパビリティ駆動UIの基礎)。

各TTSエンジンは自身が公開するパラメータを ``ParamSpec`` のリストとして宣言する。
フロントエンドはこの宣言から、簡単モード/詳細モードのコントロールを自動生成する。
"""

from __future__ import annotations

from enum import Enum

from pydantic import BaseModel

# パラメータが取りうる値の型。any は使わず、明示的な共用体で表現する。
ParamValue = float | int | bool | str


class ParamType(str, Enum):
    """UIコントロールの種別。"""

    FLOAT = "float"  # スライダ/数値(小数)
    INT = "int"  # スライダ/数値(整数)
    BOOL = "bool"  # トグル
    ENUM = "enum"  # ドロップダウン
    STRING = "string"  # 単一行テキスト
    TEXT = "text"  # 複数行テキスト(ボイスデザイン記述など)


class ParamGroup(str, Enum):
    """簡単モード/詳細モードのどちらに表示するか。"""

    SIMPLE = "simple"
    ADVANCED = "advanced"


class EnumOption(BaseModel):
    """ENUM型パラメータの選択肢。"""

    value: str
    label: str


class ParamSpec(BaseModel):
    """単一パラメータの仕様。"""

    key: str  # APIで送る際のキー
    label: str  # 表示名(日本語)
    type: ParamType
    group: ParamGroup = ParamGroup.ADVANCED
    default: ParamValue | None = None
    min: float | None = None  # 数値型の最小値
    max: float | None = None  # 数値型の最大値
    step: float | None = None  # 数値型のステップ
    options: list[EnumOption] | None = None  # ENUM型の選択肢
    unit: str | None = None  # 単位表示(例: "倍", "Hz")
    description: str | None = None  # ツールチップ等の説明
