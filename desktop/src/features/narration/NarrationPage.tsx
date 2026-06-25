// 長文ナレーション画面。長文を「改行」で区切って各区間を生成し、無音を挟んで1つの長い音声に
// 連結する。小型TTS(Irodori/VoxCPM2/ZONOS2)は参照音声なしだと生成毎にランダム話者になるため、
// 「声を固定」=参照音声クローンで全区間を同一話者にする。声は (1)保存済みの声(ボイスライブラリ)、
// (2)前回作成した声(セッション内)、(3)本文冒頭から新規作成、の優先順で決める。連結・各区間の自動分割・
// 無音挿入・話者固定はバックエンドの /narrate(EngineService.narrate)に集約している。

import { useEffect, useMemo, useState } from "react";
import { Link } from "react-router-dom";

import { api, audioUrl, inTauri } from "../../api/client";
import { useEngineStore } from "../../store/engines";
import { useGenerationStore } from "../../store/generation";
import type { ClonePreset, NarrateResult, Voice } from "../../types";

// 1改行あたりの無音(ms)スライダの上限。
const MAX_PER_NEWLINE_MS = 2000;
// 1区間あたりに挟む無音(ms)の上限。バックエンド pause_after_ms の上限(60000)より十分小さく抑え、
// 空行を多数並べても連結バッファが肥大しないようにする(実用的な間として10秒で頭打ち)。
const MAX_PAUSE_MS = 10000;
// 区間数がこれを超えたら「時間がかかる」旨を注意表示する(生成自体は可能)。
const MANY_SEGMENTS = 200;

// 同一話者のために固定した声(基準音声)。別の文章でも同じ声に使い回すために保持する(セッション内)。
interface LockedVoice {
  reference_audio_path: string | null;
  reference_transcript: string | null;
  used_seed: number | null;
}

/**
 * 長文を改行単位で区切り、各区間とその「直後の無音(ms)」を算出する純関数。
 *
 * - 改行で区切り、空白のみの行(空行)は区間にせず「無音を伸ばす」効果のみを持たせる。
 * - 区間の直後の無音 = ``perNewlineMs`` ×(その区間と次の区間の間にある改行数)。
 *   よって「改行1つ = perNewlineMs」「空行(改行2つ) = 2×」…と、連続改行ほど無音が長くなる。
 * - 最後の区間の後ろには無音を付けない(末尾無音を避ける。連結側も末尾ギャップは無視する)。
 * - 各区間の無音は ``MAX_PAUSE_MS`` で頭打ちにする(過大な無音・連結バッファ肥大を防ぐ)。
 */
export function parseNarration(
  text: string,
  perNewlineMs: number,
): { segments: string[]; pausesMs: number[] } {
  const parts = text.split("\n");
  const segments: string[] = [];
  const newlinesBefore: number[] = []; // 各区間の直前にある改行数(先頭区間の分は無音計算に使わない)
  let pending = 0;
  for (let i = 0; i < parts.length; i++) {
    if (i > 0) pending += 1; // part 境界1つ = 改行1つ
    const t = parts[i].trim();
    if (!t) continue; // 空行: 無音(pending)を貯めるだけで区間にはしない
    segments.push(t);
    newlinesBefore.push(pending);
    pending = 0;
  }
  const per = Math.max(0, perNewlineMs);
  const pausesMs = segments.map((_, k) =>
    k >= segments.length - 1
      ? 0
      : Math.min(MAX_PAUSE_MS, Math.round(per * newlinesBefore[k + 1])),
  );
  return { segments, pausesMs };
}

