"""エンジン操作のオーケストレーション(高レベルサービス)。

レジストリ・環境マネージャ・ダウンローダ・VRAM管理・ライブラリ・音声後処理を
束ね、UIから呼ばれる高レベル操作(インストール/ロード/合成等)を提供する。
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import secrets
import unicodedata
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from itertools import groupby
from pathlib import Path

from .adapters.base import EngineAdapter, ProgressCallback
from .audio import concat_segments, get_duration, get_sample_rate, process_output
from .config import get_settings
from .dictionary import get_dictionary
from .domain.engine import EngineStatus, InstallState, RunState
from .domain.params import ParamSpec, ParamType, ParamValue
from .domain.synthesis import (
    BatchRequest,
    BatchResult,
    NarrateRequest,
    NarrateResult,
    NarrateSegment,
    SegmentTiming,
    SynthesisRequest,
    SynthesisResult,
)
from .domain.voice import Voice
from .errors import EngineError
from .library import LibraryItem, get_library
from .registry import registry
from .security import validate_reference_path
from .vram import load_manager

logger = logging.getLogger(__name__)


def _clamp_params(
    params: dict[str, ParamValue], specs: list[ParamSpec]
) -> dict[str, ParamValue]:
    """数値パラメータ(FLOAT/INT)をマニフェストの min/max に丸める(範囲外入力の安全網)。

    再生成やAPI直叩きで範囲外値(負の speedScale・巨大値など)が来ても、エンジン側で
    不可解な失敗や異常出力にならないよう、全エンジン共通でサービス層に一元集約してクランプする
    (アダプタ毎の重複実装を避ける)。単一ユーザのローカルアプリでは拒否より穏当なクランプを採る。
    bool/enum/string は対象外。対象キーが無い/値が数値でない場合はそのまま通す。変更が無ければ
    入力 dict をそのまま返す(呼び出し側で同一性により変更有無を判定できる)。
    """
    if not params:
        return params
    by_key = {s.key: s for s in specs}
    out: dict[str, ParamValue] = {}
    changed = False
    for key, value in params.items():
        spec = by_key.get(key)
        # bool は int のサブクラスのため明示的に除外する(トグルをクランプ対象にしない)。
        if (
            spec is not None
            and spec.type in (ParamType.FLOAT, ParamType.INT)
            and isinstance(value, (int, float))
            and not isinstance(value, bool)
        ):
            v = float(value)
            if not math.isfinite(v):
                # NaN/Inf は min/max 比較で救えない(NaN は両比較とも False、INT では int(round(NaN))
                # が ValueError→未捕捉500)。安全網として 既定値→min→0 の順で確定した有限値へ落とす。
                fb = (
                    spec.default
                    if isinstance(spec.default, (int, float)) and not isinstance(spec.default, bool)
                    else None
                )
                v = float(fb if fb is not None else (spec.min if spec.min is not None else 0.0))
            if spec.min is not None and v < spec.min:
                v = spec.min
            if spec.max is not None and v > spec.max:
                v = spec.max
            clamped: ParamValue = int(round(v)) if spec.type is ParamType.INT else v
            if clamped != value:
                changed = True
            out[key] = clamped
        else:
            out[key] = value
    return out if changed else params


# 自動分割合成: チャンク間に挟む無音(ms)。境界の種別に応じて間の長さを変える。
# 文末で切れた境界は自然な間、読点境界は短い間、語/文の途中(ハード分割)は最小限の間にする
# (一律150msだと、語の途中で割れた箇所に不自然な無音が入り「◯◯…(間)…△△」と一語が分断されるため)。
_SPLIT_GAP_MS = 150       # 文末(。．！？!?.…)境界の後の自然な間
_CLAUSE_GAP_MS = 80       # 読点(、，,)境界の後の短い間
_HARD_SPLIT_GAP_MS = 20   # 語/文の途中(ハード分割)の最小限の間
# 文末記号で文を区切る。全角/半角の句点・感嘆・疑問に加え、ASCIIピリオドは「直後が空白/改行のとき」
# のみ文末とみなす(小数点 3.14 や U.S. の途中で割らない)。改行も文境界とみなす。
# これにより、英語ほか空白区切り言語(VoxCPM2/ZONOS2 が対応)の長文を語の途中で機械分割せずに済む。
_SENTENCE_BOUNDARY = re.compile(r"(?<=[。．！？!?])|(?<=\.)(?=\s)|\n")
# 1文が長すぎる場合の二次分割(読点)。
_CLAUSE_BOUNDARY = re.compile(r"(?<=[、，,])")
# チャンク結合時、直前がこれで終わるなら区切りを補わない句読点集合(=全角/日本語の句読点のみ)。
# 日本語は語間に空白を置かないため、これらで終わる断片は密着させて自然。これら以外(改行/空白由来で
# 句読点なしに切れた断片や、ASCII の . , ! ? で終わる英文)を結合する際は、語/文の密着
# (例: "verse"+"Second"→"verseSecond"、"dog."+"The"→"dog.The")を防ぐため半角スペースを挟む。
_PUNCT_END_CHARS = "。．！？、，…"
# チャンク末尾の文字から「直後に挟む無音(ms)」を決めるための分類集合。
_SENTENCE_END_CHARS = "。．！？!?.…"
_CLAUSE_END_CHARS = "、，,"
# 末尾チャンクがこれ未満なら直前チャンクへ吸収する。小型TTSは最小音声長(約1秒)付近の極短入力で
# 出力が弱く/不安定になることがあるため、文末記号が密に連続するテキストで生じる極短の残余チャンクを
# 隣接へまとめて品質低下を避ける。
_MIN_TAIL_CHARS = 10


def _is_cjk(ch: str) -> bool:
    """文字が CJK(日本語/中国語など、語間に空白を置かない言語)系かを判定する。

    チャンク結合時の区切り(空白)挿入要否の判定に使う。ひらがな/カタカナ/漢字/全角記号などを含む。
    """
    if not ch:
        return False
    o = ord(ch)
    return (
        0x3000 <= o <= 0x303F  # CJK 記号・句読点(。、「」…等)
        or 0x3040 <= o <= 0x30FF  # ひらがな・カタカナ
        or 0x31F0 <= o <= 0x31FF  # カタカナ拡張
        or 0x3400 <= o <= 0x4DBF  # CJK 統合漢字 拡張A
        or 0x4E00 <= o <= 0x9FFF  # CJK 統合漢字
        or 0xF900 <= o <= 0xFAFF  # CJK 互換漢字
        or 0xFF00 <= o <= 0xFFEF  # 全角・半角形(！？．，等)
    )


def _is_emoji_marker(ch: str) -> bool:
    """文字が絵文字(スタイル・感情マーカー)系かを判定する(チャンク結合時の空白挿入抑止に使う)。

    _is_cjk はアストラル面の絵文字(U+1F000 以上)を非CJK扱いするため、絵文字で終わる/始まる断片の
    結合で _join_sep が不要な半角スペースを挟みうる。それを防ぐため、絵文字本体・記号・異体字
    セレクタ・ZWJ を広めに拾う(Irodori 公式パレットの絵文字を網羅)。
    """
    if not ch:
        return False
    o = ord(ch)
    return (
        0x1F000 <= o <= 0x1FAFF  # 絵文字本体(顔・手・物・記号の大半)
        or 0x2600 <= o <= 0x27BF  # その他記号・装飾記号(Misc Symbols / Dingbats)
        or 0x2300 <= o <= 0x23FF  # Misc Technical(U+23F8=一時停止 / U+23E9=早送り 等の再生記号)
        or 0x2B00 <= o <= 0x2BFF  # その他記号と矢印
        or o == 0x200D  # ZWJ(絵文字連結)
        or 0xFE00 <= o <= 0xFE0F  # 異体字セレクタ
    )


def _join_sep(prev_last: str, next_first: str) -> str:
    """チャンク結合時に断片間へ挟む区切り(""または半角スペース)を決める。

    空白は英語ほか「空白区切り言語」の語/文の密着(例: "verse"+"Second"→"verseSecond"、
    "dog."+"The"→"dog.The")を防ぐ目的。日本語/中国語(CJK)は語間に空白を置かないため、境界の
    どちらかが CJK か絵文字、直前が全角句読点(…含む)なら空白を挟まない(CJK文中や絵文字マーカーの隣への
    不自然な空白混入を防ぐ)。
    """
    if not prev_last or not next_first:
        return ""
    if (
        prev_last in _PUNCT_END_CHARS
        or _is_cjk(prev_last)
        or _is_cjk(next_first)
        or _is_emoji_marker(prev_last)
        or _is_emoji_marker(next_first)
    ):
        return ""
    return " "


def _breaks_grapheme(text: str, idx: int) -> bool:
    """``idx`` 位置で切ると書記素クラスタ(絵文字や結合文字)を分断するかを判定する。

    Irodori 等は絵文字(スタイル・感情マーカー)をテキストへ verbatim 埋め込み、トークナイザは
    byte-fallback で UTF-8 バイト列として符号化する。そのため ZWJ 連結絵文字(😮‍💨=U+1F62E
    U+200D U+1F4A8)や異体字セレクタ付き絵文字(⏸️🌬️、基底＋U+FE0F)を**コードポイントの途中で
    分割すると、学習時に見たバイト列と一致せずマーカーが壊れて効かなくなる**(無言で無効化)。
    ZWJ の両隣、異体字セレクタ/肌色修飾/結合文字は直前の文字と一体のため、その手前で切らない。
    """
    if not 0 < idx < len(text):
        return False
    # 不可視文字(ZWJ/異体字セレクタ)はソース上で誤りやすいため、コードポイント値(ord)で判定する。
    cp = ord(text[idx])
    cp_prev = ord(text[idx - 1])
    if cp == 0x200D or cp_prev == 0x200D:  # ZWJ(U+200D)連結絵文字の結合途中
        return True
    if 0xFE00 <= cp <= 0xFE0F:  # 異体字セレクタ(U+FE00-FE0F。絵文字表示形。直前の基底に付く)
        return True
    if 0x1F3FB <= cp <= 0x1F3FF:  # 肌色修飾(Fitzpatrick。直前の絵文字に付く)
        return True
    if unicodedata.combining(text[idx]):  # 結合文字(濁点・アクセント等。直前の文字に付く)
        return True
    return False


def _grapheme_safe_index(text: str, idx: int, floor: int = 0) -> int:
    """``idx`` で書記素クラスタ(絵文字/結合文字)を分断する場合、``floor`` を超える範囲で手前のクラスタ
    境界まで ``idx`` を戻したインデックスを返す。戻し切れない(窓全体が1クラスタ等の異常時)は前進保証の
    ため元の ``idx`` を返す。分割系で絵文字マーカーを途中で割らないための共通ヘルパー(複数箇所で再利用)。
    """
    safe = idx
    while floor < safe < len(text) and _breaks_grapheme(text, safe):
        safe -= 1
    return safe if safe > floor else idx


def _hard_split_piece(text: str, max_chars: int) -> list[str]:
    """句読点も改行も無い長い断片を ``max_chars`` 以下へ分割する(分割の最終手段)。

    語の途中切断を避けるため、可能なら窓内の最後の空白(半角/全角/タブ)で折り返す。空白が無い言語
    (日本語/中国語など連続文字)はそのまま ``max_chars`` 単位で機械分割する。各反復で終端が必ず前進
    するため無限ループにはならない。
    """
    pieces: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        end = min(i + max_chars, n)
        # 末尾でなければ、窓 text[i:end] 内の最後の空白で折り返す(空白自体は次片の strip で除去)。
        if end < n:
            window = text[i:end]
            ws = max(window.rfind(" "), window.rfind("　"), window.rfind("\t"))
            if ws > 0:  # 窓先頭(ws==0)で折り返すと前進しないため採用しない
                end = i + ws
        # 絵文字(ZWJ連結😮‍💨/異体字セレクタ⏸️🌬️)や結合文字をコードポイント途中で切らない。切ると
        # マーカー/文字が壊れる。クラスタ境界まで end を戻す(空白折返し位置は安全なので通常は不変)。
        # 窓全体が1クラスタという異常時のみ前進保証のため元の end を使う(i まで戻ったら諦める)。
        if end < n:
            end = _grapheme_safe_index(text, end, i)
        piece = text[i:end].strip()
        if piece:
            pieces.append(piece)
        i = end
    return pieces


def _split_text_into_chunks(text: str, max_chars: int) -> list[str]:
    """長文を文境界で ``max_chars`` 以下のチャンク列へ分割する(自動分割合成用)。

    小型TTS(Irodori/VoxCPM2/ZONOS2)は「1発話=短文」前提で学習されており、長文を一括生成すると
    出力が崩壊する(別言語のような雑音になる)。文単位(。．！？!?・ASCII '. '・改行)で区切り、各
    チャンクを ``max_chars`` 以下にまとめる。1文が ``max_chars`` を超える場合は読点で、それでも超える
    場合は語境界(空白)優先でハード分割する(できる限り意味の区切りを保つ)。

    注: ``max_chars`` は「文字数」基準の保守的な閾値。例えば Irodori 公式の長さ上限はトークン数
    (公式 infer.py 既定で 256 トークン、HFサブワード)で単位が異なるが、文字数で小さめに区切ることで
    崩壊回避に対して安全側に倒している(超過してもエンジン側は例外でなく末尾を無言切り詰めするため
    致命的にならない)。
    """
    # 1) 文へ分割(区切り文字は前の文に残す)。空白のみの断片は捨てる。
    sentences = [s.strip() for s in _SENTENCE_BOUNDARY.split(text) if s and s.strip()]
    # 2) max_chars を超える文は読点→語境界優先のハード分割で細分する。
    pieces: list[str] = []
    for sentence in sentences:
        if len(sentence) <= max_chars:
            pieces.append(sentence)
            continue
        for clause in (c.strip() for c in _CLAUSE_BOUNDARY.split(sentence) if c and c.strip()):
            if len(clause) <= max_chars:
                pieces.append(clause)
            else:
                pieces.extend(_hard_split_piece(clause, max_chars))
    # 3) 連続する断片を max_chars 以下にまとめる(文をまたいで結合し過剰な分割を避ける)。
    #    直前が句読点で終わらない断片は、語の密着を防ぐため半角スペースを挟んで結合する。
    chunks: list[str] = []
    current = ""
    for piece in pieces:
        if not current:
            current = piece
            continue
        sep = _join_sep(current[-1], piece[:1])
        if len(current) + len(sep) + len(piece) > max_chars:
            chunks.append(current)
            current = piece
        else:
            current += sep + piece
    if current:
        chunks.append(current)
    # 4) 末尾チャンクが極端に短い場合は直前へ吸収する(極短発話での品質低下回避)。ただし、2チャンクを
    #    1チャンクへ潰して max_chars 超過にすると、_synthesize_split の単一チャンク判定で分割が放棄され
    #    原文を一括合成へフォールバックしてしまう(=長文崩壊回避の不変条件が破れる)。そのため吸収は、
    #    吸収しても分割が残る(3チャンク以上)か、吸収後も max_chars 以下に収まる場合のみ行う。
    if len(chunks) >= 2 and len(chunks[-1]) < _MIN_TAIL_CHARS:
        tail = chunks[-1]
        prev = chunks[-2]
        sep = _join_sep(prev[-1], tail[:1])
        if len(chunks) >= 3 or len(prev) + len(sep) + len(tail) <= max_chars:
            chunks[-2] = prev + sep + tail
            chunks.pop()
    return chunks


def _gap_after_chunk(chunk: str) -> int:
    """チャンク末尾の文字から、直後に挟む無音(ms)を決める。

    文末で終わるチャンクは自然な間、読点で終わるチャンクは短い間、語/文の途中(ハード分割)で
    切れたチャンクは最小限の間にする(語中での不自然な無音を避ける)。
    """
    last = chunk.rstrip()[-1:]
    # 空チャンクは _split_text_into_chunks が生成しない想定だが、'' は任意 str の部分文字列となり
    # '' in _SENTENCE_END_CHARS が True になるため、明示ガードで最小の間に倒す(誤って最大150msを返さない)。
    if not last:
        return _HARD_SPLIT_GAP_MS
    if last in _SENTENCE_END_CHARS:
        return _SPLIT_GAP_MS
    if last in _CLAUSE_END_CHARS:
        return _CLAUSE_GAP_MS
    return _HARD_SPLIT_GAP_MS


def _srt_time(sec: float) -> str:
    """秒を SRT のタイムスタンプ(HH:MM:SS,mmm)に整形する。"""
    ms = max(0, int(round(sec * 1000)))
    hours, ms = divmod(ms, 3_600_000)
    minutes, ms = divmod(ms, 60_000)
    seconds, ms = divmod(ms, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{ms:03d}"


def build_srt(segments: list[SegmentTiming]) -> str:
    """区間タイミングから SRT 字幕テキストを生成する。"""
    lines: list[str] = []
    for number, seg in enumerate(segments, start=1):
        lines.append(str(number))
        lines.append(f"{_srt_time(seg.start_sec)} --> {_srt_time(seg.end_sec)}")
        prefix = f"{seg.speaker_label}: " if seg.speaker_label else ""
        lines.append(prefix + seg.text)
        lines.append("")
    return "\n".join(lines)


# 自動生成した基準音声(声固定のクローン元)の最小尺(秒)。これ未満は極短/無音で、クローンが破綻し
# 全区間が崩壊する。区間生成へ進む前に尺を検証して fail-fast し、GPU時間の浪費と品質崩壊を防ぐ。
_MIN_REFERENCE_SEC = 0.5

# 長文ナレーションで truncation_factor(初期ノイズの振幅を縮める安定化ノブ)を持つエンジン(Irodori 等)
# に既定で与える値。0=無効(未指定で何もしない)で、値が大きいほど初期ノイズを強く切り詰める。0.8 は
# 公式が「ばらつきを減らす」として挙げる値で、強い CFG 外挿により行ごとに出力が崩壊(入力と無関係な
# 別言語のような音声)するのを抑える。表現力は僅かに低下するが、長文ナレーションでは行単位の安定を優先する。
_NARRATION_TRUNCATION = 0.8


def _reference_text(segments: list[NarrateSegment]) -> str:
    """基準音声(声を固定するためのクローン元)を作るための、本文冒頭の短い代表テキストを作る。

    クローン参照は数秒程度のクリーンな発話が望ましいため、空でない行を先頭から約40文字まで連結し、
    最大120文字で打ち切る。短すぎる参照(極端に短い行だけ)を避けつつ、長すぎる無駄な参照も防ぐ。
    """
    acc = ""
    for seg in segments:
        t = seg.text.strip()
        if not t:
            continue
        acc = t if not acc else f"{acc} {t}"
        if len(acc) >= 40:
            break
    if not acc:
        # 全行が空白(呼び出し側で非空を保証するため通常到達しない)。先頭行をそのまま使う。
        acc = segments[0].text.strip()
    # 120字打ち切りが絵文字/結合文字の途中に当たる場合は手前のクラスタ境界まで詰める(分割系と同じく
    # マーカーを壊さない。基準音声テキストは ref_transcript としても保存・クローンに使われるため)。
    return acc[: _grapheme_safe_index(acc, 120)]


class EngineService:
    """エンジンに対する高レベル操作を提供するコーディネータ。"""

    def __init__(self) -> None:
        # GPUエンジンの単一ロードを保証するためのロック(エンジン間の相互排他)。
        self._gpu_lock = asyncio.Lock()
        # GPUエンジンの「生成(ロード+推論+後処理)」全体を直列化するロック。VRAM 8GB のため、
        # GPUモデルは同時に1つしか動かせない。_gpu_lock がロード手順のみを守るのに対し、
        # こちらは推論完了まで保持し、別エンジンの生成が割り込んで先発モデルを退避→OOM/破壊する
        # のを防ぐ。同時要求は待たせずに即エラーで弾く(UI も生成中は他ボタンを無効化する)。
        self._generation_lock = asyncio.Lock()
        # エンジン毎の導入/削除を直列化するロック。同一エンジンの二重インストールや、
        # インストール中の削除による venv/ツリーの破壊(mid-write rmtree)を防ぐ。
        # 単一イベントループのため遅延生成にスレッド安全対策は不要。
        self._mutate_locks: dict[str, asyncio.Lock] = {}

    def _mutate_lock(self, engine_id: str) -> asyncio.Lock:
        """エンジン毎の導入/削除用ロックを取得する(無ければ生成)。"""
        lock = self._mutate_locks.get(engine_id)
        if lock is None:
            lock = asyncio.Lock()
            self._mutate_locks[engine_id] = lock
        return lock

    @asynccontextmanager
    async def _gpu_generation_guard(self, requires_gpu: bool):
        """GPU生成を排他するガード。実行中に別のGPU生成が来たら即エラーで弾く。

        VRAM 8GB のため GPU モデルは同時に1つしか動かせない。``requires_gpu`` のときに
        ``_generation_lock`` を生成完了まで保持し、保持中の二重要求はキュー待ち(ハング)させず
        ``EngineError`` で即時拒否する(フロントも生成中は他の生成ボタンを無効化する多層防御)。
        非GPUエンジン(VOICEVOX)は VRAM を専有しないため素通しする。
        単一イベントループのため、``locked()`` 判定と直後の ``acquire`` の間に待機点は無く競合しない。
        """
        if not requires_gpu:
            yield
            return
        if self._generation_lock.locked():
            raise EngineError("現在、別の音声生成を実行中です。完了までお待ちください。")
        async with self._generation_lock:
            yield

    def is_generating(self) -> bool:
        """GPU生成(synthesize/バッチ)を実行中か(``_generation_lock`` 保持中か)を返す。

        エンジンの起動/切替/ロード系の外部API が、推論中の GPU エンジンを退避して生成を壊さない
        よう、起動口でこの不変条件を参照する(``activate``/``deactivate`` は自身で ``_generation_lock``
        を取得して生成と相互排他にする)。単一イベントループのため ``locked()`` 判定は競合しない。
        """
        return self._generation_lock.locked()

    async def status(self, engine_id: str) -> EngineStatus:
        """エンジンの状態を返す。アダプタ未実装でもマニフェストがあれば未導入として返す。"""
        try:
            adapter = registry.get_adapter(engine_id)
        except NotImplementedError:
            registry.get_manifest(engine_id)
            return EngineStatus(
                engine_id=engine_id,
                install_state=InstallState.NOT_INSTALLED,
                run_state=RunState.STOPPED,
                message="このエンジンのアダプタは未実装です。",
            )
        return await adapter.status()

    async def install(self, engine_id: str, progress: ProgressCallback) -> None:
        """エンジンをインストールする(進捗はコールバックで通知)。"""
        async with self._mutate_lock(engine_id):
            await registry.get_adapter(engine_id).install(progress)

    async def uninstall(self, engine_id: str) -> None:
        """エンジンをアンインストールし、ロード記録を解除する。"""
        async with self._mutate_lock(engine_id):
            adapter = registry.get_adapter(engine_id)
            try:
                await adapter.unload()
            except Exception:  # noqa: BLE001
                # unload 失敗でも『完全に消す』を優先しベストエフォートで継続する
                # (停止できないプロセスがあっても uninstall 側の rmtree/残骸検知に委ねる)。
                logger.warning("%s の unload に失敗。uninstall を継続します", engine_id, exc_info=True)
            try:
                await adapter.uninstall()
            finally:
                # ロード記録は必ず解除し、後続の plan_evictions が存在しないアダプタ状態を
                # 参照する不整合を防ぐ。uninstall がディスク削除失敗で EngineError を送出しても、
                # 記録解除 → 呼び出し側へ再送出(ユーザ通知)の順序を保証する。
                load_manager.mark_unloaded(engine_id)

    async def list_voices(self, engine_id: str) -> list[Voice]:
        """内蔵話者一覧を返す。"""
        return await registry.get_adapter(engine_id).list_voices()

    async def load(self, engine_id: str) -> None:
        """エンジンをロードする。GPUエンジンは単一ロードを保証するため直列化する。"""
        adapter = registry.get_adapter(engine_id)
        info = adapter.info
        # 非GPUエンジン(VOICEVOX)は退避不要・ロック不要。
        if not info.requires_gpu:
            await adapter.load()
            return
        # GPUエンジンは plan→evict→load→mark を不可分に行い、同時ロードによる
        # VRAM 同居(OOM)を防ぐ。
        async with self._gpu_lock:
            for victim_id in load_manager.plan_evictions(info):
                try:
                    await registry.get_adapter(victim_id).unload()
                finally:
                    load_manager.mark_unloaded(victim_id)
            await adapter.load()
            load_manager.mark_loaded(info)

    async def unload(self, engine_id: str) -> None:
        """エンジンをアンロードする。"""
        await registry.get_adapter(engine_id).unload()
        load_manager.mark_unloaded(engine_id)

    async def activate(self, engine_id: str) -> None:
        """『常に1エンジンのみ起動』の原則で、対象を起動し他を全て停止する。

        起動確認(到達/モデルロード完了)まで待ってから返る。VRAM 8GB で複数エンジンの同時起動
        (特に VOICEVOX プロセス + GPUエンジン)を物理的に防ぐためのホーム画面ランチャ用 API。
        """
        registry.get_manifest(engine_id)  # 未知IDは KeyError(API層で404)
        # 生成(synthesize/バッチ)が _generation_lock を保持している最中にエンジン起動/切替が走ると、
        # 推論中の GPU エンジンを退避(unload)してしまい生成が壊れる。起動/切替も _generation_lock 配下
        # に入れて生成と相互排他にし、保持中の要求は即エラーで弾く(synthesize の guard と対称)。
        # 単一イベントループのため locked() 判定と直後の acquire の間に待機点は無く競合しない。
        if self._generation_lock.locked():
            raise EngineError(
                "現在、音声生成を実行中のため、エンジンの起動/切替はできません。完了までお待ちください。"
            )
        async with self._generation_lock:
            from . import voicevox_setup

            # 1) 対象以外を全停止する。GPU/ワーカー型(load_manager 管理)+ VOICEVOX プロセス。
            for loaded_id in list(load_manager.loaded_ids):
                if loaded_id != engine_id:
                    await self.unload(loaded_id)
            if engine_id != "voicevox" and voicevox_setup.voicevox_process.is_running():
                await asyncio.to_thread(voicevox_setup.voicevox_process.stop)

            # 2) 対象を起動する(起動確認まで待つ)。
            if engine_id == "voicevox":
                # 導入済みエンジンを起動(未導入は EngineError)。run.exe は起動直後は応答しないため、
                # 到達(=起動完了)まで待つ。CPU初回起動は OpenJTalk 辞書読込等で時間がかかる(最大180秒)。
                await asyncio.to_thread(voicevox_setup.voicevox_process.start)
                adapter = registry.get_adapter(engine_id)
                for _ in range(180):
                    status = await adapter.status()
                    if status.run_state == RunState.READY:
                        return
                    await asyncio.sleep(1.0)
                raise EngineError(
                    "VOICEVOX エンジンの起動を確認できませんでした(ポート競合・起動失敗の可能性があります)。"
                )
            # GPU/ワーカー型: load() が他GPUの退避+ワーカー起動+モデルロード+health確認まで行う
            # (VRAM不足の ZONOS2 等は load() 内の事前チェックで明確なエラーになる)。
            await self.load(engine_id)

    async def deactivate(self) -> None:
        """現在『起動中』のエンジンを停止してアイドルに戻す(VRAM/メモリを解放)。"""
        from . import voicevox_setup

        # 生成中の停止要求は推論中の GPU エンジンを巻き込んで壊すため、activate と同様に
        # _generation_lock 配下で直列化し、保持中なら即エラーで弾く(synthesize の guard と対称)。
        if self._generation_lock.locked():
            raise EngineError(
                "現在、音声生成を実行中のため、停止できません。完了までお待ちください。"
            )
        async with self._generation_lock:
            for loaded_id in list(load_manager.loaded_ids):
                await self.unload(loaded_id)
            if voicevox_setup.voicevox_process.is_running():
                await asyncio.to_thread(voicevox_setup.voicevox_process.stop)

    def active_engine_id(self) -> str | None:
        """現在『起動中』のエンジンID(常に高々1つ)。無ければ None。

        GPU/ワーカー型は load_manager の記録、VOICEVOX は管理プロセスの生存で判定する。
        """
        from . import voicevox_setup

        loaded = load_manager.loaded_ids
        if loaded:
            return loaded[0]
        if voicevox_setup.voicevox_process.is_running():
            return "voicevox"
        return None

    async def accent_query(
        self, engine_id: str, text: str, voice_id: str, is_kana: bool = False
    ) -> dict[str, object] | None:
        """アクセント編集用のエンジン固有クエリを返す(非対応なら None)。

        ``is_kana`` 指定時はカナ記法として扱い、発音辞書は適用しない(記法を壊さないため)。
        """
        applied = text if is_kana else get_dictionary().apply(text)
        return await registry.get_adapter(engine_id).accent_query(applied, voice_id, is_kana)

    async def morphable_targets(self, engine_id: str, base_voice_id: str) -> list[str] | None:
        """2話者モーフィングでブレンド可能な話者ID一覧を返す(非対応エンジンは None)。"""
        return await registry.get_adapter(engine_id).morphable_targets(base_voice_id)

    async def _synthesize_split(
        self,
        adapter: EngineAdapter,
        req: SynthesisRequest,
        engine_text: str,
        max_chars: int | None,
    ) -> bytes:
        """エンジン推奨上限(max_chars)超の長文を文単位に自動分割して合成し、連結して1本のWAVで返す。

        Irodori/VoxCPM2/ZONOS2 等の小型TTSは長文一括生成で出力が崩壊する(別言語のような雑音化)ため、
        max_chars 以下のチャンクへ分割→各チャンクを同一の声/パラメータ/参照音声で合成→共通SRへ揃えて
        連結する。max_chars が None(VOICEVOX 等、長文に強い)または上限以下なら通常どおり1回で合成する。
        後処理(正規化/トリム/フェード/形式変換)は呼び出し側の process_output が連結後のWAVに対して行う。
        """
        if not max_chars or len(engine_text) <= max_chars:
            return await adapter.synthesize(req)
        chunks = _split_text_into_chunks(engine_text, max_chars)
        if not chunks:
            # 実質空(空白のみ等)で分割結果が空。原文 req に委ねる(空テキストは上流で弾き済み)。
            return await adapter.synthesize(req)
        if len(chunks) == 1:
            # 分割不要(過剰な空白の除去等で1チャンクに収まった)。整形後の本文(必ず max_chars 以下)で
            # 合成し、原文の過剰な空白がエンジンのトークン上限に当たって末尾が切り詰められるのを防ぐ。
            return await adapter.synthesize(req.model_copy(update={"text": chunks[0]}))
        wavs: list[bytes] = []
        for chunk in chunks:
            # 辞書適用後の本文のみ差し替える(声・パラメータ・参照音声は全チャンク共通)。
            # seed(固定指定時)も全チャンク共通とし、長文全体の出力を再現可能(determinism)に保つ
            # 設計とする。チャンク毎に seed をずらすと自然な揺らぎは増えるが exact reproducibility が
            # 黙って壊れる(固定seed指定の意図に反する)ため、ここでは据え置きを優先する。
            wavs.append(await adapter.synthesize(req.model_copy(update={"text": chunk})))
        target_sr = adapter.info.capabilities.sample_rate or 48000
        settings = get_settings()
        tmp = settings.outputs_dir / f"_split_{uuid.uuid4().hex}.wav"
        try:
            # 文間に無音を挟んで連結する。境界の種別(文末/読点/ハード分割)で間の長さを変える。
            # 末尾チャンクの後ろには間を付けない(末尾無音を避ける)。後処理は呼び出し側が行う。
            gaps = [_gap_after_chunk(chunk) for chunk in chunks[:-1]] + [0]
            await concat_segments(wavs, gaps, target_sr, tmp, output_format="wav")
            return tmp.read_bytes()
        finally:
            tmp.unlink(missing_ok=True)

    async def synthesize(self, req: SynthesisRequest) -> SynthesisResult:
        """音声を合成し、後処理・保存・ライブラリ登録まで行う。"""
        # 空/空白のみのテキストは弾く(バッチ経路 synthesize_batch の strip フィルタと対称化し、
        # 無音音声を『成功』としてライブラリ登録するのを防ぐ)。
        if not req.text.strip():
            raise EngineError("テキストを入力してください。")
        # 参照音声(クローン)を指定する場合は同意確認を必須とする(UIゲートのサーバ側強制)。
        # clone_preset_id はクライアント自己申告の文字列で、サーバ側に実在性/同意状態の
        # 照合が無いため除外条件にはしない(参照音声があれば常に consent_ack を要求する)。
        if req.reference_audio_path and not req.consent_ack:
            raise EngineError("ボイスクローンには、本人または権利者の同意確認が必要です。")
        # 参照音声パスは refs 配下に限定する(任意ファイル読込の防止)。
        # さらに実在も確認する。ライブラリからの再生成は referencePath を引き継ぐが、その後
        # 参照音声(プリセット)が削除されると、validate は通るのに実体が無い宙吊りパスとなり、
        # アダプタ深層で不可解に失敗する。ここで明確な 400 に前倒しする(再アップロードを案内)。
        if req.reference_audio_path:
            resolved = validate_reference_path(req.reference_audio_path)
            if not Path(resolved).is_file():
                raise EngineError(
                    "参照音声ファイルが見つかりません。削除された可能性があります。再アップロードしてください。"
                )
            req = req.model_copy(update={"reference_audio_path": resolved})
        adapter = registry.get_adapter(req.engine_id)
        # GPUエンジンは VRAM 8GB 制約のため、ロード+推論+後処理の全体を直列化する(同時生成は弾く)。
        async with self._gpu_generation_guard(adapter.info.requires_gpu):
            await self.load(req.engine_id)
            # 発音辞書を適用したテキストでエンジンを呼ぶ(ライブラリには元テキストを保存)。
            # text 長上限は API 入力境界(req.text は検証済み≤100k)に対する安全網。辞書適用後の
            # 本文は model_copy(再バリデーション無し)で差し替えるため上限を超えても通る(バッチと対称)。
            engine_text = get_dictionary().apply(req.text)
            # 数値パラメータを能力宣言の min/max にクランプする(範囲外入力の安全網)。
            clamped_params = _clamp_params(req.params, adapter.info.capabilities.params)
            updates: dict[str, object] = {}
            if engine_text != req.text:
                updates["text"] = engine_text
            if clamped_params is not req.params:
                updates["params"] = clamped_params
            engine_req = req.model_copy(update=updates) if updates else req
            # 長文はエンジン推奨上限(max_chars)で文単位に自動分割して合成・連結する(小型TTSの崩壊回避)。
            raw_wav = await self._synthesize_split(
                adapter, engine_req, engine_text, adapter.info.capabilities.max_chars
            )

            settings = get_settings()
            item_id = uuid.uuid4().hex
            out_path = settings.outputs_dir / f"{item_id}.{req.output_format}"
            # 後処理(ffmpeg)・メタ取得(ffprobe)・DB登録のいずれで失敗しても、書き出し済み/書きかけの
            # out_path が追跡されない孤児ファイルとして残らないようロールバックする。特に後処理ありの
            # mp3/flac/正規化生成では ffmpeg が -y で out_path を先に部分生成しうるため、process_output
            # 自体も try に含める(uploads/editor と同方針)。get_duration/get_sample_rate は ffprobe
            # 不在・タイムアウト時に AudioError を送出しうる。
            try:
                await process_output(
                    raw_wav,
                    out_path,
                    sample_rate=None,
                    output_format=req.output_format,
                    normalize_lufs=req.normalize_lufs,
                    trim_silence=req.trim_silence,
                    fade_out_ms=req.fade_out_ms,
                    mp3_bitrate=req.mp3_bitrate,
                )
                duration = await get_duration(out_path)
                # 出力ファイルの実サンプルレートを記録する(取得失敗時は能力値で代替)。
                sample_rate = await get_sample_rate(out_path) or adapter.info.capabilities.sample_rate
                created = datetime.now(timezone.utc).isoformat()

                voice_label = req.voice_id or req.clone_preset_id or req.voice_design_prompt
                item = LibraryItem(
                    id=item_id,
                    engine_id=req.engine_id,
                    text=req.text,
                    voice_label=voice_label,
                    voice_id=req.voice_id,
                    voice_design_prompt=req.voice_design_prompt,
                    reference_audio_path=req.reference_audio_path,
                    reference_transcript=req.reference_transcript,
                    language=req.language,
                    # 再生成で正確に復元するため、モーフィング・出力後処理の設定も保存する。
                    morph_target_voice_id=req.morph_target_voice_id,
                    morph_rate=req.morph_rate,
                    normalize_lufs=req.normalize_lufs,
                    trim_silence=req.trim_silence,
                    fade_out_ms=req.fade_out_ms,
                    params_json=json.dumps(req.params, ensure_ascii=False),
                    audio_path=str(out_path),
                    sample_rate=sample_rate,
                    duration_sec=duration,
                    audio_format=req.output_format,
                    created_at=created,
                )
                get_library().add(item)
            except Exception:
                # add() の commit 後 refresh 失敗でコミット済み行が残る隙間にも備え、DB行(あれば)と
                # ファイルの双方をロールバックしてから再送出する(最善努力)。
                try:
                    get_library().delete(item_id)
                except Exception:  # noqa: BLE001 ロールバックは最善努力
                    pass
                out_path.unlink(missing_ok=True)
                raise
            return SynthesisResult(
                id=item_id,
                engine_id=req.engine_id,
                audio_path=str(out_path),
                sample_rate=sample_rate,
                duration_sec=duration,
                created_at=created,
            )

    async def synthesize_batch(self, req: BatchRequest) -> BatchResult:
        """複数セグメントを生成・連結し、SRT字幕付きの結果を返す。"""
        settings = get_settings()
        # 空テキストのセグメントは除外する。
        raw_segments = [s for s in req.segments if s.text.strip()]
        if not raw_segments:
            raise EngineError("生成するセグメントがありません。")
        # 参照音声パスを検証する(refs 配下限定)。
        segments = []
        for seg in raw_segments:
            if seg.reference_audio_path:
                # セグメントのクローンも同意確認を必須とする。
                if not seg.consent_ack:
                    raise EngineError(
                        "ボイスクローンには、本人または権利者の同意確認が必要です。"
                    )
                # 参照音声は refs 配下に限定し、さらに実在も確認する(単体 synthesize と同じ防御)。
                # 削除済みプリセットの宙吊りパスを、アダプタ深層の不可解な失敗ではなく明確な 400 に
                # 前倒しする(validate は範囲判定のみで実在は見ないため、別途 is_file が必要)。
                resolved = validate_reference_path(seg.reference_audio_path)
                if not Path(resolved).is_file():
                    raise EngineError(
                        "参照音声ファイルが見つかりません。削除された可能性があります。再アップロードしてください。"
                    )
                segments.append(seg.model_copy(update={"reference_audio_path": resolved}))
            else:
                segments.append(seg)

        # いずれかのセグメントが GPU エンジンならバッチ全体を GPU 生成ガードで直列化する
        # (VRAM 8GB のため、実行中は他の生成を即エラーで弾く)。
        requires_gpu = any(
            registry.get_adapter(seg.engine_id).info.requires_gpu for seg in segments
        )
        async with self._gpu_generation_guard(requires_gpu):
            segment_wavs: list[bytes] = [b""] * len(segments)
            gaps = [seg.pause_after_ms or req.gap_ms for seg in segments]
            # 同一エンジンをまとめて処理し、GPUの load/unload 往復を最小化する。
            # 連結・タイミングは元の index 順を保持する。
            order = sorted(range(len(segments)), key=lambda i: segments[i].engine_id)
            for engine_id, group in groupby(order, key=lambda i: segments[i].engine_id):
                indices = list(group)
                await self.load(engine_id)
                adapter = registry.get_adapter(engine_id)
                for i in indices:
                    seg = segments[i]
                    text = get_dictionary().apply(seg.text)
                    # text 長上限(max_length)は API 入力境界(seg.text は検証済み≤100k)に対する安全網。
                    # 辞書適用で本文が膨張しうるが、コンストラクタで再生成すると再バリデーションが走り
                    # 上限超過で ValidationError→未捕捉500・バッチ全落ちになる。単体 synthesize と同様、
                    # 検証済み seg.text で生成してから model_copy(再バリデーション無し)で辞書適用後本文へ
                    # 差し替え、両経路の挙動を揃える(上限は辞書適用前の入力に対して効く)。
                    seg_request = SynthesisRequest(
                        engine_id=seg.engine_id,
                        text=seg.text,
                        voice_id=seg.voice_id,
                        voice_design_prompt=seg.voice_design_prompt,
                        reference_audio_path=seg.reference_audio_path,
                        reference_transcript=seg.reference_transcript,
                        language=seg.language,
                        consent_ack=seg.consent_ack,
                        # 単体 synthesize と同様、数値パラメータを min/max にクランプする。
                        params=_clamp_params(seg.params, adapter.info.capabilities.params),
                    ).model_copy(update={"text": text})
                    # セグメントが長い場合も自動分割して合成する(単体 synthesize と同じ扱い)。
                    segment_wavs[i] = await self._synthesize_split(
                        adapter, seg_request, text, adapter.info.capabilities.max_chars
                    )

            item_id = uuid.uuid4().hex
            out_path = settings.outputs_dir / f"{item_id}.{req.output_format}"
            target_sr = 48000
            # 連結後処理・メタ取得・DB登録のいずれで失敗しても out_path/DB行を孤児化させない
            # (単体 synthesize・editor と同方針で対称化。get_duration は ffprobe 不在/タイムアウトで
            # AudioError を送出しうる。concat_segments は自前 finally で一時ファイルのみ掃除するため
            # 確定済み out_path は別途ロールバックが要る)。
            try:
                timings = await concat_segments(
                    segment_wavs,
                    gaps,
                    target_sr,
                    out_path,
                    output_format=req.output_format,
                    normalize_lufs=req.normalize_lufs,
                    mp3_bitrate=req.mp3_bitrate,
                )
                duration = await get_duration(out_path)
                created = datetime.now(timezone.utc).isoformat()
                seg_timings = [
                    SegmentTiming(
                        index=index,
                        start_sec=start,
                        end_sec=end,
                        text=segments[index].text,
                        speaker_label=segments[index].speaker_label,
                    )
                    for index, (start, end) in enumerate(timings)
                ]
                srt = build_srt(seg_timings)

                joined = " / ".join(s.text for s in segments)[:200]
                get_library().add(
                    LibraryItem(
                        id=item_id,
                        engine_id="project",
                        text=joined,
                        # 表示名はリクエスト指定(長文ナレーション等)を優先し、無ければ従来どおり「バッチ」。
                        voice_label=req.label or "バッチ",
                        params_json="{}",
                        audio_path=str(out_path),
                        sample_rate=target_sr,
                        duration_sec=duration,
                        audio_format=req.output_format,
                        created_at=created,
                    )
                )
            except Exception:
                try:
                    get_library().delete(item_id)
                except Exception:  # noqa: BLE001 ロールバックは最善努力
                    pass
                out_path.unlink(missing_ok=True)
                raise
            return BatchResult(
                id=item_id,
                audio_path=str(out_path),
                sample_rate=target_sr,
                duration_sec=duration,
                created_at=created,
                segments=seg_timings,
                srt=srt,
            )

    async def narrate(self, req: NarrateRequest) -> NarrateResult:
        """長文を行単位で生成・連結し、全区間を同一話者にする(話者固定の長文ナレーション)。

        小型TTS(Irodori/VoxCPM2 等)は参照音声なしだと生成のたびに別話者になる。そこで本文冒頭から
        基準音声を1つ生成して refs に保存し、全区間をその参照音声でクローン(voice_cloning)して連結する。
        これにより全区間が同一話者になる。seed 対応エンジンは使用 seed を確定して返し、別文章での
        再現や同一声の使い回し(reference_audio_path の再指定)を可能にする。
        """
        settings = get_settings()
        segments = [s for s in req.segments if s.text.strip()]
        if not segments:
            raise EngineError("生成するテキストがありません。")
        # 矛盾入力を弾く: 参照音声の再利用には「声を固定」が必須(声固定OFFだと参照が無視され、
        # 黙って別話者になるため)。曖昧に無視せず明確なエラーにする(CLAUDE.md: 握りつぶさない)。
        if req.reference_audio_path and not req.lock_voice:
            raise EngineError("声の再利用には「声を固定」を有効にしてください。")
        adapter = registry.get_adapter(req.engine_id)
        info = adapter.info
        caps = info.capabilities
        # seed を扱うエンジンか(能力宣言に key=="seed" のパラメータがあるか)。
        has_seed = any(p.key == "seed" for p in caps.params)
        # 同一話者にクローンできるエンジンか。VOICEVOX 等の内蔵話者(preset_voices)は元々同一話者の
        # ため固定不要(voice_id でそのまま一貫する)。
        can_clone = "voice_cloning" in caps.features

        async with self._gpu_generation_guard(info.requires_gpu):
            await self.load(req.engine_id)

            # 1) seed を確定する(未指定/負は乱数で決め、used_seed で返す=再現用)。マニフェスト上限
            #    (2147483647)にクランプする。基準音声は used_seed で生成し、各区間は used_seed+行index で
            #    生成する(行ごとに seed をずらして特定行の決定的な崩壊を避ける。声は参照音声で固定するため
            #    同一話者性は保たれ、同一 used_seed なら毎回同じ結果になり再現性も維持される)。
            used_seed: int | None = None
            if has_seed:
                if req.seed is not None and req.seed >= 0:
                    used_seed = min(int(req.seed), 2147483647)
                else:
                    used_seed = secrets.randbits(31)  # 0..2147483647

            # 2) 話者固定用の参照音声を用意する(クローン対応エンジンのみ)。自動生成した参照は失敗時に
            #    後始末するため auto_ref_file で追跡する(再利用指定の既存参照は消さない)。
            ref_path: str | None = None
            ref_transcript: str | None = None
            auto_ref_file: Path | None = None
            if req.lock_voice and can_clone:
                if req.clone_preset_id:
                    # 保存済みの声(ボイスライブラリのクローンプリセット)を使う。プリセットは登録時に
                    # 同意確認済みのため、実在/合成を問わず本経路でクローンしてよい(narration_ ガード不要)。
                    # 別セッション・別文章でも同じ声で生成するための主経路。
                    from .voicelib import get_voice_library

                    preset = get_voice_library().get(req.clone_preset_id)
                    if preset is None:
                        raise EngineError(
                            "指定の声(プリセット)が見つかりません。ボイスライブラリをご確認ください。"
                        )
                    # 参照音声は登録時に refs 配下へ検証済みだが、削除済みの宙吊りを実在確認で前倒し検出する。
                    resolved = validate_reference_path(preset.reference_audio_path)
                    if not Path(resolved).is_file():
                        raise EngineError(
                            "プリセットの参照音声が見つかりません。削除された可能性があります。"
                        )
                    ref_path = resolved
                    ref_transcript = (preset.transcript or "").strip() or None
                elif req.reference_audio_path:
                    # 既存の声を再利用する。refs 配下に限定し実在も確認する。さらに「ナレーションが生成
                    # した合成音声」(narration_*.wav)のみ許可し、実在人物の参照音声(同意ゲート対象)を
                    # 本経路で同意なくクローンするのを防ぐ(実在人物のクローンは各エンジン画面/ボイス
                    # ライブラリの同意フローで行う)。
                    resolved = validate_reference_path(req.reference_audio_path)
                    if not Path(resolved).is_file():
                        raise EngineError(
                            "指定の声(参照音声)が見つかりません。声を作り直してください。"
                        )
                    if not Path(resolved).name.startswith("narration_"):
                        raise EngineError(
                            "この画面で再利用できるのは、長文ナレーションで作成した声のみです。"
                        )
                    ref_path = resolved
                    ref_transcript = (req.reference_transcript or "").strip() or None
                else:
                    # 本文冒頭から基準音声を1つ生成し、refs に保存して全区間のクローン元にする。
                    ref_text = _reference_text(segments)
                    ref_params: dict[str, ParamValue] = (
                        {"seed": used_seed} if used_seed is not None else {}
                    )
                    # Irodori 等は参照なし(no_ref)のボイスデザインでも出力が崩れやすい。truncation_factor を
                    # 持つエンジンは初期ノイズを縮めて基準音声を安定化する(公式の安定化ノブ。崩壊回避を優先)。
                    if any(p.key == "truncation_factor" for p in caps.params):
                        ref_params.setdefault("truncation_factor", _NARRATION_TRUNCATION)
                    ref_req = SynthesisRequest(
                        engine_id=req.engine_id,
                        text=ref_text,
                        voice_id=req.voice_id,
                        voice_design_prompt=req.voice_design_prompt,
                        language=req.language,
                        # 区間生成と同様に数値パラメータをクランプする(現状は seed のみで no-op だが、
                        # 全合成経路でクランプ方針を対称化し、将来 ref_params に数値paramを足したときの
                        # 範囲外スルーを予防する)。
                        params=_clamp_params(ref_params, caps.params),
                    )
                    ref_wav = await adapter.synthesize(ref_req)
                    refs_dir = settings.data_dir / "refs"
                    refs_dir.mkdir(parents=True, exist_ok=True)
                    auto_ref_file = refs_dir / f"narration_{uuid.uuid4().hex}.wav"
                    auto_ref_file.write_bytes(ref_wav)
                    # 基準音声が極短/無音だと全区間のクローンが破綻するため、区間生成へ進む前に最小尺を
                    # 検証して fail-fast する(破綻した基準のまま全区間にGPU時間を浪費しない)。get_duration は
                    # WAV 正常時は wave で尺を返すが、空/壊れWAV かつ ffprobe 不在では AudioError を送出しうる。
                    # この区間は下流のロールバック try の射程外のため、いずれの失敗でも自動生成参照を孤児化
                    # させないよう自前で後始末してから再送出する(成功時のみ保持の不変条件を保つ)。
                    try:
                        ref_duration = await get_duration(auto_ref_file)
                    except Exception:
                        auto_ref_file.unlink(missing_ok=True)
                        raise
                    if ref_duration < _MIN_REFERENCE_SEC:
                        auto_ref_file.unlink(missing_ok=True)
                        raise EngineError(
                            "基準となる声をうまく作れませんでした。冒頭にもう少し長い文章を置くか、"
                            "声の記述を調整して再度お試しください。"
                        )
                    ref_path = str(auto_ref_file)
                    ref_transcript = ref_text

            # 3) 全区間を生成し、4) 連結・後処理・ライブラリ登録する。いずれで失敗しても out_path/DB行/
            #    自動生成した基準音声を孤児化させない(synthesize_batch と同方針でロールバックを対称化)。
            seg_params: dict[str, ParamValue] = (
                {"seed": used_seed} if used_seed is not None else {}
            )
            # クローンで声を固定する場合、accurate_mode を持つエンジン(ZONOS2)は忠実モードを有効化し、
            # 参照音声への話者一致度を高める(公式: accurate_mode=closer voice match)。長文ナレーションは
            # 安定した同一話者が目的のため、表現力より声の一致を優先する(エンジン画面の既定OFFを上書き)。
            if ref_path and any(p.key == "accurate_mode" for p in caps.params):
                seg_params["accurate_mode"] = True
            # Irodori 等 truncation_factor を持つエンジンは、各行で出力が崩壊(入力と無関係な別言語の
            # ような音声)するのを抑えるため初期ノイズを縮める安定化ノブを既定有効にする(0.8 でばらつき・
            # 崩壊を抑制)。長文ナレーションは行単位の安定を優先する(エンジン画面の既定無効を上書き)。
            if any(p.key == "truncation_factor" for p in caps.params):
                seg_params.setdefault("truncation_factor", _NARRATION_TRUNCATION)
            item_id = uuid.uuid4().hex
            out_path = settings.outputs_dir / f"{item_id}.{req.output_format}"
            target_sr = 48000
            gaps = [s.pause_after_ms for s in segments]
            try:
                segment_wavs: list[bytes] = []
                for index, s in enumerate(segments):
                    text = get_dictionary().apply(s.text)
                    # 行ごとに seed をずらす。全行を同一の固定 seed で生成すると、特定の行のテキストで
                    # 初期ノイズ(seed が一意に決める)が偶然「悪い経路」に入ったとき、その行だけ毎回決定的に
                    # 崩壊(別言語のような音声)が再現してしまう。声(音色)は参照音声で固定されるため、seed を
                    # 行ごとに変えても同一話者性は保たれる(seed はサンプリングのみに作用する)。base+index を
                    # 32bit seed 範囲へ収め、同一 base なら毎回同じ結果(再現性)も維持する。
                    line_params = dict(seg_params)
                    if used_seed is not None:
                        line_params["seed"] = (used_seed + index) % 2147483648
                    seg_req = SynthesisRequest(
                        engine_id=req.engine_id,
                        text=s.text,
                        voice_id=req.voice_id,
                        # クローン時はボイスデザイン記述を送らない。記述は基準音声の生成時のみ使い、以降は
                        # 参照音声で声(音色)を固定する設計(同一話者の安定化を優先)。VoxCPM2 では Hi-Fi
                        # クローン時に括弧記述がテキストへ混入するのを防ぐ意味もある(エンジン共通で除去)。
                        voice_design_prompt=None if ref_path else req.voice_design_prompt,
                        reference_audio_path=ref_path,
                        reference_transcript=ref_transcript,
                        language=req.language,
                        # 参照音声は本機能が生成した合成音声のため、同意はサーバ側で付与する(実在人物の
                        # クローンではない)。ref_path が無い(クローン非対応/固定OFF)ときは False。
                        consent_ack=bool(ref_path),
                        params=_clamp_params(line_params, caps.params),
                    ).model_copy(update={"text": text})
                    segment_wavs.append(
                        await self._synthesize_split(adapter, seg_req, text, caps.max_chars)
                    )

                timings = await concat_segments(
                    segment_wavs,
                    gaps,
                    target_sr,
                    out_path,
                    output_format=req.output_format,
                    normalize_lufs=req.normalize_lufs,
                    mp3_bitrate=req.mp3_bitrate,
                )
                duration = await get_duration(out_path)
                created = datetime.now(timezone.utc).isoformat()
                seg_timings = [
                    SegmentTiming(
                        index=index, start_sec=start, end_sec=end, text=segments[index].text
                    )
                    for index, (start, end) in enumerate(timings)
                ]
                srt = build_srt(seg_timings)
                joined = " / ".join(s.text for s in segments)[:200]
                get_library().add(
                    LibraryItem(
                        id=item_id,
                        engine_id="project",
                        text=joined,
                        voice_label=req.label or "長文ナレーション",
                        # 使った声(参照音声)を記録する。再生成・声の使い回しの手掛かりにする。
                        reference_audio_path=ref_path,
                        params_json=json.dumps(seg_params, ensure_ascii=False),
                        audio_path=str(out_path),
                        sample_rate=target_sr,
                        duration_sec=duration,
                        audio_format=req.output_format,
                        created_at=created,
                    )
                )
            except Exception:
                try:
                    get_library().delete(item_id)
                except Exception:  # noqa: BLE001 ロールバックは最善努力
                    pass
                out_path.unlink(missing_ok=True)
                # 失敗時は自動生成した基準音声(narration_*.wav)も残さない(成功時のみ再利用のため保持)。
                if auto_ref_file is not None:
                    auto_ref_file.unlink(missing_ok=True)
                raise
            return NarrateResult(
                id=item_id,
                audio_path=str(out_path),
                sample_rate=target_sr,
                duration_sec=duration,
                created_at=created,
                segments=seg_timings,
                srt=srt,
                used_seed=used_seed,
                reference_audio_path=ref_path,
                reference_transcript=ref_transcript,
            )


# プロセス内シングルトン。
engine_service = EngineService()
