"""音声ファイル編集ユーティリティ(ffmpeg ベース)。

出力ライブラリの音声や取り込んだ外部音声を、ffmpeg で編集して新しい音声ファイルを
生成する。各操作(op)は入力ファイル(1つ以上)＋パラメータからフィルタグラフを組み立て、
``audio.py`` の ``_run`` でサブプロセス実行する。結果は呼び出し側(API層)が
ライブラリ項目として登録する。
"""

from __future__ import annotations

import math
from collections.abc import Awaitable, Callable
from pathlib import Path

from .audio import FFMPEG, AudioError, _run, get_duration
from .coercion import coerce_bool

# 複数ソースを混合/連結する際に揃える共通フォーマット(48kHz・ステレオ)。
_MIX_SR = 48000
_MIX_FMT = "aformat=channel_layouts=stereo"

# 1リクエストあたりの分割点(=セグメント-1)の上限。過剰生成/リソース枯渇を防ぐ。
_MAX_SPLIT_POINTS = 200
# 1リクエストで扱う素材(入力)数の上限。mix/concat/crossfade は入力数 n をそのまま
# ffmpeg の -i と filter_complex(amix=inputs=n / concat=n=...)へ展開するため、過剰な
# 入力数でサブプロセス引数・フィルタグラフが線形に膨張するのを防ぐ(_MAX_SPLIT_POINTS と対称)。
_MAX_SOURCES = 64


def _f(params: dict[str, object], key: str, default: float) -> float:
    """パラメータを float として取り出す(不正値は既定値)。"""
    try:
        value = float(params.get(key, default))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    # NaN/Inf は float()/JSON の NaN・Infinity を通過してしまい、_gain/_normalize/
    # _equalizer/_mix/_bgm 等の dB 系フィルタへ "volume=nandB" 等として展開され、
    # ffmpeg が不可解なエラーで落ちる。有限性も確認し、非有限なら既定値へ落とす。
    if not math.isfinite(value):
        return default
    return value


def _i(params: dict[str, object], key: str, default: int) -> int:
    """パラメータを int として取り出す(不正値は既定値)。"""
    try:
        return int(params.get(key, default))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _b(params: dict[str, object], key: str, default: bool) -> bool:
    """パラメータを bool として取り出す(JSON由来の "false"/"0" 等も正しく解釈)。

    EditRequest.params は dict[str, Any] で、JSON 由来の文字列の真偽がそのまま
    渡り得る(pydantic は文字列を bool へ強制しない)。素の ``bool("false")`` は
    True に化けるため、共通の ``coerce_bool`` で安全に解釈する。
    """
    return coerce_bool(params.get(key, default), default)


def _inputs(sources: list[Path]) -> list[str]:
    """ffmpeg の入力引数列(-i src ...)を組み立てる。"""
    args: list[str] = []
    for src in sources:
        args += ["-i", str(src)]
    return args


def _atempo_chain(factor: float) -> str:
    """速度倍率を atempo フィルタ列に分解する(atempo は 0.5〜2.0 のみ対応)。"""
    factor = max(0.25, min(4.0, factor))
    parts: list[str] = []
    f = factor
    while f > 2.0 + 1e-9:
        parts.append("atempo=2.0")
        f /= 2.0
    while f < 0.5 - 1e-9:
        parts.append("atempo=0.5")
        f *= 2.0
    parts.append(f"atempo={f:.6f}")
    return ",".join(parts)


def _pan_filter(pan: str) -> str | None:
    """左右パン(left/right/center)を pan フィルタへ。center は None(無変換)。

    pan は無音チャンネルに裸の 0 を受け付けない(未指定の出力チャンネルは自動的に無音)。
    left は c0 のみ定義(右を無音)、right は c1 のみ定義(左を無音)とする。
    """
    if pan == "left":
        return "pan=stereo|c0=c0"
    if pan == "right":
        return "pan=stereo|c1=c1"
    return None


# ---- 単一ソース ----


