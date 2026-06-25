"""Irodori-TTS ワーカー(独立uv環境内で実行)。

Irodori-TTS の仮想環境の python から起動され、モデルを常駐ロードして
ローカルHTTPで合成リクエストを受け付ける。標準ライブラリ + irodori_tts のみ使用し、
本体バックエンド(tts_backend)には依存しない。

エンドポイント:
  GET  /health     -> 200(モデルロード完了後にのみ応答開始)
  POST /synthesize -> JSONを受け取り、WAVバイト列を返す
  POST /shutdown   -> サーバを停止する
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

# irodori_tts はワーカーを動かす仮想環境にインストールされている。
from irodori_tts.inference_runtime import (  # type: ignore[import-not-found]
    InferenceRuntime,
    RuntimeKey,
    SamplingRequest,
    save_wav,
)


def _as_bool(value: object, default: bool) -> bool:
    """受信JSONの値を bool として安全に解釈する。

    通常はアダプタが実 bool を送るため安全だが、ワーカー自身も HTTP で JSON を
    受け取る境界であるため、文字列 ("false"/"0" 等) で渡っても正しく解釈する
    (素の ``bool("false")`` は非空文字列のため True に化ける)。本ワーカーは
    独立 venv で動き tts_backend に依存しないため、標準ライブラリのみで実装する。

    実装は tts_backend.coercion.coerce_bool と同一契約(トークン集合・分岐順序)に
    保つこと。venv 制約で import 共有できないための複製であり、変更時は両者を同期する。
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        v = value.strip().lower()
        if v in ("true", "1", "yes", "on"):
            return True
        if v in ("false", "0", "no", "off", ""):
            return False
    return default


def build_request(data: dict[str, Any]) -> SamplingRequest:
    """受信JSONから infer.py と同じ既定値で SamplingRequest を構築する。"""
    # 単一の cfg_scale は text/caption ガイダンス強度に適用する。
    # 話者CFG(cfg_scale_speaker)は公式推奨の 5.0 を既定に保ち、明示指定時のみ上書きする
    # (テキスト誘導スライダで話者条件付けの強さまで弱めず、クローン忠実度を保つため)。
    cfg = data.get("cfg_scale")
    cfg_text = cfg_caption = 3.0 if cfg is None else float(cfg)
    cfg_speaker = float(data.get("cfg_scale_speaker", 5.0))
    seed = data.get("seed")
    ref_wav = data.get("ref_wav")
    return SamplingRequest(
        text=str(data["text"]),
        caption=(None if data.get("caption") is None else str(data["caption"])),
        ref_wav=ref_wav,
        ref_latent=None,
        ref_embed=None,
        # 既定は「参照音声が無ければ no_ref=True」。文字列 "false"/"0" 等も正しく解釈する。
        no_ref=_as_bool(data.get("no_ref", ref_wav is None), ref_wav is None),
        ref_normalize_db=-16.0,
        ref_ensure_max=True,
        num_candidates=1,
        decode_mode="sequential",
        seconds=(None if data.get("seconds") is None else float(data["seconds"])),
        duration_scale=float(data.get("duration_scale", 1.0)),
        max_ref_seconds=30.0,
        # None で公式既定(チェックポイントの max_text_len。公式 infer.py 既定で 256 トークン)へ
        # フォールバックする(=「上限無効」ではない)。長文はサービス層(EngineService._synthesize_split)が
        # 文字数基準で事前分割するため、ここでトークン上限を明示しない。文字数とトークン数は単位が
        # 異なるが、文字数で小さめ(150)に区切ることで崩壊回避に対し安全側に倒している。
        max_text_len=None,
        max_caption_len=None,
        num_steps=int(data.get("num_steps", 40)),
        cfg_scale_text=cfg_text,
        cfg_scale_caption=cfg_caption,
        cfg_scale_speaker=cfg_speaker,
        cfg_guidance_mode="independent",
        cfg_scale=None,
        cfg_min_t=0.5,
        cfg_max_t=1.0,
        truncation_factor=(
            None if data.get("truncation_factor") is None else float(data["truncation_factor"])
        ),
        rescale_k=None,
        rescale_sigma=None,
        context_kv_cache=True,
        speaker_kv_scale=(
            None if data.get("speaker_kv_scale") is None else float(data["speaker_kv_scale"])
        ),
        speaker_kv_min_t=None,
        speaker_kv_max_layers=None,
        speaker_uncond_mode="mask",
        seed=(None if seed is None or int(seed) < 0 else int(seed)),
        t_schedule_mode=str(data.get("t_schedule_mode", "linear")),
        sway_coeff=float(data.get("sway_coeff", -1.0)),
        trim_tail=True,
        tail_window_size=20,
        tail_std_threshold=0.05,
        tail_mean_threshold=0.1,
        lora_adapter=data.get("lora_adapter"),
    )


