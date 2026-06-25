// プロジェクト画面。小説朗読バッチ(段落分割)とマルチ話者タイムライン(話者別セグメント)を
// 統合し、一括生成＋SRT字幕の書き出しを行う。

import { useEffect, useState } from "react";
import { Link } from "react-router-dom";

import { api, audioUrl, inTauri } from "../../api/client";
import { DraftNumberInput } from "../../components/DraftNumberInput";
import { useEngineStore } from "../../store/engines";
import { useGenerationStore } from "../../store/generation";
import type { BatchResult, SynthesisSegment, Voice } from "../../types";

interface SegmentDraft {
  id: string; // React の安定キー(削除/並べ替え時のフォーカス/IME 漂着を防ぐ)
  text: string;
  engine_id: string;
  voice_id: string;
  voice_design_prompt: string;
  speaker_label: string;
  pause_after_ms: number;
}

export function ProjectPage() {
  const engines = useEngineStore((s) => s.engines);
  const activeId = useEngineStore((s) => s.activeId);
  const loadEngines = useEngineStore((s) => s.loadEngines);
  const refreshActive = useEngineStore((s) => s.refreshActive);
  // 『1エンジン運用』: プロジェクトは起動中エンジンのみ使用できる。選択肢を起動中エンジンに限定する。
  const availableEngines = engines.filter((e) => e.id === activeId);

  const [voicesByEngine, setVoicesByEngine] = useState<Record<string, Voice[]>>({});
  const [bulkText, setBulkText] = useState("");
  // 1エンジン運用のため既定エンジンは起動中エンジンに固定。選択UIは廃止し、defaultEngine state も持たない。
  const [segments, setSegments] = useState<SegmentDraft[]>([]);
  const [gap, setGap] = useState(300);
  const [normalize, setNormalize] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<BatchResult | null>(null);
  const [resultUrl, setResultUrl] = useState("");
  // 生成の画面横断排他(VRAM 8GB のため同時に1つだけ)。
  const genActive = useGenerationStore((s) => s.active);
  const beginGen = useGenerationStore((s) => s.begin);
  const endGen = useGenerationStore((s) => s.end);

  useEffect(() => {
    if (engines.length === 0) void loadEngines();
    void refreshActive();
  }, [engines.length, loadEngines, refreshActive]);

  useEffect(() => {
    // 1エンジン運用のため既定エンジンは起動中に固定、選択UIは廃止(setDefaultEngine 呼び出しも不要)。
    // 内蔵話者を持つエンジンの話者一覧を取得する。
    for (const e of engines) {
      if (e.capabilities.features.includes("preset_voices") && !voicesByEngine[e.id]) {
        api
          .getVoices(e.id)
          .then((vs) => setVoicesByEngine((m) => ({ ...m, [e.id]: vs })))
          // 失敗してもUI全体は壊さない(生成時のガードが対処を案内する)。真因はログに残す。
          .catch((err) => console.error(`getVoices(${e.id}) 失敗:`, err));
      }
    }
  }, [engines, activeId, voicesByEngine]);

  // 起動中エンジンが変わったら、全セグメントを起動中エンジンへ合わせる(1エンジン運用)。
  // voice_id は空にし、話者一覧到着時に下の補完 effect が既定話者を入れる。
  useEffect(() => {
    if (!activeId) return;
    setSegments((segs) => {
      let changed = false;
      const next = segs.map((s) => {
        if (s.engine_id === activeId) return s;
        changed = true;
        return { ...s, engine_id: activeId, voice_id: "" };
      });
      return changed ? next : segs;
    });
  }, [activeId]);

  // 話者一覧が後から届いたら、話者未設定/不正なセグメントを既定(先頭)で補完する。
  // 話者読込前にセグメントを追加・エンジン変更すると voice_id が空のまま固定され、
  // VOICEVOX が「話者未指定/不正」でバッチ生成全体を失敗させるのを防ぐ。
  // 削除済みMYCOE話者を保持した保存済みプロジェクトを開いた場合も先頭話者へ補正する。
  useEffect(() => {
    setSegments((segs) => {
      let changed = false;
      const next = segs.map((seg) => {
        const vs = voicesByEngine[seg.engine_id];
        if (!vs || vs.length === 0) return seg; // 内蔵話者を持たないエンジンは対象外
        if (seg.voice_id && vs.some((v) => v.id === seg.voice_id)) return seg; // 明示選択した有効IDは保持
        changed = true;
        return { ...seg, voice_id: vs[0].id };
      });
      return changed ? next : segs; // 値が変わらないなら再描画しない(無限ループ防止)
    });
  }, [voicesByEngine]);

  const voicesFor = (engineId: string) => voicesByEngine[engineId] ?? [];
  const defaultVoiceFor = (engineId: string) => voicesFor(engineId)[0]?.id ?? "";
  const featuresFor = (engineId: string): string[] =>
    engines.find((e) => e.id === engineId)?.capabilities.features ?? [];

  const splitBulk = () => {
    // 既存セグメントを編集済みの場合、全置換で手動編集が消えるため確認する。
    if (
      segments.length > 0 &&
      !window.confirm(`現在の${segments.length}件のセグメントを破棄して分割し直しますか？`)
    ) {
      return;
    }
    const parts = bulkText
      .split(/\n\s*\n/)
      .map((s) => s.trim())
      .filter(Boolean);
    const eng = activeId || "";
    setSegments(
      parts.map((t) => ({
        id: crypto.randomUUID(),
        text: t,
        engine_id: eng,
        voice_id: defaultVoiceFor(eng),
        voice_design_prompt: "",
        speaker_label: "",
        pause_after_ms: 0,
      })),
    );
  };

  const addSegment = () => {
    const eng = activeId || "";
    setSegments((s) => [
      ...s,
      {
        id: crypto.randomUUID(),
        text: "",
        engine_id: eng,
        voice_id: defaultVoiceFor(eng),
        voice_design_prompt: "",
        speaker_label: "",
        pause_after_ms: 0,
      },
    ]);
  };

  const update = (i: number, patch: Partial<SegmentDraft>) =>
    setSegments((s) => s.map((seg, idx) => (idx === i ? { ...seg, ...patch } : seg)));
  const remove = (i: number) => setSegments((s) => s.filter((_, idx) => idx !== i));

  const generate = async () => {
    if (segments.length === 0) return;
    setError(null);
    // 空テキストのセグメントは生成・字幕から除外される。表示件数と生成件数を一致させる。
    const nonEmpty = segments.filter((s) => s.text.trim());
    if (nonEmpty.length === 0) {
      setError("テキストが入力されたセグメントがありません。");
      return;
    }
    // 内蔵話者エンジン(VOICEVOX)で話者未選択だと、その1件でバッチ全体が
    // 失敗する。生のAPIエラーになる前に、原因と対処を明示して事前に弾く。
    // この状態は話者一覧が未取得のときに起きる(取得済みなら既定話者が自動設定される)。
    // 一覧未取得時は話者select自体が表示されないため、「選び直す」ではなく真因を案内する。
    const missingVoice = nonEmpty.some(
      (s) => featuresFor(s.engine_id).includes("preset_voices") && !s.voice_id,
    );
    if (missingVoice) {
      setError(
        "話者一覧が読み込まれていないセグメントがあります。該当エンジン(VOICEVOX)の公式アプリが起動しているか、モデルの読み込みが完了しているかをご確認ください。一覧が表示されると既定の話者が自動設定されます。",
      );
      return;
    }
    const dropped = segments.length - nonEmpty.length;
    if (
      dropped > 0 &&
      !window.confirm(
        `空のセグメントが ${dropped} 件あります。これらは生成・字幕から除外され、${nonEmpty.length} 区間で生成します。続行しますか？`,
      )
    ) {
      return;
    }
    // 他の生成・編集が実行中なら開始しない(VRAM 8GB のため同時生成を禁止。ボタンも無効化済み)。
    if (!beginGen("一括生成中…")) return;
    setBusy(true);
    setResult(null);
    try {
      const body = {
        segments: nonEmpty.map<SynthesisSegment>((s) => ({
          engine_id: s.engine_id,
          text: s.text,
          voice_id: s.voice_id || null,
          voice_design_prompt: s.voice_design_prompt.trim() || null,
          speaker_label: s.speaker_label || null,
          pause_after_ms: s.pause_after_ms,
        })),
        gap_ms: gap,
        normalize_lufs: normalize ? -16 : null,
      };
      const res = await api.synthesizeBatch(body);
      setResult(res);
      setResultUrl(await audioUrl(res.id));
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
      endGen();
    }
  };

  // SRT字幕を保存する。Tauri WebView は <a download> が機能しないため、ネイティブ保存ダイアログで
  // 保存先を選び、バックエンドにテキストを書き込ませる(出力ライブラリの保存と同方式)。
  // ブラウザ(開発)では従来どおり <a download> でダウンロードする。
  const downloadSrt = async () => {
    if (!result?.srt) return;
    const filename = "subtitles.srt";
    if (inTauri()) {
      try {
        const { save } = await import("@tauri-apps/plugin-dialog");
        const path = await save({
          defaultPath: filename,
          filters: [{ name: "SRT字幕", extensions: ["srt"] }],
        });
        if (!path) return; // キャンセル
        await api.saveText(path, result.srt);
      } catch (e) {
        setError(e instanceof Error ? e.message : String(e));
      }
    } else {
      const blob = new Blob([result.srt], { type: "text/plain;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = filename;
      a.click();
      URL.revokeObjectURL(url);
    }
  };

  // 『1エンジン運用』: 起動中エンジンが無ければ使用不可。ホームでの起動を促す。
  if (!activeId) {
    return (
      <div className="page">
        <h1>プロジェクト（小説朗読 / マルチ話者）</h1>
        <p className="muted">
          この画面は<strong>起動中のエンジン</strong>でのみ使用できます（複数エンジンの混在は不可）。
        </p>
        <p className="error">
          エンジンが起動していません。<Link to="/">ホーム画面</Link>でエンジンを起動してください。
        </p>
      </div>
    );
  }

  return (
    <div className="page">
      <h1>プロジェクト（小説朗読 / マルチ話者）</h1>
      <p className="muted">
        長文を段落で分割、または話者ごとにセリフを並べて一括生成します。SRT字幕も書き出せます。
        <br />
        起動中のエンジン（<strong>{availableEngines[0]?.name ?? activeId}</strong>）のみ使用できます。
      </p>

      <div className="panel">
        <h2>一括入力</h2>
        {/* 1エンジン運用のため既定エンジンは起動中に固定、選択UIは廃止。
            起動中エンジン名は上部の説明文に集約済み。 */}
        <textarea
          rows={4}
          placeholder="長文を貼り付け（空行で段落に分割されます）"
          aria-label="一括入力（長文を段落で分割）"
          value={bulkText}
          onChange={(e) => setBulkText(e.target.value)}
          style={{ marginTop: 8 }}
        />
        <div className="row" style={{ marginTop: 8 }}>
          <button onClick={splitBulk} disabled={!bulkText}>
            段落で分割
          </button>
          <button onClick={addSegment}>セグメント追加</button>
        </div>
      </div>

      {segments.length > 0 && (
        <div className="panel">
          <h2>セグメント（{segments.length}）</h2>
          <div className="stack">
            {segments.map((seg, i) => (
              <div key={seg.id} className="panel" style={{ padding: 10 }}>
                <div className="row" style={{ flexWrap: "wrap" }}>
                  <input
                    style={{ width: 96 }}
                    placeholder="話者名"
                    aria-label={`セグメント${i + 1} 話者名`}
                    value={seg.speaker_label}
                    onChange={(e) => update(i, { speaker_label: e.target.value })}
                  />
                  <select
                    aria-label={`セグメント${i + 1} エンジン`}
                    value={seg.engine_id}
                    onChange={(e) => update(i, { engine_id: e.target.value, voice_id: defaultVoiceFor(e.target.value) })}
                  >
                    {/* 1エンジン運用: 起動中エンジンのみ選択可。停止中/未導入エンジンを割り当てて
                        バッチが失敗するのを防ぐため、全エンジンではなく availableEngines を列挙する。 */}
                    {availableEngines.map((e) => (
                      <option key={e.id} value={e.id}>
                        {e.name}
                      </option>
                    ))}
                  </select>
                  {voicesFor(seg.engine_id).length > 0 && (
                    <select
                      aria-label={`セグメント${i + 1} 声`}
                      value={seg.voice_id}
                      onChange={(e) => update(i, { voice_id: e.target.value })}
                    >
                      {voicesFor(seg.engine_id).map((v) => (
                        <option key={v.id} value={v.id}>
                          {v.name}
                          {v.style ? `(${v.style})` : ""}
                        </option>
                      ))}
                    </select>
                  )}
                  {/* ボイスデザイン対応エンジン(Irodori/VoxCPM2)は声を言葉で指定できる。 */}
                  {featuresFor(seg.engine_id).includes("voice_design") && (
                    <input
                      style={{ flex: 1, minWidth: 160 }}
                      placeholder="声の記述（例: 落ち着いた女性の声）"
                      aria-label={`セグメント${i + 1} 声の記述`}
                      value={seg.voice_design_prompt}
                      onChange={(e) => update(i, { voice_design_prompt: e.target.value })}
                    />
                  )}
                  {/* 声の指定手段が無いエンジン(例: ZONOS2)は既定の声で生成される旨を明示する。 */}
                  {!featuresFor(seg.engine_id).includes("preset_voices") &&
                    !featuresFor(seg.engine_id).includes("voice_design") && (
                      <span className="muted small">
                        既定の声で生成（声の指定は各エンジン画面で）
                      </span>
                    )}
                  {/* 入力途中の空欄を許容し、確定時に 0〜60000ms へクランプする(全消去で 0 強制になる
                      編集劣化を回避)。巨大値での連結バッファ肥大・OOM はクランプと backend の Field で防ぐ。 */}
                  <DraftNumberInput
                    int
                    min={0}
                    max={60000}
                    style={{ width: 96 }}
                    title="後の無音(ms)"
                    aria-label={`セグメント${i + 1} 後の無音(ms)`}
                    value={seg.pause_after_ms}
                    onChange={(v) => update(i, { pause_after_ms: v })}
                  />
                  <button aria-label={`セグメント${i + 1}を削除`} onClick={() => remove(i)}>
                    ×
                  </button>
                </div>
                <textarea
                  rows={2}
                  aria-label={`セグメント${i + 1} 本文`}
                  value={seg.text}
                  onChange={(e) => update(i, { text: e.target.value })}
                  style={{ marginTop: 6 }}
                />
              </div>
            ))}
          </div>
          <div className="row" style={{ marginTop: 12, flexWrap: "wrap" }}>
            <span className="param-label">ギャップ(ms)</span>
            {/* 入力途中の空欄を許容し、確定時に 0〜60000ms へクランプする(全消去で 0 強制を回避)。 */}
            <DraftNumberInput
              int
              min={0}
              max={60000}
              style={{ width: 96 }}
              aria-label="全体のセグメント間ギャップ(ms)"
              value={gap}
              onChange={(v) => setGap(v)}
            />
            <label className="row">
              <input type="checkbox" checked={normalize} onChange={(e) => setNormalize(e.target.checked)} />
              ラウドネス正規化
            </label>
            <button
              className="primary"
              // 他の生成・編集の実行中も無効化(VRAM 8GB のため同時実行は不可)。
              disabled={busy || genActive !== null}
              onClick={generate}
            >
              {busy ? "生成中…" : "一括生成"}
            </button>
          </div>
        </div>
      )}

      {error && <p className="error">{error}</p>}
      {result && (
        <div className="panel">
          <h2>生成結果（{result.duration_sec.toFixed(1)}秒）</h2>
          {resultUrl && <audio controls src={resultUrl} aria-label="生成結果の音声" />}
          <div className="row" style={{ marginTop: 8 }}>
            <button onClick={() => void downloadSrt()} disabled={!result.srt}>
              SRT字幕をダウンロード
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