def _trim(sources: list[Path], params: dict[str, object], out: Path) -> list[str]:
    """指定区間 [start,end] だけを残す。"""
    start = _f(params, "start", 0.0)
    end = _f(params, "end", 0.0)
    # end 未指定(既定0)や end<=start だと atrim が0フレームを出力し、
    # ffmpeg は終了コード0のまま空WAVを生む(=壊れたライブラリ項目になる)。事前に弾く。
    if start < 0 or end <= start:
        raise AudioError("有効な区間を指定してください(end は start より大きく、start は0以上)。")
    af = f"atrim=start={start:.3f}:end={end:.3f},asetpts=PTS-STARTPTS"
    return [FFMPEG, "-y", "-i", str(sources[0]), "-af", af, str(out)]


def _cut(sources: list[Path], params: dict[str, object], out: Path) -> list[str]:
    """指定区間 [start,end] を削除し、前後を連結する。"""
    start = _f(params, "start", 0.0)
    end = _f(params, "end", 0.0)
    # start>=end だと削除が無効(ノーオペ)または区間が重複コピーされ意図と食い違う。事前に弾く。
    if start < 0 or start >= end:
        raise AudioError("削除区間が不正です(start は0以上かつ end 未満)。")
    fc = (
        f"[0:a]atrim=end={start:.3f},asetpts=PTS-STARTPTS[a];"
        f"[0:a]atrim=start={end:.3f},asetpts=PTS-STARTPTS[b];"
        f"[a][b]concat=n=2:v=0:a=1[out]"
    )
    return [FFMPEG, "-y", "-i", str(sources[0]), "-filter_complex", fc, "-map", "[out]", str(out)]


def _gain(sources: list[Path], params: dict[str, object], out: Path) -> list[str]:
    """音量を dB で増減する。"""
    db = _f(params, "db", 0.0)
    return [FFMPEG, "-y", "-i", str(sources[0]), "-af", f"volume={db}dB", str(out)]


def _normalize(sources: list[Path], params: dict[str, object], out: Path) -> list[str]:
    """EBU R128 ラウドネス正規化。"""
    lufs = _f(params, "lufs", -16.0)
    return [
        FFMPEG, "-y", "-i", str(sources[0]),
        "-af", f"loudnorm=I={lufs}:TP=-1.5:LRA=11", str(out),
    ]


async def _fade(sources: list[Path], params: dict[str, object], out: Path) -> list[str]:
    """フェードイン/アウト(ミリ秒指定)。アウトは末尾基準。"""
    fin = _i(params, "in_ms", 0) / 1000.0
    fout = _i(params, "out_ms", 0) / 1000.0
    filters: list[str] = []
    # フェードインは長さに依存しないため先に適用する。
    if fin > 0:
        filters.append(f"afade=t=in:st=0:d={fin:.3f}")
    if fout > 0:
        dur = await get_duration(sources[0])
        if dur <= 0:
            # 長さ不明だと st=0 になり末尾でなく曲頭からフェードアウト→以降無音化してしまう
            # (尺維持・非空のため空出力ガードでも検知できない)。明示的に弾く。
            raise AudioError("フェードアウトに必要な音声長を取得できませんでした。")
        st = max(0.0, dur - fout)
        filters.append(f"afade=t=out:st={st:.3f}:d={fout:.3f}")
    if not filters:
        filters.append("anull")
    return [FFMPEG, "-y", "-i", str(sources[0]), "-af", ",".join(filters), str(out)]


def _trim_silence(sources: list[Path], params: dict[str, object], out: Path) -> list[str]:
    """前後の無音を除去する(閾値 -50dB)。"""
    af = (
        "silenceremove=start_periods=1:start_silence=0.1:start_threshold=-50dB:"
        "stop_periods=1:stop_silence=0.1:stop_threshold=-50dB"
    )
    return [FFMPEG, "-y", "-i", str(sources[0]), "-af", af, str(out)]


def _speed(sources: list[Path], params: dict[str, object], out: Path) -> list[str]:
    """再生速度を変更する(ピッチ維持)。"""
    factor = _f(params, "factor", 1.0)
    # _atempo_chain は範囲外を無条件クランプするため、factor=0 等の誤入力が
    # 静かに 0.25(=4倍長)に化けて誤った音声を成功登録してしまう。UIレンジに合わせ明示検証する。
    # (NaN/Inf は _f が既定値 1.0 に正規化するため、ここには有限値のみ届く)
    if not (0.25 <= factor <= 4.0):
        raise AudioError("再生速度は0.25〜4.0倍の範囲で指定してください。")
    return [FFMPEG, "-y", "-i", str(sources[0]), "-af", _atempo_chain(factor), str(out)]


