// 音声波形の表示＋ドラッグ/数値入力による区間選択＋プレビュー再生(外部ライブラリ非依存・自作)。
// Web Audio API で音声をデコードしてピーク列を作り、Canvas に描画する。

import { useEffect, useRef, useState } from "react";

interface Region {
  start: number;
  end: number;
}

interface Props {
  /** 波形を表示する音声のURL(例: ${base}/library/${id}/audio)。 */
  src: string;
  /** 区間確定時に [start秒, end秒] を通知する(解除時は 0,0)。 */
  onSelect?: (start: number, end: number) => void;
  /** 親が保持する選択区間。数値入力などで変更された区間を波形ハイライトへ反映する(制御化)。 */
  value?: Region | null;
  height?: number;
}

interface Peaks {
  mins: Float32Array;
  maxs: Float32Array;
}

// ピーク列の解像度(描画解像度とは独立。実描画は CSS 実幅×DPR で行う)。
const CW = 900;

export function Waveform({ src, onSelect, value, height = 120 }: Props) {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const [peaks, setPeaks] = useState<Peaks | null>(null);
  const [duration, setDuration] = useState(0);
  // 再生ヘッド用の長さ(HTMLMediaElement.duration)。波形/選択は AudioBuffer のデコード長
  // (duration)基準だが、VBR mp3 等ではコンテナ長と乖離するため、再生ヘッドだけは再生側の
  // 長さで正規化して波形末尾と一致させる。
  const [playbackDuration, setPlaybackDuration] = useState(0);
  const [error, setError] = useState<string | null>(null);
  // 選択区間(秒)。a/b は確定後 a<=b に正規化する。
  const [sel, setSel] = useState<Region | null>(null);
  const dragging = useRef(false);
  const dragAnchor = useRef(0);
  // ドラッグ中の最新の親 value を参照するためのミラー。finishDrag は mousedown 時点で
  // 閉じ込めた古い value ではなく、この ref 経由で常に最新の親 value を読む。
  const valueRef = useRef<Region | null>(value ?? null);
  // ドラッグ中の最新終端(秒)。確定値は state(sel)ではなくこの ref から取り、レンダー遅延で
  // mousemove→mouseup が同一フレームに結合した際の終端取りこぼしを防ぐ。
  const latestEnd = useRef(0);
  // ドラッグ中に window へ張る move/up リスナ。解除時に同じ参照を使うため ref で保持する。
  const winMove = useRef<((e: MouseEvent) => void) | null>(null);
  const winUp = useRef<(() => void) | null>(null);
  const [playhead, setPlayhead] = useState(0);

  // --- 読み込み＆デコード ---
  useEffect(() => {
    let cancelled = false;
    setPeaks(null);
    setSel(null);
    setError(null);
    setPlayhead(0);
    setDuration(0);
    setPlaybackDuration(0);
    void (async () => {
      // decodeAudioData が reject(破損/未対応/空ファイル)しても必ず close するため
      // ctx を try の外で宣言し finally で解放する。ブラウザの同時 AudioContext 数には
      // 上限(Chrome系で約6)があり、未close を積むと以降の波形表示が全滅する。
      let ctx: AudioContext | null = null;
      try {
        const resp = await fetch(src);
        if (!resp.ok) throw new Error(`音声の取得に失敗しました (${resp.status})`);
        const raw = await resp.arrayBuffer();
        const Ctor =
          window.AudioContext ||
          (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
        if (!Ctor) throw new Error("この環境では波形表示に対応していません。");
        ctx = new Ctor();
        const audio = await ctx.decodeAudioData(raw.slice(0));
        if (cancelled) return;
        const ch = audio.getChannelData(0);
        const mins = new Float32Array(CW);
        const maxs = new Float32Array(CW);
        const step = Math.max(1, Math.floor(ch.length / CW));
        for (let i = 0; i < CW; i++) {
          let mn = 1;
          let mx = -1;
          const base = i * step;
          for (let j = 0; j < step && base + j < ch.length; j++) {
            const v = ch[base + j];
            if (v < mn) mn = v;
            if (v > mx) mx = v;
          }
          mins[i] = mn > mx ? 0 : mn;
          maxs[i] = mn > mx ? 0 : mx;
        }
        setPeaks({ mins, maxs });
        setDuration(audio.duration);
      } catch (e) {
        if (!cancelled) setError(e instanceof Error ? e.message : String(e));
      } finally {
        // 成功・失敗・キャンセルのいずれでも AudioContext を確実に解放する。
        // close() の reject を黙殺せず、解放失敗を warn で残す(リーク調査の手掛かり)。
        if (ctx) ctx.close().catch((err) => console.warn("AudioContext の解放に失敗しました", err));
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [src]);

  // 外部 value(親の region)が変わったら内部選択へ反映する(ドラッグ中は無視)。
  // 数値入力での区間指定が波形ハイライトに反映され、ドラッグと単一ソースになる。
  useEffect(() => {
    // ミラーはドラッグ中も含め常時最新化する(finishDrag が最新の親 value を参照できるように)。
    valueRef.current = value ?? null;
    if (dragging.current) return;
    setSel(value ?? null);
  }, [value?.start, value?.end]);

  // --- 描画(devicePixelRatio 対応・実幅リサイズ追従) ---
  useEffect(() => {
    const cv = canvasRef.current;
    const g = cv?.getContext("2d");
    if (!cv || !g) return;
    const draw = () => {
      const dpr = window.devicePixelRatio || 1;
      const rect = cv.getBoundingClientRect();
      const w = Math.max(1, Math.round(rect.width)); // 論理CSS幅
      const h = height; // 論理CSS高さ
      // 内部解像度を物理ピクセルに合わせ、以降は論理CSS px 基準で描画する(滲み防止)。
      const pw = Math.round(w * dpr);
      const ph = Math.round(h * dpr);
      if (cv.width !== pw) cv.width = pw;
      if (cv.height !== ph) cv.height = ph;
      g.setTransform(1, 0, 0, 1, 0, 0);
      g.scale(dpr, dpr);

      g.clearRect(0, 0, w, h);
      g.fillStyle = "rgba(122,162,247,0.10)";
      g.fillRect(0, 0, w, h);
      const mid = h / 2;

      // 選択区間の塗り
      if (sel && duration > 0) {
        const x0 = (Math.min(sel.start, sel.end) / duration) * w;
        const x1 = (Math.max(sel.start, sel.end) / duration) * w;
        g.fillStyle = "rgba(122,162,247,0.30)";
        g.fillRect(x0, 0, Math.max(1, x1 - x0), h);
      }

      // 波形(x は論理幅で走査、ピーク列 CW は描画解像度と独立)
      if (peaks) {
        g.strokeStyle = "#7aa2f7";
        g.lineWidth = 1;
        g.beginPath();
        for (let x = 0; x < w; x++) {
          const i = Math.min(peaks.maxs.length - 1, Math.floor((x / w) * peaks.maxs.length));
          const top = mid - peaks.maxs[i] * (mid - 2);
          const bot = mid - peaks.mins[i] * (mid - 2);
          g.moveTo(x + 0.5, top);
          g.lineTo(x + 0.5, bot);
        }
        g.stroke();
      }

      // 再生ヘッド
      if (duration > 0 && playhead > 0) {
        // 再生ヘッドは再生側の長さで正規化する(VBR mp3 等でデコード長とずれても波形末尾と一致)。
        const denom = playbackDuration > 0 ? playbackDuration : duration;
        const px = (playhead / denom) * w;
        g.strokeStyle = "#f7768e";
        g.lineWidth = 2;
        g.beginPath();
        g.moveTo(px, 0);
        g.lineTo(px, h);
        g.stroke();
      }
    };
    draw();
    // 親要素の実幅変化(ウィンドウリサイズ等)に追従して再描画する。
    const ro = new ResizeObserver(draw);
    ro.observe(cv);
    return () => ro.disconnect();
  }, [peaks, sel, playhead, duration, playbackDuration, height]);

  const xToTime = (clientX: number): number => {
    const cv = canvasRef.current;
    if (!cv || duration <= 0) return 0;
    const rect = cv.getBoundingClientRect();
    // 幅0(レイアウト未確定/極端に狭い)では除算でNaNになるため0扱いにする。
    if (rect.width <= 0) return 0;
    const frac = Math.min(1, Math.max(0, (clientX - rect.left) / rect.width));
    return frac * duration;
  };

  const detachWindow = () => {
    if (winMove.current) window.removeEventListener("mousemove", winMove.current);
    if (winUp.current) window.removeEventListener("mouseup", winUp.current);
    winMove.current = null;
    winUp.current = null;
  };

  const finishDrag = () => {
    if (!dragging.current) return;
    dragging.current = false;
    // 確定値は state(sel)ではなく ref から算出する(レンダー遅延による終端取りこぼし防止)。
    const start = Math.min(dragAnchor.current, latestEnd.current);
    const end = Math.max(dragAnchor.current, latestEnd.current);
    if (end - start > 0.01) {
      onSelect?.(start, end);
      return;
    }
    // 確定しない微小ドラッグ(<=0.01s)では、ハイライトを確定済み区間(親 value)へ戻す。
    // これをしないと親が持たない極小選択が表示に残り、value と乖離する。
    // 古いクロージャ value ではなくミラー(valueRef)から最新の親 value を読む。
    setSel(valueRef.current);
  };

  // ドラッグは window でリスナを張って継続する。canvas 外へポインタが出ても追従し、
  // 離した瞬間に確定する(従来の onMouseLeave 確定だと端でのドラッグが途中で切れて取りこぼした)。
  const onDown = (e: React.MouseEvent) => {
    if (duration <= 0) return;
    dragging.current = true;
    dragAnchor.current = xToTime(e.clientX);
    latestEnd.current = dragAnchor.current;
    setSel({ start: dragAnchor.current, end: dragAnchor.current });
    const move = (ev: MouseEvent) => {
      if (!dragging.current) return;
      latestEnd.current = xToTime(ev.clientX);
      setSel({ start: dragAnchor.current, end: latestEnd.current });
    };
    const up = () => {
      detachWindow(); // 先に解除してから確定する(同じドラッグの多重 up を防ぐ)。
      finishDrag();
    };
    winMove.current = move;
    winUp.current = up;
    window.addEventListener("mousemove", move);
    window.addEventListener("mouseup", up);
  };

  // アンマウント時(ドラッグ中の離脱含む)に張りっぱなしの window リスナを確実に解除する。
  useEffect(() => {
    return () => {
      if (winMove.current) window.removeEventListener("mousemove", winMove.current);
      if (winUp.current) window.removeEventListener("mouseup", winUp.current);
    };
  }, []);

  const fmt = (t: number) => `${t.toFixed(2)}s`;

  return (
    <div>
      {error && <p className="error">{error}</p>}
      {!peaks && !error && <p className="muted small">波形を読み込み中…</p>}
      <canvas
        ref={canvasRef}
        width={CW}
        height={height}
        role="img"
        aria-label={`音声波形(長さ ${duration > 0 ? fmt(duration) : "—"})`}
        style={{ width: "100%", height, cursor: "text", borderRadius: 4 }}
        onMouseDown={onDown}
      />
      <audio
        controls
        preload="none"
        src={src}
        style={{ width: "100%", height: 32, marginTop: 6 }}
        onTimeUpdate={(e) => setPlayhead((e.target as HTMLAudioElement).currentTime)}
        onLoadedMetadata={(e) => {
          // 再生ヘッド正規化用に再生側の長さを採る(有限値のときのみ。Infinity/NaN は無視)。
          const d = (e.target as HTMLAudioElement).duration;
          if (Number.isFinite(d) && d > 0) setPlaybackDuration(d);
        }}
      />
      {/* 選択状態はスクリーンリーダーへ変更を通知する(aria-live)。 */}
      <div
        className="row small muted"
        aria-live="polite"
        style={{ marginTop: 4, flexWrap: "wrap", gap: 8 }}
      >
        <span>長さ: {duration > 0 ? fmt(duration) : "—"}</span>
        {sel ? (
          <span>
            選択: {fmt(Math.min(sel.start, sel.end))} 〜 {fmt(Math.max(sel.start, sel.end))}
          </span>
        ) : (
          <span>波形上をドラッグ、または下の数値で区間を指定</span>
        )}
        {sel && (
          <button
            onClick={() => {
              setSel(null);
              onSelect?.(0, 0);
            }}
          >
            選択解除
          </button>
        )}
      </div>
    </div>
  );
}
