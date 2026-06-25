"""VoxCPM2 ワーカー(独立uv環境内で実行)。

VoxCPM2 の仮想環境の python から起動され、モデルを常駐ロードして
ローカルHTTPで合成リクエストを受け付ける。標準ライブラリ + voxcpm + soundfile を使用し、
本体バックエンド(tts_backend)には依存しない。

エンドポイント:
  GET  /health     -> 200(モデルロード完了後にのみ応答開始)
  POST /synthesize -> JSONを受け取り、WAVバイト列を返す
  POST /shutdown   -> サーバを停止する
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import soundfile as sf  # type: ignore[import-not-found]
from voxcpm import VoxCPM  # type: ignore[import-not-found]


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


def make_handler(model: Any, sample_rate: int) -> type[BaseHTTPRequestHandler]:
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
                # 指定されたパラメータのみ generate に渡す(None は渡さず既定に任せる)。
                kwargs: dict[str, Any] = {
                    "text": str(data["text"]),
                    "cfg_value": float(data.get("cfg_value", 2.0)),
                    "inference_timesteps": int(data.get("inference_timesteps", 10)),
                    "normalize": _as_bool(data.get("normalize", False), False),
                    "retry_badcase": _as_bool(data.get("retry_badcase", True), True),
                    "retry_badcase_max_times": int(data.get("retry_badcase_max_times", 3)),
                    "retry_badcase_ratio_threshold": float(
                        data.get("retry_badcase_ratio_threshold", 6.0)
                    ),
                }
                if data.get("reference_wav_path"):
                    kwargs["reference_wav_path"] = data["reference_wav_path"]
                if data.get("prompt_wav_path"):
                    kwargs["prompt_wav_path"] = data["prompt_wav_path"]
                if data.get("prompt_text"):
                    kwargs["prompt_text"] = data["prompt_text"]

                wav = model.generate(**kwargs)
                buf = io.BytesIO()
                sf.write(buf, wav, sample_rate, format="WAV")
                self._send(200, buf.getvalue(), "audio/wav")
            except Exception as exc:  # noqa: BLE001 (エラーは呼び出し側へ通知)
                # 切断後のエラー応答書き込み失敗はログノイズのみのため抑制
                # (本来の例外は呼び出し側がタイムアウトで検知)。本来のエラー文字列(exc)は失わない。
                with contextlib.suppress(OSError):
                    self._send(500, json.dumps({"error": str(exc)}).encode())

        def log_message(self, *args: object) -> None:
            pass

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--checkpoint", required=True)
    parser.add_argument("--device", default="cuda")
    # torch.compile による最適化。Windows では初回コンパイルが不安定なことがあるため
    # 呼び出し側(アダプタ)が --no-optimize で無効化できるようにする。
    parser.add_argument("--no-optimize", action="store_true")
    args = parser.parse_args()

    # denoiser を読み込まないことで 8GB VRAM のメモリ使用を抑える。
    # device を明示して指定デバイス(既定 cuda)で確実にロードする。
    model = VoxCPM.from_pretrained(
        args.checkpoint,
        load_denoiser=False,
        device=args.device,
        optimize=not args.no_optimize,
    )
    # 出力サンプルレート(48kHz想定)。属性パスの差異に備えてフォールバックする。
    sample_rate = int(
        getattr(getattr(model, "tts_model", None), "sample_rate", None)
        or getattr(model, "sample_rate", None)
        or 48000
    )

    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(model, sample_rate))
    server.serve_forever()


if __name__ == "__main__":
    main()
