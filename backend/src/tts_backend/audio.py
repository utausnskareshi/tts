"""ffmpeg を用いた音声後処理ユーティリティ。

合成結果(WAVバイト列)を、指定形式・サンプルレート・ラウドネス正規化・
無音トリムを適用して最終ファイルに書き出す。ffmpeg は PATH 上のものを使う。
"""

from __future__ import annotations

import asyncio
import contextlib
import wave
from pathlib import Path

from .errors import EngineError

FFMPEG = "ffmpeg"
FFPROBE = "ffprobe"


class AudioError(EngineError):
    """音声処理(ffmpeg)失敗を表す例外。API層では400として返す。"""


async def _run(args: list[str], *, timeout: float = 600.0) -> tuple[int, str]:
    """サブプロセスを実行し、(終了コード, 出力ログ)を返す。

    ハングした ffmpeg/ffprobe で永久待機・プロセスリークを起こさないよう、上限
    ``timeout`` 秒を設け、超過時は確実に kill して資源を回収してから AudioError へ変換する。
    既定 600 秒は BGM ループや長尺連結など正当に時間のかかる編集でも誤発火しない上で、
    無限ハングだけを断つための安全網(probe 系は通常 1 秒未満で完了し影響しない)。
    また ffmpeg/ffprobe が PATH に無い環境では create_subprocess_exec が
    FileNotFoundError を送出するため、握りつぶさず意味あるメッセージへ変換する。
    """
    try:
        process = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
    except FileNotFoundError as exc:
        raise AudioError(
            f"{args[0]} が見つかりません。ffmpeg/ffprobe が同梱・PATH 上に配置されているか"
            "確認してください(診断画面の ffmpeg 検出を参照)。"
        ) from exc
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except asyncio.TimeoutError as exc:
        process.kill()  # ハング時は kill して資源回収
        with contextlib.suppress(ProcessLookupError):
            await process.wait()  # ゾンビ化防止
        raise AudioError(
            f"{args[0]} が {timeout:.0f} 秒以内に完了せずタイムアウトしました。"
            "入力ファイルや指定パラメータを確認してください。"
        ) from exc
    return process.returncode or 0, stdout.decode("utf-8", errors="replace")


def wav_duration(path: Path) -> float:
    """WAVファイルの再生時間(秒)を標準ライブラリで取得する。"""
    with contextlib.closing(wave.open(str(path), "rb")) as wav:
        frames = wav.getnframes()
        rate = wav.getframerate()
        if rate <= 0:
            return 0.0
        return frames / float(rate)


def _wav_sample_rate(path: Path) -> int | None:
    """WAVファイルのサンプルレートを標準ライブラリで取得する。"""
    try:
        with contextlib.closing(wave.open(str(path), "rb")) as wav:
            return wav.getframerate()
    except (wave.Error, OSError, EOFError):
        # 空/切り詰められた WAV は wave.open が EOFError を送出する(wave.Error/OSError の
        # いずれでもない)。握りつぶさず None フォールバック(=ffprobe 経路/不正判定)へ。
        return None


async def get_sample_rate(path: Path) -> int:
    """音声ファイルの実サンプルレートを取得する。WAVは標準ライブラリ、他はffprobe。"""
    if path.suffix.lower() == ".wav":
        rate = _wav_sample_rate(path)
        if rate:
            return rate
    code, out = await _run(
        [
            FFPROBE,
            "-v",
            "error",
            "-select_streams",
            "a:0",
            "-show_entries",
            "stream=sample_rate",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ]
    )
    if code == 0:
        try:
            return int(out.strip())
        except ValueError:
            pass
    return 0


