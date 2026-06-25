// A/B比較画面。同一テキストを複数のエンジン/話者で生成し、聴き比べる。

import { useEffect, useState } from "react";
import { Link } from "react-router-dom";

import { api, audioUrl } from "../../api/client";
import { useEngineStore } from "../../store/engines";
import { useGenerationStore } from "../../store/generation";
import type { Voice } from "../../types";

interface Candidate {
  id: string; // React の安定キー(削除時のフォーカス/IME 漂着を防ぐ)
  engine_id: string;
  voice_id: string;
  voice_design_prompt: string;
}

interface CompareResult {
  id: string; // 由来候補の id(安定キー)
  label: string; // 結果の識別ラベル(候補番号＋エンジン名＋話者/デザイン記述)
  url?: string; // 成功時の音声URL
  error?: string; // 失敗時のエラーメッセージ(他候補は継続)
}

export function ComparePage() {
  const engines = useEngineStore((s) => s.engines);
  const activeId = useEngineStore((s) => s.activeId);
  const loadEngines = useEngineStore((s) => s.loadEngines);
  const refreshActive = useEngineStore((s) => s.refreshActive);
  // 『1エンジン運用』: A/B比較は起動中エンジンのみ使用できる。選択肢を起動中エンジンに限定する。
  const availableEngines = engines.filter((e) => e.id === activeId);

  const [voicesByEngine, setVoicesByEngine] = useState<Record<string, Voice[]>>({});
  const [text, setText] = useState("");
  const [candidates, setCandidates] = useState<Candidate[]>([]);
  const [results, setResults] = useState<CompareResult[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // 生成の画面横断排他(VRAM 8GB のため同時に1つだけ)。
  const genActive = useGenerationStore((s) => s.active);
  const beginGen = useGenerationStore((s) => s.begin);
  const endGen = useGenerationStore((s) => s.end);

  useEffect(() => {
    if (engines.length === 0) void loadEngines();
    void refreshActive();
  }, [engines.length, loadEngines, refreshActive]);

  // 起動中エンジンが変わったら、全候補を起動中エンジンへ合わせる(1エンジン運用)。
  // voice_id は空にし、話者一覧到着時に下の補完 effect が既定話者を入れる。
  useEffect(() => {
    if (!activeId) return;
    setCandidates((cs) => {
      let changed = false;
      const next = cs.map((c) => {
        if (c.engine_id === activeId) return c;
        changed = true;
        return { ...c, engine_id: activeId, voice_id: "" };
      });
      return changed ? next : cs;
    });
  }, [activeId]);

  useEffect(() => {
    for (const e of engines) {
      if (e.capabilities.features.includes("preset_voices") && !voicesByEngine[e.id]) {
        api
          .getVoices(e.id)
          .then((vs) => setVoicesByEngine((m) => ({ ...m, [e.id]: vs })))
          // 失敗してもUI全体は壊さない(生成時のガードが対処を案内する)。真因はログに残す。
          .catch((err) => console.error(`getVoices(${e.id}) 失敗:`, err));
      }
    }
  }, [engines, voicesByEngine]);

  // 話者一覧が後から届いたら、話者未設定/不正な候補を既定(先頭)で補完する。
  // 話者読込前に候補を追加・エンジン変更すると voice_id が空のまま固定され、
  // VOICEVOX 等が「話者未指定」で生成全体を失敗させるのを防ぐ。
  useEffect(() => {
    setCandidates((cs) => {
      let changed = false;
      const next = cs.map((c) => {
        const vs = voicesByEngine[c.engine_id];
        if (!vs || vs.length === 0) return c; // 内蔵話者を持たないエンジンは対象外
        if (c.voice_id && vs.some((v) => v.id === c.voice_id)) return c;
        changed = true;
        return { ...c, voice_id: vs[0].id };
      });
      return changed ? next : cs;
    });
  }, [voicesByEngine]);

  const voicesFor = (engineId: string) => voicesByEngine[engineId] ?? [];
  const featuresFor = (engineId: string): string[] =>
    engines.find((e) => e.id === engineId)?.capabilities.features ?? [];

  // 結果の識別ラベル(エンジン名＋話者名 or デザイン記述)。聴き比べで候補を区別する。
  const labelFor = (c: Candidate, i: number): string => {
    // 同一エンジン/話者の候補を区別できるよう、先頭に候補通番を付ける。
    const prefix = `候補${i + 1}: `;
    const engineName = engines.find((e) => e.id === c.engine_id)?.name ?? c.engine_id;
    const voice = voicesFor(c.engine_id).find((v) => v.id === c.voice_id);
    if (voice) return `${prefix}${engineName} / ${voice.name}${voice.style ? `（${voice.style}）` : ""}`;
    const dp = c.voice_design_prompt.trim();
    if (dp) return `${prefix}${engineName} / ${dp.length > 20 ? `${dp.slice(0, 20)}…` : dp}`;
    return `${prefix}${engineName}（既定の声）`;
  };

  const addCandidate = () => {
    const eng = activeId ?? "";
    setCandidates((c) => [
      ...c,
      {
        id: crypto.randomUUID(),
        engine_id: eng,
        voice_id: voicesFor(eng)[0]?.id ?? "",
        voice_design_prompt: "",
      },
    ]);
  };
  const update = (i: number, patch: Partial<Candidate>) =>
    setCandidates((c) => c.map((x, idx) => (idx === i ? { ...x, ...patch } : x)));
  const remove = (i: number) => setCandidates((c) => c.filter((_, idx) => idx !== i));

  const run = async () => {
    if (!text || candidates.length === 0) return;
    // 他の生成・編集が実行中なら開始しない(VRAM 8GB のため同時生成を禁止。ボタンも無効化済み)。
    if (!beginGen("A/B比較を生成中…")) return;
    setBusy(true);
    setError(null);
    setResults([]);
    try {
      // 候補ごとに独立して生成する。1候補が失敗しても他候補の結果を破棄せず、
      // 成功分を逐次反映する(聴き比べが主目的のため全滅させない)。
      const out: CompareResult[] = [];
      for (const [i, c] of candidates.entries()) {
        const label = labelFor(c, i);
        // 内蔵話者エンジンで話者一覧が未取得だと voice_id="" のまま 400 になる。
        // 生のAPIエラーにする前に、その候補だけ原因と対処を明示する(他候補は続行)。
        if (featuresFor(c.engine_id).includes("preset_voices") && !c.voice_id) {
          out.push({
            id: c.id,
            label,
            error:
              "話者一覧が読み込まれていません。公式アプリ(VOICEVOX)の起動・モデルの読み込みをご確認ください。",
          });
          setResults([...out]);
          continue;
        }
        // ボイスデザイン対応エンジン(Irodori/VoxCPM2)のみ声の記述を送る。
        const designPrompt = featuresFor(c.engine_id).includes("voice_design")
          ? c.voice_design_prompt.trim()
          : "";
        try {
          const res = await api.synthesize({
            engine_id: c.engine_id,
            text,
            voice_id: c.voice_id || null,
            voice_design_prompt: designPrompt || null,
            params: {},
          });
          out.push({ id: c.id, label, url: await audioUrl(res.id) });
        } catch (e) {
          // この候補のみ失敗として記録し、残りの候補は続行する。
          out.push({ id: c.id, label, error: e instanceof Error ? e.message : String(e) });
        }
        setResults([...out]);
      }
    } catch (e) {
      // 候補単位で捕捉できない想定外エラーのフォールバック。
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
      endGen();
    }
  };

  // 『1エンジン運用』: 起動中エンジンが無ければ使用不可。ホームでの起動を促す。
  if (!activeId) {
    return (
      <div className="page">
        <h1>A/B比較</h1>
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
      <h1>A/B比較</h1>
      <p className="muted">
        同じテキストを起動中のエンジン（<strong>{availableEngines[0]?.name ?? activeId}</strong>）の
        話者/設定を変えて生成し、聴き比べて最良を選べます。
      </p>

      <div className="panel">
        <textarea
          rows={3}
          placeholder="比較するテキスト"
          aria-label="比較するテキスト"
          value={text}
          onChange={(e) => setText(e.target.value)}
        />
        {(() => {
          // 推奨最大文字数(max_chars=自動分割の閾値)を表示。超過は抑止せず、超過分はバックエンドが
          // 文単位に自動分割して合成する(EnginePage と同方式・同文言の目安表示。画面間で一貫させる)。
          // max_chars が null のエンジン(VOICEVOX 等)では非表示。絵文字(サロゲート対)を1文字として
          // 数えるため code point 単位([...text])で計数する。
          const maxChars = availableEngines[0]?.capabilities.max_chars;
          if (maxChars == null) return null;
          const charCount = [...text].length;
          const over = charCount > maxChars;
          return (
            <p
              className="small"
              style={{ marginTop: 4, color: over ? "var(--warn)" : "var(--text-muted)" }}
            >
              {charCount} / {maxChars} 文字
              {over &&
                `　※ 超過分は自動で文単位に分割して合成します（時間がかかります）。長文の朗読は「プロジェクト」画面も便利です。`}
            </p>
          );
        })()}
        <div className="stack" style={{ marginTop: 8 }}>
          {candidates.map((c, i) => (
            <div className="row" key={c.id} style={{ flexWrap: "wrap" }}>
              <select
                aria-label={`候補${i + 1} エンジン`}
                value={c.engine_id}
                // 生成中は表示候補と生成対象を一致させるため編集を無効化。
                disabled={busy}
                onChange={(e) => update(i, { engine_id: e.target.value, voice_id: voicesFor(e.target.value)[0]?.id ?? "" })}
              >
                {availableEngines.map((e) => (
                  <option key={e.id} value={e.id}>
                    {e.name}
                  </option>
                ))}
              </select>
              {voicesFor(c.engine_id).length > 0 && (
                <select
                  aria-label={`候補${i + 1} 声`}
                  value={c.voice_id}
                  // 生成中は表示候補と生成対象を一致させるため編集を無効化。
                  disabled={busy}
                  onChange={(e) => update(i, { voice_id: e.target.value })}
                >
                  {voicesFor(c.engine_id).map((v) => (
                    <option key={v.id} value={v.id}>
                      {v.name}
                      {v.style ? `(${v.style})` : ""}
                    </option>
                  ))}
                </select>
              )}
              {/* ボイスデザイン対応エンジン(Irodori/VoxCPM2)は声を言葉で指定して比較できる。 */}
              {featuresFor(c.engine_id).includes("voice_design") && (
                <input
                  style={{ flex: 1, minWidth: 160 }}
                  placeholder="声の記述（例: 落ち着いた女性の声）"
                  aria-label={`候補${i + 1} 声の記述`}
                  value={c.voice_design_prompt}
                  // 生成中は表示候補と生成対象を一致させるため編集を無効化。
                  disabled={busy}
                  onChange={(e) => update(i, { voice_design_prompt: e.target.value })}
                />
              )}
              {/* 声の指定手段が無いエンジン(例: ZONOS2)は既定の声で生成される旨を明示する。 */}
              {!featuresFor(c.engine_id).includes("preset_voices") &&
                !featuresFor(c.engine_id).includes("voice_design") && (
                  <span className="muted small">既定の声で生成（声の指定は各エンジン画面で）</span>
                )}
              {/* 生成中は表示候補と生成対象を一致させるため編集を無効化。 */}
              <button aria-label={`候補${i + 1}を削除`} disabled={busy} onClick={() => remove(i)}>
                ×
              </button>
            </div>
          ))}
          <div className="row">
            {/* 生成中は表示候補と生成対象を一致させるため編集を無効化。 */}
            <button disabled={busy} onClick={addCandidate}>候補を追加</button>
            <button
              className="primary"
              // 他の生成・編集の実行中も無効化(VRAM 8GB のため同時実行は不可)。
              disabled={busy || !text || candidates.length === 0 || genActive !== null}
              onClick={run}
            >
              {busy ? "生成中…" : "比較生成"}
            </button>
          </div>
        </div>
      </div>

      {error && <p className="error">{error}</p>}
      {results.length > 0 && (
        <div className="panel">
          <h2>結果</h2>
          <div className="stack">
            {results.map((r) => (
              <div key={r.id} className="row spread">
                <span>{r.label}</span>
                {r.url ? (
                  <audio controls src={r.url} aria-label={`${r.label} の音声`} />
                ) : (
                  <span className="error small">{r.error ?? "生成に失敗しました"}</span>
                )}
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}