def _reverse(sources: list[Path], params: dict[str, object], out: Path) -> list[str]:
    """逆再生にする。"""
    return [FFMPEG, "-y", "-i", str(sources[0]), "-af", "areverse", str(out)]


def _convert(sources: list[Path], params: dict[str, object], out: Path) -> list[str]:
    """サンプルレート/チャンネル/形式を変換する(出力形式は out の拡張子)。"""
    args = [FFMPEG, "-y", "-i", str(sources[0])]
    sr = _i(params, "sample_rate", 0)
    ch = _i(params, "channels", 0)
    # UIレンジ外の極端値(例: 1Hz)は劣化/破損に近い出力を尺維持のまま『成功』登録しうる
    # (空出力ガードでは検知不能)。speed/pitch と同様、発生源で明示的に弾く(0=維持は許容)。
    if sr > 0 and not (8000 <= sr <= 48000):
        raise AudioError("サンプルレートは 8000〜48000 Hz で指定してください(0で維持)。")
    if ch > 0 and ch not in (1, 2):
        raise AudioError("チャンネル数は 1(モノラル) か 2(ステレオ) で指定してください(0で維持)。")
    if sr > 0:
        args += ["-ar", str(sr)]
    if ch > 0:
        args += ["-ac", str(ch)]
    args.append(str(out))
    return args


def _pitch(sources: list[Path], params: dict[str, object], out: Path) -> list[str]:
    """ピッチ変更(尺維持)。半音単位 -12〜+12。

    asetrate でサンプルレートを変えるとピッチと速度が同時に変わるため、aresample で
    48kHz に戻したうえで atempo により速度だけ補正し、ピッチのみシフトさせる。
    """
    semis = max(-12.0, min(12.0, _f(params, "semitones", 0.0)))
    rate2 = int(round(_MIX_SR * (2.0 ** (semis / 12.0)))) or _MIX_SR
    tempo = _atempo_chain(_MIX_SR / rate2)  # 速度を元に戻す補正
    af = f"aresample={_MIX_SR},asetrate={rate2},aresample={_MIX_SR},{tempo}"
    return [FFMPEG, "-y", "-i", str(sources[0]), "-af", af, str(out)]


def _freq_filter(sources: list[Path], params: dict[str, object], out: Path) -> list[str]:
    """周波数フィルタ(低域カット=highpass / 高域カット=lowpass)。0 は無効。"""
    low_cut = _i(params, "low_cut_hz", 0)  # これ未満の低域を削る
    high_cut = _i(params, "high_cut_hz", 0)  # これ超の高域を削る
    # 低域カット > 高域カット は通過帯域が消え、終了コード0・尺維持のままほぼ無音の
    # 出力になる(空出力ガードでも検知できない)。事前に弾く(low==high は狭帯域として許容)。
    if low_cut > 0 and high_cut > 0 and low_cut > high_cut:
        raise AudioError("低域カットは高域カットより小さい周波数にしてください。")
    filters: list[str] = []
    if low_cut > 0:
        filters.append(f"highpass=f={low_cut}")
    if high_cut > 0:
        filters.append(f"lowpass=f={high_cut}")
    if not filters:
        filters.append("anull")  # 両方未指定なら無変換コピー
    return [FFMPEG, "-y", "-i", str(sources[0]), "-af", ",".join(filters), str(out)]


def _denoise(sources: list[Path], params: dict[str, object], out: Path) -> list[str]:
    """ノイズ低減(FFTベース afftdn)。amount は概ねの低減量(dB)。"""
    amount = max(0.0, min(97.0, _f(params, "amount_db", 12.0)))
    # afftdn の nr 有効範囲は 0.01〜97。0(以下)は freq_filter と同様『無効=無変換』として扱う
    # (nr=0 は ffmpeg が範囲外エラーで失敗するため)。
    af = f"afftdn=nr={amount}" if amount > 0 else "anull"
    return [FFMPEG, "-y", "-i", str(sources[0]), "-af", af, str(out)]