async def get_duration(path: Path) -> float:
    """音声ファイルの再生時間(秒)を取得する。WAVは標準ライブラリ、他はffprobe。"""
    if path.suffix.lower() == ".wav":
        try:
            return wav_duration(path)
        except (wave.Error, OSError, EOFError):
            # 空/切り詰められた WAV は EOFError を送出する。ここで握りつぶさないと
            # 呼び出し側(アップロード検証等)で 500 になり、空判定(0.0)へ落ちないため捕捉する。
            pass
    code, out = await _run(
        [
            FFPROBE,
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ]
    )
    if code != 0:
        return 0.0
    try:
        return float(out.strip())
    except ValueError:
        return 0.0


# ffprobe の format_name を、扱いやすい拡張子トークンへ正規化する対応表。
_FORMAT_ALIAS = {
    "wav": "wav", "mp3": "mp3", "flac": "flac", "ogg": "ogg", "opus": "opus",
    "matroska": "mkv", "webm": "webm", "aac": "aac", "wma": "wma", "asf": "wma",
    "mp4": "m4a", "m4a": "m4a", "mov": "m4a", "aiff": "aiff",
}


async def probe_format(path: Path) -> str | None:
    """ffprobe で実コンテナ形式を判定し、既知の拡張子トークンへ正規化する。

    ファイル名の拡張子ではなく中身で形式を決めるために用いる(取り込み音声の
    拡張子偽装対策)。既知の音声形式に当てはまらない/判定不能なら None を返し、
    呼び出し側で元のファイル拡張子へフォールバックさせる(不正な拡張子の捏造を避ける)。
    """
    code, out = await _run(
        [
            FFPROBE, "-v", "error",
            "-show_entries", "format=format_name",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(path),
        ]
    )
    if code != 0:
        return None
    names = [n.strip().lower() for n in out.strip().split(",") if n.strip()]
    for n in names:
        if n in _FORMAT_ALIAS:
            return _FORMAT_ALIAS[n]
    # 未知トークンを拡張子として採用するとファイル名に不適切な値が入り得るため None。
    return None


def _build_filters(normalize_lufs: float | None, trim_silence: bool) -> list[str]:
    """ffmpeg の -af フィルタ群を組み立てる。"""
    filters: list[str] = []
    if trim_silence:
        # 前後の無音を除去する(閾値 -50dB)。
        filters.append(
            "silenceremove=start_periods=1:start_silence=0.1:start_threshold=-50dB:"
            "stop_periods=1:stop_silence=0.1:stop_threshold=-50dB"
        )
    if normalize_lufs is not None:
        # EBU R128 ラウドネス正規化。
        filters.append(f"loudnorm=I={normalize_lufs}:TP=-1.5:LRA=11")
    return filters


async def process_output(
    raw_wav: bytes,
    out_path: Path,
    *,
    sample_rate: int | None = None,
    output_format: str = "wav",
    normalize_lufs: float | None = None,
    trim_silence: bool = False,
    fade_out_ms: int | None = None,
    mp3_bitrate: int = 192,
) -> None:
    """生WAVバイト列に後処理を適用し、``out_path`` へ書き出す。

    後処理が不要(WAV・フィルタなし・サンプルレート変更なし)の場合は、
    ffmpeg を介さず直接書き出す。
    """
    out_path.parent.mkdir(parents=True, exist_ok=True)
    filters = _build_filters(normalize_lufs, trim_silence)
    needs_ffmpeg = (
        bool(filters)
        or sample_rate is not None
        or output_format != "wav"
        or bool(fade_out_ms)
    )

    if not needs_ffmpeg:
        out_path.write_bytes(raw_wav)
        return

    # 生WAVを一時ファイルに書き出してから ffmpeg で変換する。
    tmp = out_path.with_name(out_path.name + ".raw.wav")
    tmp.write_bytes(raw_wav)
    try:
        # フェードアウト。上流フィルタ(無音トリム等)で尺が変わっても末尾基準で
        # 正しくかかるよう、反転→フェードイン→反転で「終端からのフェード」を実現する。
        if fade_out_ms and fade_out_ms > 0:
            fade_s = fade_out_ms / 1000.0
            filters.append("areverse")
            filters.append(f"afade=t=in:st=0:d={fade_s:.3f}")
            filters.append("areverse")
        args = [FFMPEG, "-y", "-i", str(tmp)]
        if filters:
            args += ["-af", ",".join(filters)]
        if sample_rate is not None:
            args += ["-ar", str(sample_rate)]
        if output_format == "mp3":
            # MP3 は CBR でビットレートを明示する(既定 libmp3lame VBR への依存を避け、320/192 を選べる)。
            args += ["-b:a", f"{mp3_bitrate}k"]
        args.append(str(out_path))
        code, log = await _run(args)
        if code != 0:
            raise AudioError(f"ffmpeg による音声処理に失敗しました:\n{log}")
    finally:
        tmp.unlink(missing_ok=True)