def make_handler(runtime: InferenceRuntime) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def _send(self, code: int, body: bytes, ctype: str = "application/json") -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/health":
                self._send(200, b'{"status":"ok"}')
            else:
                self._send(404, b"{}")

        def do_POST(self) -> None:  # noqa: N802
            if self.path == "/shutdown":
                self._send(200, b'{"status":"bye"}')
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return
            if self.path != "/synthesize":
                self._send(404, b"{}")
                return
            # Content-Length のパースは try の外で行うと不正値(非数値)で int() が ValueError を
            # 送出し、do_POST の例外捕捉に入らずハンドラスレッドが無応答終了する。明示的に防御する。
            try:
                length = int(self.headers.get("Content-Length", 0))
            except (ValueError, TypeError):
                self._send(400, json.dumps({"error": "不正な Content-Length ヘッダです"}).encode())
                return
            body = self.rfile.read(length) if length else b"{}"
            try:
                data = json.loads(body)
                result = runtime.synthesize(build_request(data), log_fn=None)
                fd, tmp = tempfile.mkstemp(suffix=".wav")
                os.close(fd)
                try:
                    save_wav(tmp, result.audio, result.sample_rate)
                    with open(tmp, "rb") as f:
                        wav = f.read()
                finally:
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass
                self._send(200, wav, "audio/wav")
            except Exception as exc:  # noqa: BLE001 (エラーは呼び出し側へ通知)
                # 切断後のエラー応答書き込み失敗はログノイズのみのため抑制
                # (本来の例外は呼び出し側がタイムアウトで検知)。本来のエラー文字列(exc)は失わない。
                with contextlib.suppress(OSError):
                    self._send(500, json.dumps({"error": str(exc)}).encode())

        def log_message(self, *args: object) -> None:
            pass

    return Handler


def _resolve_checkpoint(checkpoint: str) -> str:
    """checkpoint をローカルの .safetensors/.pt ファイルパスへ解決する。

    InferenceRuntime.from_key は checkpoint を「ローカルファイルパス」として torch.load /
    safetensors で開く(HFリポジトリIDは受け付けない)。公式 infer.py の _resolve_checkpoint_path と
    同方針で、既にローカルファイルならそのまま、HFリポジトリID(例 'Aratako/Irodori-...')なら
    model.safetensors をローカルへ解決する。モデルは install 時に hf-cache へ取得済み、かつ
    ワーカー環境に HF_HUB_CACHE が設定されているため、hf_hub_download はキャッシュから返る(オフライン可)。
    codec_repo / tokenizer は from_key 内で repo_id 解決されるため、ここでは触らない。
    """
    local = Path(checkpoint).expanduser()
    if local.is_file():
        return str(local)
    from huggingface_hub import hf_hub_download

    # モデルは install 時に snapshot_download でキャッシュ済みのオフライン前提のため
    # local_files_only=True とし、未キャッシュ時はネットワーク取得を試みず即座に失敗させる。
    try:
        return hf_hub_download(
            repo_id=checkpoint, filename="model.safetensors", local_files_only=True
        )
    except Exception:
        # 握りつぶさず、利用者が再導入できるよう日本語メッセージを出してから再送出する。
        print(
            f"Irodori-TTS のモデルがローカルキャッシュに見つかりません。"
            f"ダウンロード管理から再導入してください(checkpoint={checkpoint})",
            file=sys.stderr,
        )
        raise


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--checkpoint", required=True)
    parser.add_argument("--codec-repo", required=True)
    parser.add_argument("--device", default="cuda")
    # コーデック(DACVAE)は公式既定どおり CPU に配置して VRAM を節約する
    # (本体600MのみGPU推論で十分。GPU常駐させたい場合のみ --codec-device cuda で上書き)。
    parser.add_argument("--codec-device", default="cpu")
    args = parser.parse_args()

    checkpoint = _resolve_checkpoint(args.checkpoint)
    runtime = InferenceRuntime.from_key(
        RuntimeKey(
            checkpoint=checkpoint,
            model_device=args.device,
            codec_repo=args.codec_repo,
            model_precision="fp32",
            codec_device=args.codec_device,
            codec_precision="fp32",
            codec_deterministic_encode=True,
            codec_deterministic_decode=True,
            compile_model=False,
            compile_dynamic=False,
        )
    )
    # モデルロード完了後にのみサーバを開始する(=health 200 が準備完了の合図)。
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(runtime))
    server.serve_forever()


if __name__ == "__main__":
    main()