async def _insert_silence(sources: list[Path], params: dict[str, object], out: Path) -> list[str]:
    """指定位置 at_ms に、長さ dur_ms の無音を挿入する。"""
    # at_ms も dur_ms と同様に 0〜600000ms へクランプする(UIの max と対称・巨大値の多層防御)。
    at = max(0.0, min(600000, _i(params, "at_ms", 0)) / 1000.0)
    # 無音を新規生成(aevalsrc)するため、巨大値での長大出力・OOM を防ぐ多層防御(UIの max と同値・_mix と対称)。
    dur = min(60000, _i(params, "dur_ms", 0)) / 1000.0
    if dur <= 0:
        raise AudioError("挿入する無音の長さ(dur_ms)を指定してください。")
    # 挿入位置が本体長以上だと「指定位置への挿入」ではなく末尾追加になり UI 説明と食い違う
    # (出力は非空のため空出力ガードでは検知不能)。_sfx と同じ多層防御で弾く(長さ不明時は通す)。
    src_dur = await get_duration(sources[0])
    if src_dur > 0 and at >= src_dur:
        raise AudioError("無音の挿入位置が本体音声の長さ以上です。本体の範囲内で指定してください。")
    fc = (
        f"[0:a]aresample={_MIX_SR},{_MIX_FMT},asplit=2[pa][pb];"
        f"[pa]atrim=end={at:.3f},asetpts=PTS-STARTPTS[a];"
        f"[pb]atrim=start={at:.3f},asetpts=PTS-STARTPTS[b];"
        f"aevalsrc=0|0:d={dur:.3f}:s={_MIX_SR}[s];"
        f"[a][s][b]concat=n=3:v=0:a=1[out]"
    )
    return [FFMPEG, "-y", "-i", str(sources[0]), "-filter_complex", fc, "-map", "[out]", str(out)]


def _repeat(sources: list[Path], params: dict[str, object], out: Path) -> list[str]:
    """音声を N 回繰り返して連結する。"""
    times = max(2, min(10, _i(params, "times", 2)))
    labels = "".join(f"[r{i}]" for i in range(times))
    fc = (
        f"[0:a]aresample={_MIX_SR},{_MIX_FMT},asplit={times}{labels};"
        f"{labels}concat=n={times}:v=0:a=1[out]"
    )
    return [FFMPEG, "-y", "-i", str(sources[0]), "-filter_complex", fc, "-map", "[out]", str(out)]


def _equalizer(sources: list[Path], params: dict[str, object], out: Path) -> list[str]:
    """簡易3バンドEQ(低/中/高のゲイン dB)。"""
    bass = _f(params, "bass_db", 0.0)
    mid = _f(params, "mid_db", 0.0)
    treble = _f(params, "treble_db", 0.0)
    af = ",".join([
        f"equalizer=f=100:t=q:w=1:g={bass}",
        f"equalizer=f=1000:t=q:w=1:g={mid}",
        f"equalizer=f=8000:t=q:w=1:g={treble}",
    ])
    return [FFMPEG, "-y", "-i", str(sources[0]), "-af", af, str(out)]


# ---- 複数ソース ----


def _concat(sources: list[Path], params: dict[str, object], out: Path) -> list[str]:
    """複数音声を順に連結する(共通フォーマットへ整え、任意のギャップ無音を挿入)。"""
    # apad で各クリップ間に無音を生成するため、巨大値での長大出力を防ぐ多層防御(UIの max=5000 と同値)。
    gap = min(5000, _i(params, "gap_ms", 0)) / 1000.0
    n = len(sources)
    parts: list[str] = []
    labels: list[str] = []
    for idx in range(n):
        chain = [f"[{idx}:a]aresample={_MIX_SR}", _MIX_FMT]
        # 最終クリップ以外はギャップ分の無音を後ろに付ける。
        if gap > 0 and idx < n - 1:
            chain.append(f"apad=pad_dur={gap:.3f}")
        label = f"c{idx}"
        parts.append(",".join(chain) + f"[{label}]")
        labels.append(f"[{label}]")
    fc = ";".join(parts) + ";" + "".join(labels) + f"concat=n={n}:v=0:a=1[out]"
    return [FFMPEG, "-y", *_inputs(sources), "-filter_complex", fc, "-map", "[out]", str(out)]