async def concat_segments(
    segment_wavs: list[bytes],
    gaps_after_ms: list[int],
    target_sr: int,
    out_path: Path,
    *,
    output_format: str = "wav",
    normalize_lufs: float | None = None,
    mp3_bitrate: int = 192,
) -> list[tuple[float, float]]:
    """各セグメントWAVを target_sr/mono に揃え、無音ギャップ付きで連結する。

    各エンジンでサンプルレートが異なる(24k/44.1k/48k)ため、ffmpeg で個別に
    target_sr へ変換してから標準ライブラリで連結する。返り値は各セグメントの
    (開始秒, 終了秒) のリスト(SRT生成用)。
    """
    out_path.parent.mkdir(parents=True, exist_ok=True)
    frames = bytearray()
    timings: list[tuple[float, float]] = []
    cursor = 0  # 累積フレーム数
    tmp_files: list[Path] = []
    try:
        for index, wav_bytes in enumerate(segment_wavs):
            raw = out_path.with_name(f"{out_path.name}.seg{index}.in.wav")
            res = out_path.with_name(f"{out_path.name}.seg{index}.res.wav")
            tmp_files += [raw, res]
            raw.write_bytes(wav_bytes)
            code, log = await _run(
                [FFMPEG, "-y", "-i", str(raw), "-ar", str(target_sr), "-ac", "1", str(res)]
            )
            if code != 0:
                raise AudioError(f"セグメント{index}の変換に失敗しました:\n{log}")
            with contextlib.closing(wave.open(str(res), "rb")) as wav:
                nframes = wav.getnframes()
                data = wav.readframes(nframes)
            start = cursor / target_sr
            end = start + nframes / target_sr
            timings.append((start, end))
            frames += data
            cursor += nframes
            # 最終セグメントの後ろにはギャップを付けない(末尾無音で duration と SRT 終端が
            # 乖離するのを防ぐ)。
            if index < len(segment_wavs) - 1:
                gap_ms = gaps_after_ms[index] if index < len(gaps_after_ms) else 0
                gap_frames = max(0, int(target_sr * gap_ms / 1000))
                frames += b"\x00\x00" * gap_frames
                cursor += gap_frames

        needs_post = output_format != "wav" or normalize_lufs is not None
        concat_path = out_path.with_name(out_path.name + ".concat.wav") if needs_post else out_path
        with contextlib.closing(wave.open(str(concat_path), "wb")) as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(target_sr)
            wav.writeframes(bytes(frames))
        if needs_post:
            tmp_files.append(concat_path)
            args = [FFMPEG, "-y", "-i", str(concat_path)]
            if normalize_lufs is not None:
                args += ["-af", f"loudnorm=I={normalize_lufs}:TP=-1.5:LRA=11"]
            if output_format == "mp3":
                args += ["-b:a", f"{mp3_bitrate}k"]
            args.append(str(out_path))
            code, log = await _run(args)
            if code != 0:
                raise AudioError(f"連結音声の後処理に失敗しました:\n{log}")
    finally:
        for path in tmp_files:
            path.unlink(missing_ok=True)
    return timings