export function NarrationPage() {
  const engines = useEngineStore((s) => s.engines);
  const activeId = useEngineStore((s) => s.activeId);
  const loadEngines = useEngineStore((s) => s.loadEngines);
  const refreshActive = useEngineStore((s) => s.refreshActive);
  // 『1エンジン運用』: この画面は起動中エンジンのみ使用できる。
  const availableEngines = engines.filter((e) => e.id === activeId);
  const activeEngine = availableEngines[0];

  const [voicesByEngine, setVoicesByEngine] = useState<Record<string, Voice[]>>({});
  const [presets, setPresets] = useState<ClonePreset[]>([]); // 保存済みの声(ボイスライブラリ)
  const [text, setText] = useState("");
  const [voiceId, setVoiceId] = useState("");
  const [designPrompt, setDesignPrompt] = useState("");
  const [perNewlineMs, setPerNewlineMs] = useState(300); // 1改行あたりの無音(ms)
  const [lockVoice, setLockVoice] = useState(true); // 全区間を同一話者にする(参照音声クローン)
  const [clonePresetId, setClonePresetId] = useState(""); // 保存済みの声を使う("" = 新しく作る)
  const [seedInput, setSeedInput] = useState(""); // 空=ランダム(seed対応エンジンのみ)
  const [reuseVoice, setReuseVoice] = useState(false); // 前回作成した声を使い回す(セッション内)
  const [lockedVoice, setLockedVoice] = useState<LockedVoice | null>(null); // 直近で固定した声
  const [outputFormat, setOutputFormat] = useState<"wav" | "mp3" | "flac">("wav");
  const [mp3Bitrate, setMp3Bitrate] = useState<192 | 320>(192);
  const [normalize, setNormalize] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<NarrateResult | null>(null);
  const [resultUrl, setResultUrl] = useState<string | null>(null);
  const [resultUsedPreset, setResultUsedPreset] = useState(false); // 表示中の結果が保存済みの声を使ったか
  const [saveName, setSaveName] = useState(""); // 「この声を保存」する際の名前
  const [saving, setSaving] = useState(false);
  const [saveMsg, setSaveMsg] = useState<string | null>(null);
  // 生成の画面横断排他(VRAM 8GB のため同時に1つだけ)。
  const genActive = useGenerationStore((s) => s.active);
  const beginGen = useGenerationStore((s) => s.begin);
  const endGen = useGenerationStore((s) => s.end);

  useEffect(() => {
    if (engines.length === 0) void loadEngines();
    void refreshActive();
  }, [engines.length, loadEngines, refreshActive]);

  // 内蔵話者を持つエンジン(VOICEVOX)の話者一覧を取得する。失敗してもUIは壊さない(生成時に案内)。
  useEffect(() => {
    for (const e of engines) {
      if (e.capabilities.features.includes("preset_voices") && !voicesByEngine[e.id]) {
        api
          .getVoices(e.id)
          .then((vs) => setVoicesByEngine((m) => ({ ...m, [e.id]: vs })))
          .catch((err) => console.error(`getVoices(${e.id}) 失敗:`, err));
      }
    }
  }, [engines, voicesByEngine]);

  // 保存済みの声(クローンプリセット)一覧を取得する。失敗してもUIは壊さない。
  useEffect(() => {
    api
      .listVoiceLibrary()
      .then(setPresets)
      .catch((err) => console.error("listVoiceLibrary 失敗:", err));
  }, []);

  const features = activeEngine?.capabilities.features ?? [];
  const voices: Voice[] = (activeId ? voicesByEngine[activeId] : undefined) ?? [];
  // クローン(参照音声)で同一話者にできるエンジンか。VOICEVOX 等の内蔵話者は元々同一話者なので固定不要。
  const canClone = features.includes("voice_cloning");
  // seed を持つエンジンか(Irodori/ZONOS2 等)。
  const hasSeed = (activeEngine?.capabilities.params ?? []).some((p) => p.key === "seed");
  const hasLockedVoice = !!lockedVoice?.reference_audio_path;
  // 保存済みの声を使うか(声固定中かつプリセット選択中)。
  const usePreset = canClone && lockVoice && !!clonePresetId;

  // 話者一覧が届いたら既定(先頭)話者を補完する。エンジン切替で voiceId が不正化した場合も補正する。
  useEffect(() => {
    if (!features.includes("preset_voices") || voices.length === 0) return;
    if (!voiceId || !voices.some((v) => v.id === voiceId)) setVoiceId(voices[0].id);
  }, [features, voices, voiceId]);

  // エンジンが変わったら、固定していた声(別エンジンの生成由来)は破棄する。保存済みの声(プリセット)は
  // 参照音声=音源そのものでエンジン非依存のため保持する。
  useEffect(() => {
    setLockedVoice(null);
    setReuseVoice(false);
  }, [activeId]);

  const parsed = useMemo(() => parseNarration(text, perNewlineMs), [text, perNewlineMs]);
  // 無音合計(秒・小数1桁)。所要時間の目安表示用。
  const totalPauseSec = useMemo(
    () => Math.round(parsed.pausesMs.reduce((a, b) => a + b, 0) / 100) / 10,
    [parsed],
  );

  const run = async () => {
    if (!activeId) return;
    if (parsed.segments.length === 0) {
      setError("テキストを入力してください。");
      return;
    }
    if (features.includes("preset_voices") && !voiceId) {
      setError(
        "話者一覧が読み込まれていません。公式アプリ(VOICEVOX)の起動・モデルの読み込みをご確認ください。",
      );
      return;
    }
    if (!beginGen("長文ナレーションを生成中…")) return;
    setBusy(true);
    setError(null);
    setResult(null);
    setResultUrl(null);
    setSaveMsg(null);
    try {
      // 声の決め方の優先順位: (1)保存済みの声 > (2)前回作成した声(セッション内) > (3)本文冒頭から新規作成。
      const reusing = canClone && lockVoice && !usePreset && reuseVoice && hasLockedVoice;
      // seed の解釈: 空/不正/負はランダム(サーバが確定し used_seed で返す)。声を固定済み(プリセット/再利用)
      // のときは seed 不要。
      const seedNum = seedInput.trim() === "" ? null : Number(seedInput);
      const seed =
        seedNum != null && Number.isFinite(seedNum) && seedNum >= 0 ? Math.floor(seedNum) : null;
      const res = await api.narrate({
        engine_id: activeId,
        segments: parsed.segments.map((t, k) => ({ text: t, pause_after_ms: parsed.pausesMs[k] })),
        voice_id: voiceId || null,
        // 声の記述は「本文冒頭から新規作成」する場合のみ使う(プリセット/再利用時は声が確定済み)。
        voice_design_prompt:
          !usePreset && !reusing && features.includes("voice_design")
            ? designPrompt.trim() || null
            : null,
        seed: usePreset || reusing ? null : seed,
        lock_voice: canClone ? lockVoice : false,
        clone_preset_id: usePreset ? clonePresetId : null,
        reference_audio_path: reusing ? lockedVoice?.reference_audio_path : null,
        reference_transcript: reusing ? lockedVoice?.reference_transcript : null,
        output_format: outputFormat,
        mp3_bitrate: mp3Bitrate,
        normalize_lufs: normalize ? -16 : null,
        label: "長文ナレーション",
      });
      setResult(res);
      setResultUrl(await audioUrl(res.id));
      setResultUsedPreset(usePreset);
      // 新規作成した声(プリセット由来でない)は保持して、別の文章で「前回の声を使う」で再利用できるようにする。
      if (canClone && lockVoice && res.reference_audio_path && !usePreset) {
        setLockedVoice({
          reference_audio_path: res.reference_audio_path,
          reference_transcript: res.reference_transcript,
          used_seed: res.used_seed,
        });
        setReuseVoice(true); // 次回以降は既定で同じ声を使う(別文章でも同一話者に)
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
      endGen();
    }
  };

  // 表示中の結果で使った声(基準音声)をボイスライブラリに保存し、次回以降そのまま選べるようにする。
  const saveVoice = async () => {
    if (!result?.reference_audio_path || !saveName.trim()) return;
    setSaving(true);
    setError(null);
    setSaveMsg(null);
    try {
      // 合成音声(本機能が生成)のため同意は自動付与する(実在人物のクローンではない)。
      const preset = await api.addVoiceLibrary({
        name: saveName.trim(),
        reference_audio_path: result.reference_audio_path,
        transcript: result.reference_transcript ?? undefined,
        consent_ack: true,
      });
      const list = await api.listVoiceLibrary();
      setPresets(list);
      setClonePresetId(preset.id); // 次回から自動でこの声を使う
      setSaveName("");
      setSaveMsg(`「${preset.name}」をボイスライブラリに保存しました。次回からこの声を選べます。`);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setSaving(false);
    }
  };

  // SRT字幕を保存する(ProjectPage と同方式。Tauri はネイティブ保存ダイアログ、ブラウザは <a download>)。
  const downloadSrt = async () => {
    if (!result?.srt) return;
    const filename = "narration.srt";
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
        <h1>長文ナレーション</h1>
        <p className="muted">
          この画面は<strong>起動中のエンジン</strong>でのみ使用できます。
        </p>
        <p className="error">
          エンジンが起動していません。<Link to="/">ホーム画面</Link>でエンジンを起動してください。
        </p>
      </div>
    );
  }

  return (
    <div className="page">
      <h1>長文ナレーション</h1>
      <p className="muted">
        長文を貼り付けると、<strong>改行で区切って</strong>各区間を生成し、無音を挟んで
        <strong>1つの音声ファイル</strong>に連結します。
        {canClone && <>「声を固定」で<strong>全区間を同一話者</strong>にします。</>}
        <br />
        起動中のエンジン（<strong>{activeEngine?.name ?? activeId}</strong>）で生成します。
      </p>

      <div className="panel">
        <textarea
          rows={10}
          placeholder={"長文を貼り付け\n改行で区切ると、その位置に無音が入ります\n\n空行（改行を増やす）ほど無音が長くなります"}
          aria-label="長文ナレーションのテキスト"
          value={text}
          onChange={(e) => setText(e.target.value)}
        />
        <p className="small muted" style={{ marginTop: 4 }}>
          {parsed.segments.length} 区間 / 無音合計 約 {totalPauseSec} 秒
          {parsed.segments.length > MANY_SEGMENTS &&
            "　※ 区間が多いほど生成に時間がかかります（完了までお待ちください）。"}
        </p>

        {/* 無音(1改行あたり)スライダ。連続改行(空行)でこの値が掛け算され、無音が伸びる。 */}
        <div className="param-row" style={{ marginTop: 8 }}>
          <label className="param-label" htmlFor="per-newline">
            改行1つあたりの無音
          </label>
          <input
            id="per-newline"
            type="range"
            min={0}
            max={MAX_PER_NEWLINE_MS}
            step={50}
            value={perNewlineMs}
            disabled={busy}
            onChange={(e) => setPerNewlineMs(Number(e.target.value))}
          />
          <span className="small">{perNewlineMs} ms</span>
        </div>
        <p className="small muted">
          例: 改行1つ = {perNewlineMs}ms、空行（改行2つ） ={" "}
          {Math.min(MAX_PAUSE_MS, perNewlineMs * 2)}ms の無音。
        </p>

        {/* 声の指定(エンジン機能に応じて出し分け)。プリセット使用中は声がプリセットで確定するため記述は無効。 */}
        <div className="row" style={{ marginTop: 8, flexWrap: "wrap" }}>
          {voices.length > 0 && (
            <select
              aria-label="話者"
              value={voiceId}
              disabled={busy}
              onChange={(e) => setVoiceId(e.target.value)}
            >
              {voices.map((v) => (
                <option key={v.id} value={v.id}>
                  {v.name}
                  {v.style ? `(${v.style})` : ""}
                </option>
              ))}
            </select>
          )}
          {features.includes("voice_design") && (
            <input
              style={{ flex: 1, minWidth: 200 }}
              placeholder="声の記述（例: 落ち着いた女性の声）"
              aria-label="声の記述"
              value={designPrompt}
              disabled={busy || usePreset}
              onChange={(e) => setDesignPrompt(e.target.value)}
            />
          )}
          {!features.includes("preset_voices") &&
            !features.includes("voice_design") &&
            !(canClone && lockVoice) && (
              <span className="muted small">既定の声で生成（声の詳細指定は各エンジン画面で）</span>
            )}
        </div>

        {/* 声の固定(同一話者)。クローン対応エンジンのみ表示。 */}
        {canClone && (
          <div className="card" style={{ marginTop: 12, padding: 12 }}>
            <label className="small" style={{ fontWeight: 600 }}>
              <input
                type="checkbox"
                checked={lockVoice}
                disabled={busy}
                onChange={(e) => setLockVoice(e.target.checked)}
              />{" "}
              声を固定する（全行で同一話者・推奨）
            </label>
            <p className="small muted" style={{ marginTop: 4 }}>
              {lockVoice
                ? "同じ声で全行をクローンして同一話者にします。保存済みの声を選ぶか、未選択なら本文冒頭から新しい声を作ります。"
                : "オフにすると、参照音声なしで生成するため行ごとに別の声になります。"}
            </p>
            {lockVoice && (
              <div className="param-row" style={{ marginTop: 4 }}>
                <label className="param-label" htmlFor="narration-preset">
                  保存した声を使う
                </label>
                <select
                  id="narration-preset"
                  value={clonePresetId}
                  disabled={busy}
                  onChange={(e) => setClonePresetId(e.target.value)}
                >
                  <option value="">（新しく声を作る）</option>
                  {presets.map((p) => (
                    <option key={p.id} value={p.id}>
                      {p.name}
                    </option>
                  ))}
                </select>
              </div>
            )}
            {lockVoice && !usePreset && hasSeed && (
              <div className="param-row" style={{ marginTop: 4 }}>
                <label className="param-label" htmlFor="narration-seed">
                  シード（空=ランダム）
                </label>
                <input
                  id="narration-seed"
                  type="number"
                  min={0}
                  max={2147483647}
                  step={1}
                  placeholder="空=ランダム"
                  value={seedInput}
                  disabled={busy}
                  onChange={(e) => setSeedInput(e.target.value)}
                  style={{ width: 180 }}
                />
              </div>
            )}
            {lockVoice && !usePreset && hasLockedVoice && (
              <label className="small" style={{ display: "block", marginTop: 6 }}>
                <input
                  type="checkbox"
                  checked={reuseVoice}
                  disabled={busy}
                  onChange={(e) => setReuseVoice(e.target.checked)}
                />{" "}
                前回作成した声を使う（別の文章も同じ声に・このセッション内）
              </label>
            )}
          </div>
        )}

        {/* 出力形式・正規化 */}
        <div className="row" style={{ marginTop: 12, flexWrap: "wrap", alignItems: "center" }}>
          <label className="small">
            形式{" "}
            <select
              value={outputFormat}
              disabled={busy}
              onChange={(e) => setOutputFormat(e.target.value as "wav" | "mp3" | "flac")}
            >
              <option value="wav">WAV</option>
              <option value="mp3">MP3</option>
              <option value="flac">FLAC</option>
            </select>
          </label>
          {outputFormat === "mp3" && (
            <label className="small">
              ビットレート{" "}
              <select
                value={mp3Bitrate}
                disabled={busy}
                onChange={(e) => setMp3Bitrate(Number(e.target.value) as 192 | 320)}
              >
                <option value={192}>192 kbps</option>
                <option value={320}>320 kbps</option>
              </select>
            </label>
          )}
          <label className="small">
            <input
              type="checkbox"
              checked={normalize}
              disabled={busy}
              onChange={(e) => setNormalize(e.target.checked)}
            />{" "}
            ラウドネス正規化
          </label>
        </div>

        <div className="row" style={{ marginTop: 12 }}>
          <button
            className="primary"
            // 他の生成・編集の実行中も無効化(VRAM 8GB のため同時実行は不可)。
            disabled={busy || parsed.segments.length === 0 || genActive !== null}
            onClick={run}
          >
            {busy ? "生成中…" : "生成して連結"}
          </button>
        </div>
      </div>

      {error && <p className="error">{error}</p>}

      {result && resultUrl && (
        <div className="panel">
          <h2>結果</h2>
          <p className="small muted">
            長さ 約 {Math.round(result.duration_sec * 10) / 10} 秒 / {result.segments.length} 区間。
            出力ライブラリに保存されました。
          </p>
          {/* 説明はライブのチェックボックス状態ではなく、表示中の結果(reference_audio_path の有無)を
              真実源にする。生成後に「声を固定」トグルを切り替えても表示が結果と食い違わないようにする。 */}
          {result.reference_audio_path != null && (
            <p className="small muted">
              声を固定して生成しました（全区間が同一話者）。
              {result.used_seed != null && <>　使用したシード: <strong>{result.used_seed}</strong></>}
            </p>
          )}
          <audio controls src={resultUrl} aria-label="連結したナレーション音声" />
          <div className="row" style={{ marginTop: 8, alignItems: "center" }}>
            <Link to="/library">出力ライブラリで開く</Link>
            {result.srt && <button onClick={downloadSrt}>SRT字幕を保存</button>}
          </div>

          {/* この声を保存(ボイスライブラリへ)。新規作成した声のときのみ(プリセット由来は保存済み)。 */}
          {result.reference_audio_path != null && !resultUsedPreset && (
            <div className="card" style={{ marginTop: 12, padding: 12 }}>
              <div className="small" style={{ fontWeight: 600 }}>この声を保存（次回も同じ声で生成）</div>
              <p className="small muted" style={{ marginTop: 4 }}>
                この声をボイスライブラリに保存すると、次回以降「保存した声を使う」で選んで、別の文章でも同じ声で
                生成できます（各エンジン画面のクローンでも使えます）。
              </p>
              <div className="row" style={{ marginTop: 6, flexWrap: "wrap" }}>
                <input
                  style={{ flex: 1, minWidth: 200 }}
                  placeholder="声の名前（例: ナレーター女性A）"
                  aria-label="保存する声の名前"
                  value={saveName}
                  disabled={saving}
                  onChange={(e) => setSaveName(e.target.value)}
                />
                <button disabled={saving || !saveName.trim()} onClick={saveVoice}>
                  {saving ? "保存中…" : "この声を保存"}
                </button>
              </div>
              {saveMsg && (
                <p className="small" style={{ marginTop: 6, color: "var(--accent)" }}>
                  {saveMsg}
                </p>
              )}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