def _mix(sources: list[Path], params: dict[str, object], out: Path) -> list[str]:
    """複数音声を重ねて1ファイルに合成する(各トラックの音量/開始位置/左右パン)。"""
    tracks = params.get("tracks")
    track_list = tracks if isinstance(tracks, list) else []
    n = len(sources)
    parts: list[str] = []
    labels: list[str] = []
    for idx in range(n):
        t = track_list[idx] if idx < len(track_list) and isinstance(track_list[idx], dict) else {}
        chain = [f"[{idx}:a]aresample={_MIX_SR}", _MIX_FMT]
        # 開始位置は 0〜600000ms(10分)にクランプする(巨大遅延による長大出力を防ぐ多層防御)。
        off = max(0, min(600000, _i(t, "offset_ms", 0)))
        if off > 0:
            chain.append(f"adelay={off}|{off}")
        if t.get("volume_db") is not None:
            chain.append(f"volume={_f(t, 'volume_db', 0.0)}dB")
        pan = _pan_filter(str(t.get("pan", "center")))
        if pan:
            chain.append(pan)
        label = f"m{idx}"
        parts.append(",".join(chain) + f"[{label}]")
        labels.append(f"[{label}]")
    fc = (
        ";".join(parts) + ";" + "".join(labels)
        + f"amix=inputs={n}:duration=longest:normalize=0[out]"
    )
    return [FFMPEG, "-y", *_inputs(sources), "-filter_complex", fc, "-map", "[out]", str(out)]


async def _sfx(sources: list[Path], params: dict[str, object], out: Path) -> list[str]:
    """効果音(2番目の入力)を、本体(1番目)の指定位置に重ねる。本体の長さを保つ。"""
    at = _i(params, "at_ms", 0)
    vol = _f(params, "volume_db", 0.0)
    # 挿入位置が本体の長さ以上だと、効果音は本体の範囲外(amix duration=first)に置かれ、
    # 一切聞こえないまま終了コード0・本体尺維持で『成功』登録されてしまう(空出力ガードでも
    # 検知不能)。事前に弾く。長さ不明(dur<=0)時は判定せず通す(空出力ガードに委ねる)。
    dur = await get_duration(sources[0])
    if dur > 0 and at / 1000.0 >= dur:
        raise AudioError("効果音の挿入位置が本体音声の長さ以上です。本体の範囲内で指定してください。")
    sfx_chain = f"[1:a]aresample={_MIX_SR},{_MIX_FMT}"
    if at > 0:
        sfx_chain += f",adelay={at}|{at}"
    sfx_chain += f",volume={vol}dB[s]"
    fc = (
        f"[0:a]aresample={_MIX_SR},{_MIX_FMT}[m];"
        + sfx_chain
        + ";[m][s]amix=inputs=2:duration=first:normalize=0[out]"
    )
    return [FFMPEG, "-y", *_inputs(sources), "-filter_complex", fc, "-map", "[out]", str(out)]


async def _bgm(sources: list[Path], params: dict[str, object], out: Path) -> list[str]:
    """BGM(2番目)をループして本体音声(1番目)の下に敷く。本体の長さに合わせる。

    duck=true で、本体が鳴っている間 BGM を自動的に下げる(サイドチェイン圧縮)。
    """
    vol = _f(params, "volume_db", -12.0)
    duck = _b(params, "duck", False)
    fin = _i(params, "fade_in_ms", 0) / 1000.0
    fout = _i(params, "fade_out_ms", 0) / 1000.0
    dur = await get_duration(sources[0])  # 本体(voice)の長さ

    bg = [f"[1:a]aresample={_MIX_SR}", _MIX_FMT, f"volume={vol}dB"]
    if fin > 0:
        bg.append(f"afade=t=in:st=0:d={fin:.3f}")
    if fout > 0 and dur > 0:
        bg.append(f"afade=t=out:st={max(0.0, dur - fout):.3f}:d={fout:.3f}")
    bg_chain = ",".join(bg)

    if duck:
        fc = (
            f"[0:a]aresample={_MIX_SR},{_MIX_FMT},asplit=2[v1][v2];"
            f"{bg_chain}[bg];"
            f"[bg][v2]sidechaincompress=threshold=0.02:ratio=8:attack=20:release=300[bgd];"
            f"[v1][bgd]amix=inputs=2:duration=first:normalize=0[out]"
        )
    else:
        fc = (
            f"[0:a]aresample={_MIX_SR},{_MIX_FMT}[v];"
            f"{bg_chain}[bg];"
            f"[v][bg]amix=inputs=2:duration=first:normalize=0[out]"
        )
    # BGM は -stream_loop -1 で無限ループ。amix duration=first と -shortest で本体長に収める。
    return [
        FFMPEG, "-y",
        "-i", str(sources[0]),
        "-stream_loop", "-1", "-i", str(sources[1]),
        "-filter_complex", fc, "-map", "[out]", "-shortest", str(out),
    ]


async def _crossfade(sources: list[Path], params: dict[str, object], out: Path) -> list[str]:
    """複数音声をクロスフェードで連結する(重なり cross_ms)。

    acrossfade はクリップ長より cross が長くてもエラーにせず、短い側を丸ごと飲み込んで
    欠落させる(ffmpeg は警告のみ・終了コード0)。そのため実際の最短クリップ長に収まるよう
    cross を事前にクランプし、成立しない場合は AudioError で弾く。
    """
    cross = _i(params, "cross_ms", 500) / 1000.0
    if cross <= 0:
        cross = 0.5
    # 全クリップ長を取得し、最短長の半分未満になるよう cross をクランプ(多段連鎖では
    # 同一クリップが前後両方の overlap に使われ得るため安全側に半分)。
    durs = [await get_duration(s) for s in sources]
    shortest = min(durs)
    if shortest <= 0:
        raise AudioError("クロスフェード対象の音声長を取得できませんでした。")
    max_cross = shortest * 0.5
    if max_cross <= 0:
        raise AudioError("クロスフェードするには各クリップが短すぎます。")
    if cross > max_cross:
        cross = max_cross  # クリップ消失を防ぐためクランプ
    n = len(sources)
    parts = [f"[{idx}:a]aresample={_MIX_SR},{_MIX_FMT}[f{idx}]" for idx in range(n)]
    chain: list[str] = []
    prev = "[f0]"
    for idx in range(1, n):
        outlbl = "[out]" if idx == n - 1 else f"[x{idx}]"
        chain.append(f"{prev}[f{idx}]acrossfade=d={cross:.3f}:c1=tri:c2=tri{outlbl}")
        prev = outlbl
    fc = ";".join(parts) + ";" + ";".join(chain)
    return [FFMPEG, "-y", *_inputs(sources), "-filter_complex", fc, "-map", "[out]", str(out)]


def _replace(sources: list[Path], params: dict[str, object], out: Path) -> list[str]:
    """source0 の区間 [start,end] を source1 の全体で置き換える。"""
    start = _f(params, "start", 0.0)
    end = _f(params, "end", 0.0)
    if start < 0 or end <= start:
        raise AudioError("置換する区間を正しく指定してください(end は start より大きく、start は0以上)。")
    fc = (
        f"[0:a]aresample={_MIX_SR},{_MIX_FMT},asplit=2[p0a][p0b];"
        f"[p0a]atrim=end={start:.3f},asetpts=PTS-STARTPTS[a];"
        f"[p0b]atrim=start={end:.3f},asetpts=PTS-STARTPTS[c];"
        f"[1:a]aresample={_MIX_SR},{_MIX_FMT}[b];"
        f"[a][b][c]concat=n=3:v=0:a=1[out]"
    )
    return [FFMPEG, "-y", *_inputs(sources), "-filter_complex", fc, "-map", "[out]", str(out)]


async def compute_split_segments(source: Path, points: list[float]) -> list[tuple[float, float]]:
    """分割位置(秒)から各セグメントの [start,end] を算出する。

    0 と全長の間にある点のみ採用し、昇順・重複排除する。API 層はこの結果ごとに
    ``edit("trim", ...)`` を呼んで各セグメントを書き出す。
    """
    if not source.exists():
        raise AudioError(f"音声ファイルが見つかりません: {source}")
    dur = await get_duration(source)
    if dur <= 0:
        raise AudioError("分割対象の音声長を取得できませんでした。")
    # 全長も点と同じ3桁精度に丸めてから範囲判定する。trim は start/end を :.3f で整形するため、
    # 生 dur と比較すると dur 直下(~0.5ms)に丸まる点が採用され、最終セグメントが整形後に
    # 零幅化して分割全体が失敗する。丸めた点と丸めた全長を同一精度で比較・境界化する。
    dur_r = round(dur, 3)
    if dur_r <= 0.0:
        # 3桁精度では分割不能なほど短い音声(約0.5ms未満)。原因が分かるメッセージにする。
        raise AudioError("音声が短すぎて分割できません。")
    pts = sorted({r for r in (round(float(p), 3) for p in points) if 0.0 < r < dur_r})
    if not pts:
        raise AudioError("有効な分割位置がありません(0 と全長の間で指定してください)。")
    if len(pts) > _MAX_SPLIT_POINTS:
        raise AudioError(f"分割位置が多すぎます(最大 {_MAX_SPLIT_POINTS} 個まで)。")
    bounds = [0.0, *pts, dur_r]
    return [(bounds[i], bounds[i + 1]) for i in range(len(bounds) - 1)]


# op 名 → ビルダ。値は同期/非同期どちらも許容(edit 側で await 判定)。
_OPS: dict[str, Callable[..., list[str] | Awaitable[list[str]]]] = {
    "trim": _trim,
    "cut": _cut,
    "gain": _gain,
    "normalize": _normalize,
    "fade": _fade,
    "trim_silence": _trim_silence,
    "speed": _speed,
    "reverse": _reverse,
    "convert": _convert,
    "pitch": _pitch,
    "freq_filter": _freq_filter,
    "denoise": _denoise,
    "insert_silence": _insert_silence,
    "repeat": _repeat,
    "equalizer": _equalizer,
    "concat": _concat,
    "crossfade": _crossfade,
    "mix": _mix,
    "sfx": _sfx,
    "bgm": _bgm,
    "replace": _replace,
}

# 必要な最小入力数。
_MIN_INPUTS: dict[str, int] = {
    "concat": 2,
    "crossfade": 2,
    "mix": 2,
    "sfx": 2,
    "bgm": 2,
    "replace": 2,
}


def available_ops() -> list[str]:
    """対応している編集操作の一覧。"""
    return list(_OPS.keys())


async def edit(
    op: str,
    sources: list[Path],
    params: dict[str, object],
    out_path: Path,
    *,
    mp3_bitrate: int = 192,
) -> None:
    """編集操作を実行し、``out_path`` に書き出す。"""
    builder = _OPS.get(op)
    if builder is None:
        raise AudioError(f"未知の編集操作です: {op}")
    if not sources:
        raise AudioError("編集対象の音声がありません。")
    need = _MIN_INPUTS.get(op, 1)
    if len(sources) < need:
        raise AudioError(f"この操作には音声が{need}つ以上必要です(op={op})。")
    # API を経由しない呼び出しでも上限を守る(split の _MAX_SPLIT_POINTS 再チェックと同じ多層防御)。
    if len(sources) > _MAX_SOURCES:
        raise AudioError(f"素材が多すぎます(最大 {_MAX_SOURCES} 個まで)。")
    for src in sources:
        if not src.exists():
            raise AudioError(f"音声ファイルが見つかりません: {src}")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    built = builder(sources, params, out_path)
    args: list[str] = await built if hasattr(built, "__await__") else built  # type: ignore[assignment,misc]
    # MP3 出力時はビットレート(CBR)を出力直前に付与する。各 builder は末尾要素が出力パスのため、
    # その直前に -b:a を差し込む(全 op 共通の集中処理。既定 libmp3lame VBR への依存を避け 320/192 を選べる)。
    if out_path.suffix.lower() == ".mp3":
        args = [*args[:-1], "-b:a", f"{mp3_bitrate}k", args[-1]]
    code, log = await _run(args)
    if code != 0:
        raise AudioError(f"音声編集に失敗しました(op={op}):\n{log}")
    # ffmpeg は『Output file is empty』でも終了コード0を返すことがある(例: trim/cut/silenceremove の縮退)。
    # 0フレーム/空ファイルを成功扱いで登録しないための最終防壁。
    if not out_path.exists() or await get_duration(out_path) <= 0.0:
        raise AudioError(f"出力が空です。指定区間/パラメータを確認してください(op={op})。")
