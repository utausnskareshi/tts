// エンジン専用画面。簡単/詳細モードで、機能に応じたUIを動的に構成する。

import { type ChangeEvent, useEffect, useMemo, useRef, useState } from "react";
import { Link, useLocation, useParams } from "react-router-dom";

import { api, getBaseUrl, uploadReference } from "../../api/client";
import { AccentEditor } from "../../components/AccentEditor";
import { ParamControls } from "../../components/ParamControls";
import { getEngineDraft, setEngineDraft } from "../../store/engineDraft";
import { useEngineStore } from "../../store/engines";
import { useGenerationStore } from "../../store/generation";
import type {
  AudioQuery,
  ClonePreset,
  EngineInfo,
  ParamSpec,
  ParamValue,
  SynthesisRequest,
  Voice,
} from "../../types";

// 数値パラメータを宣言レンジ(ParamSpec の min/max)へクランプする純粋関数。
// blur されない経路(slider 等以外で値が範囲外のまま残るケース)の保険として送信直前に適用する。
// - 対象は type が "int"/"float" の数値パラメータのみ(enum/bool/string/text は素通り)。
// - int は丸める。min または max が null/undefined の項目はその側だけ素通り。
// - specs に存在しない未知キーはそのまま温存する(将来の追加パラメータを壊さない)。
const clampParams = (
  params: Record<string, ParamValue>,
  specs: ParamSpec[],
): Record<string, ParamValue> => {
  const numericSpecs = new Map<string, ParamSpec>(
    specs.filter((s) => s.type === "int" || s.type === "float").map((s) => [s.key, s]),
  );
  const result: Record<string, ParamValue> = {};
  for (const [key, value] of Object.entries(params)) {
    const spec = numericSpecs.get(key);
    // 数値パラメータでない/未知キー/値が数値でない場合はそのまま温存する。
    if (spec === undefined || typeof value !== "number") {
      result[key] = value;
      continue;
    }
    let next = value;
    if (spec.min != null && next < spec.min) next = spec.min;
    if (spec.max != null && next > spec.max) next = spec.max;
    // int 型は整数へ丸める(範囲クランプ後に丸めることで min/max 境界も整数化される)。
    if (spec.type === "int") next = Math.round(next);
    result[key] = next;
  }
  return result;
};

// スタイル・感情マーカー(絵文字)のパレット。
// Irodori-TTS 公式の対応絵文字(irodori_tts/gradio_emoji_palette.py / モデル同梱 EMOJI_ANNOTATIONS.md)の
// 全45種を、公式と同じ順序・ラベル・補足説明(desc)で採用する。両ソースおよび本実装はコードポイント単位で
// 完全一致(ZWJ連結 😮‍💨=U+1F62E U+200D U+1F4A8 と単体 😮=U+1F62E、異体字セレクタ付き ⏸️/🌬️ も含む)。
// 未対応の絵文字を入れると制御トークンとして認識されず本文に残って読み上げられてしまうため、
// 公式パレットに定義された絵文字のみを、1文字も改変せずそのまま列挙する。
const EMOJI_PALETTE: { emoji: string; label: string; desc: string }[] = [
  { emoji: "👂", label: "囁き", desc: "耳元の音" },
  { emoji: "😮‍💨", label: "吐息", desc: "溜息、寝息" },
  { emoji: "⏸️", label: "間", desc: "沈黙" },
  { emoji: "🤭", label: "笑い", desc: "くすくす、含み笑い" },
  { emoji: "🥵", label: "喘ぎ", desc: "うめき声、唸り声" },
  { emoji: "📢", label: "エコー", desc: "リバーブ" },
  { emoji: "😏", label: "からかう", desc: "甘えるように" },
  { emoji: "🥺", label: "震え声", desc: "自信なさげに" },
  { emoji: "🌬️", label: "息切れ", desc: "荒い息遣い、呼吸音" },
  { emoji: "😮", label: "息をのむ", desc: "Gasp" },
  { emoji: "👅", label: "舐める音", desc: "咀嚼音、水音" },
  { emoji: "💋", label: "リップノイズ", desc: "Lip smack" },
  { emoji: "🫶", label: "優しく", desc: "Tenderly" },
  { emoji: "😭", label: "泣き声", desc: "嗚咽、悲しみ" },
  { emoji: "😱", label: "悲鳴", desc: "叫び、絶叫" },
  { emoji: "😪", label: "眠そう", desc: "気だるげに" },
  { emoji: "😴", label: "寝言", desc: "いびき" },
  { emoji: "⏩", label: "早口", desc: "一気に、急いで" },
  { emoji: "📞", label: "電話越し", desc: "スピーカー越し" },
  { emoji: "🐢", label: "ゆっくり", desc: "Slowly" },
  { emoji: "🥤", label: "飲み込む", desc: "唾を飲む音" },
  { emoji: "🤧", label: "咳・鼻", desc: "咳き込み、鼻すすり" },
  { emoji: "😒", label: "舌打ち", desc: "Tutting" },
  { emoji: "😰", label: "慌てる", desc: "動揺、緊張、どもり" },
  { emoji: "😆", label: "喜び", desc: "嬉しそうに" },
  { emoji: "💥", label: "勢いよく", desc: "力強い勢い" },
  { emoji: "😠", label: "怒り", desc: "不満げ、拗ねる" },
  { emoji: "😲", label: "驚き", desc: "感嘆" },
  { emoji: "🥱", label: "あくび", desc: "Yawn" },
  { emoji: "😖", label: "苦しげ", desc: "Agonizingly" },
  { emoji: "😟", label: "心配", desc: "不安そうに" },
  { emoji: "🫣", label: "照れ", desc: "恥ずかしそうに" },
  { emoji: "🙄", label: "呆れ", desc: "Exasperatedly" },
  { emoji: "😊", label: "楽しげ", desc: "嬉しそうに" },
  { emoji: "😎", label: "得意げ", desc: "自信ありげに" },
  { emoji: "👌", label: "相槌", desc: "頷く音" },
  { emoji: "🙏", label: "懇願", desc: "お願いするように" },
  { emoji: "🥴", label: "酔う", desc: "Drunkenly" },
  { emoji: "🎵", label: "鼻歌", desc: "Humming" },
  { emoji: "🤐", label: "口を塞ぐ", desc: "Muffled" },
  { emoji: "😌", label: "安堵", desc: "満足げに" },
  { emoji: "🤔", label: "疑問", desc: "Questioning" },
  { emoji: "💪", label: "力強く", desc: "力を込めて" },
  { emoji: "👃", label: "嗅ぐ音", desc: "匂いを嗅ぐ音" },
  { emoji: "📖", label: "朗読", desc: "ナレーション" },
];

// 言語コード(ZONOS2 等のエンジン固有コード)→日本語表示名。未知コードは生コードへフォールバックする。
// value は生コードのままバックエンドへ渡す(互換維持)。1エンジンのためにバックエンドのスキーマを
// 拡張するより、固定セットの表示名をフロントに持つ方が最小かつ安全。
const LANG_LABELS: Record<string, string> = {
  ja: "日本語",
  en: "英語",
  en_us: "英語（米）",
  en_gb: "英語（英）",
  cmn: "中国語（標準）",
  ko: "韓国語",
  fr_fr: "フランス語",
  de: "ドイツ語",
  es: "スペイン語",
  it: "イタリア語",
  pt_br: "ポルトガル語（ブラジル）",
};

interface PrefillState {
  text?: string;
  params?: Record<string, ParamValue>;
  voiceId?: string;
  designPrompt?: string;
  referencePath?: string | null;
  refTranscript?: string;
  language?: string;
  // 再生成で生成設定を正確に復元するための追加フィールド(欠落すると別音声になる)。
  morphTarget?: string;
  morphRate?: number;
  format?: "wav" | "mp3" | "flac";
  mp3Bitrate?: 192 | 320;
  normalize?: boolean;
  trim?: boolean;
  fadeMs?: number;
}

export function EnginePage() {
  const { engineId = "" } = useParams();
  const location = useLocation();
  const prefill = (location.state as PrefillState | null) ?? null;
  // 画面遷移(アンマウント)で失われた入力を復元するための下書き(#3)。ライブラリからの
  // 再生成(prefill)があるときは新内容で開くため下書きは使わない(初期化のみ。以後は保存 effect が
  // 現在値で上書きするので、次回の遷移往復ではその値が復元される)。useState 初期化子は
  // マウント時に一度だけ走るため、再マウントのたびに最新の下書きを読む。
  const draft = prefill ? undefined : getEngineDraft(engineId);

  const engines = useEngineStore((s) => s.engines);
  const statuses = useEngineStore((s) => s.statuses);
  const loadEngines = useEngineStore((s) => s.loadEngines);
  const refreshStatus = useEngineStore((s) => s.refreshStatus);
  const enginesLoading = useEngineStore((s) => s.loading);
  const enginesError = useEngineStore((s) => s.error);
  const engine: EngineInfo | undefined = engines.find((e) => e.id === engineId);

  const [mode, setMode] = useState<"simple" | "advanced">(draft?.mode ?? "simple");
  const [text, setText] = useState(prefill?.text ?? draft?.text ?? "");
  const [params, setParams] = useState<Record<string, ParamValue>>(
    prefill?.params ?? draft?.params ?? {},
  );
  const [voices, setVoices] = useState<Voice[]>([]);
  const [voiceId, setVoiceId] = useState<string>(prefill?.voiceId ?? draft?.voiceId ?? "");
  const [designPrompt, setDesignPrompt] = useState(prefill?.designPrompt ?? draft?.designPrompt ?? "");
  // 出力形式・後処理は再生成時に復元する(LibraryItem 由来の prefill)。欠落すると別音声になる。
  const [format, setFormat] = useState<"wav" | "mp3" | "flac">(
    prefill?.format ?? draft?.format ?? "wav",
  );
  // MP3 出力時のビットレート(320/192kbps)。format=mp3 のときのみ UI に表示する。
  const [mp3Bitrate, setMp3Bitrate] = useState<192 | 320>(
    prefill?.mp3Bitrate ?? draft?.mp3Bitrate ?? 192,
  );
  const [normalize, setNormalize] = useState(prefill?.normalize ?? draft?.normalize ?? false);
  const [trim, setTrim] = useState(prefill?.trim ?? draft?.trim ?? false);
  const [fadeMs, setFadeMs] = useState(prefill?.fadeMs ?? draft?.fadeMs ?? 0);
  const [audioQuery, setAudioQuery] = useState<AudioQuery | null>(draft?.audioQuery ?? null);
  // アクセント取得時にカナ記法(AquesTalk)として解釈するか。
  const [isKana, setIsKana] = useState(draft?.isKana ?? false);
  // 2話者モーフィング(VOICEVOX)。target 未選択なら通常合成。再生成時は復元する。
  const [morphTarget, setMorphTarget] = useState<string>(prefill?.morphTarget ?? draft?.morphTarget ?? "");
  const [morphRate, setMorphRate] = useState(prefill?.morphRate ?? draft?.morphRate ?? 0.5);
  // モーフィングのブレンド可能話者ID集合(VOICEVOX)。null=未取得/非対応でフィルタしない。
  const [morphableSet, setMorphableSet] = useState<Set<string> | null>(null);
  // 言語(複数対応エンジンのみUI表示。未選択ならエンジン既定)。再生成時は復元する。
  const [selectedLang, setSelectedLang] = useState<string>(prefill?.language ?? draft?.language ?? "");
  // クローン(参照音声)。再生成(参照音声を引き継ぐ)時は同意済みとみなす。
  const [consent, setConsent] = useState(Boolean(prefill?.referencePath) || (draft?.consent ?? false));
  const [referencePath, setReferencePath] = useState<string | null>(
    prefill?.referencePath ?? draft?.referencePath ?? null,
  );
  const [refTranscript, setRefTranscript] = useState(prefill?.refTranscript ?? draft?.refTranscript ?? "");
  const [uploading, setUploading] = useState(false);
  const [presets, setPresets] = useState<ClonePreset[]>([]);
  // 保存済みプリセット select の選択状態(表示と実 state を一致させるため controlled 化)。
  const [selectedPresetId, setSelectedPresetId] = useState(draft?.selectedPresetId ?? "");
  // 生成
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [resultUrl, setResultUrl] = useState<string | null>(null);
  // アクセント取得中フラグ(連打・空入力送出・生成中の発火を防ぐ)。
  const [fetchingAccent, setFetchingAccent] = useState(false);
  // アクセント取得の世代カウンタ(古いレスポンスが新しい結果を上書きする last-write レースを防ぐ)。
  const accentReqRef = useRef(0);
  // reset effect 用の「前回の依存値キー」スナップショット。下書き復元した audioQuery を、マウント時発火
  // (React.StrictMode の開発時 effect 二重実行を含む)で即破棄してしまう問題(復元の死にコード化)を防ぐ。
  // null=未初期化。依存値が「実際に変化」したときだけ破棄する(マウント・二重実行では破棄しない)。
  const prevAccentKeyRef = useRef<string | null>(null);
  // 本文テキストエリアの参照。スタイル・感情マーカー(絵文字)をカーソル位置へ挿入するために使う。
  const textRef = useRef<HTMLTextAreaElement>(null);
  // クレジットのコピー完了表示(一時的なフィードバック)。
  const [copied, setCopied] = useState(false);
  // 生成の画面横断排他(VRAM 8GB のため同時に1つだけ)。
  const genActive = useGenerationStore((s) => s.active);
  const beginGen = useGenerationStore((s) => s.begin);
  const endGen = useGenerationStore((s) => s.end);

  useEffect(() => {
    if (engines.length === 0) void loadEngines();
  }, [engines.length, loadEngines]);

  // 画面表示のたびに、対象エンジンの状態を最新化する。エンジン一覧が既にロード済みの場合
  // loadEngines は二重ロード抑止で何もしないため、他画面でのインストール/起動・停止
  // (ダウンロード管理・診断画面)が EnginePage の導入/起動バッジに反映されない。ここで補う。
  useEffect(() => {
    if (engine) void refreshStatus(engine.id);
  }, [engine?.id, refreshStatus]);

  const has = useMemo(() => {
    const features = new Set<string>(engine?.capabilities.features ?? []);
    return (name: string) => features.has(name);
  }, [engine]);

  // 内蔵話者があるエンジンは話者一覧を取得する(未導入時は失敗するため握りつぶす)。
  useEffect(() => {
    if (engine && new Set<string>(engine.capabilities.features).has("preset_voices")) {
      api
        .getVoices(engine.id)
        .then((vs) => {
          setVoices(vs);
          // prefill 由来(再生成)の voiceId が現在の一覧に無い(削除済みMYCOE話者等)場合は
          // 先頭へフォールバックする。制御 select の表示と実 state のズレ・無効IDでの合成失敗を防ぐ。
          setVoiceId((cur) => (cur && vs.some((v) => v.id === cur) ? cur : (vs[0]?.id ?? "")));
        })
        .catch(() => setVoices([]));
    }
    // 依存は engine?.id に限定する(同一 id なら engine.id/capabilities は不変のため、
    // エンジン一覧再ロードでオブジェクト参照が変わっただけの不要な再取得を防ぐ)。
  }, [engine?.id]);

  // ボイスクローン対応エンジンでは、保存済みプリセットを読み込む。
  useEffect(() => {
    if (engine && new Set<string>(engine.capabilities.features).has("voice_cloning")) {
      api
        .listVoiceLibrary()
        .then((list) => {
          setPresets(list);
          // 再生成 prefill の参照音声がプリセット由来なら、controlled select の表示を一致させる
          // (referencePath は設定済みでも selectedPresetId 初期値 "" だと「新規アップロード」表示になる)。
          // ユーザが既に選択を変えている場合は上書きしない(空のときだけ設定)。
          if (prefill?.referencePath) {
            const matched = list.find((p) => p.reference_audio_path === prefill.referencePath);
            if (matched) setSelectedPresetId((cur) => (cur === "" ? matched.id : cur));
          }
        })
        .catch(() => setPresets([]));
    }
    // 依存は engine?.id に限定する(同一 id なら engine.capabilities は不変のため、
    // エンジン一覧再ロードでオブジェクト参照が変わっただけの不要な再取得を防ぐ)。
  }, [engine?.id]);

  // ベース話者や話者一覧が変わったら、不正/同一になったブレンド先(モーフィング)を解除する
  // (base==target の self モーフィングや、存在しない話者への送出を防ぐ)。
  // ただし話者一覧が未ロード(空)の段階では正当性を判定できないため補正しない。さもないと
  // 再生成(prefill)時に morphTarget が voices 取得前に "" へ上書きされ、VOICEVOX のモーフィングが
  // 復元されない。morphing 対応エンジンは preset_voices を持ち voices は最終的に非空になるため、
  // この早期 return が解除処理を恒久的に無効化することはない(voiceId フォールバック L156 と方針を揃える)。
  // VOICEVOX: ベース話者が変わったら、ブレンド可能な話者集合を取得する。話者ペアの許諾により
  // 不可なペアを選べてしまうと生成時に 400(モーフィング不可)になるため、候補を許諾済みに絞る。
  // 取得失敗/非対応(null)時はフィルタせず従来どおり全候補を出す(機能を壊さない)。
  useEffect(() => {
    if (!engine || !new Set(engine.capabilities.features).has("morphing") || !voiceId) {
      setMorphableSet(null);
      return;
    }
    let cancelled = false;
    api
      .morphableTargets(engine.id, voiceId)
      .then((res) => {
        if (!cancelled) setMorphableSet(res.targets === null ? null : new Set(res.targets));
      })
      .catch(() => {
        if (!cancelled) setMorphableSet(null);
      });
    return () => {
      cancelled = true;
    };
    // 依存は engine?.id に限定する(同一 id なら engine.id/capabilities は不変のため、
    // エンジン一覧再ロードでオブジェクト参照が変わっただけの不要な再取得を防ぐ)。
  }, [engine?.id, voiceId]);

  useEffect(() => {
    if (voices.length === 0) return;
    // base==target・存在しない話者・(許諾集合が判明していれば)ブレンド不可の話者を解除する。
    setMorphTarget((cur) =>
      cur &&
      cur !== voiceId &&
      voices.some((v) => v.id === cur) &&
      (morphableSet === null || morphableSet.has(cur))
        ? cur
        : "",
    );
  }, [voiceId, voices, morphableSet]);

  // フォーム状態の下書きを保存する(別画面へ遷移してもアンマウントで失わないように。#3)。
  // 生成中・生成後を含め、ユーザー編集値が変わるたびに上書きし、再マウント時に復元する。
  useEffect(() => {
    setEngineDraft(engineId, {
      mode,
      text,
      params,
      voiceId,
      designPrompt,
      format,
      mp3Bitrate,
      normalize,
      trim,
      fadeMs,
      morphTarget,
      morphRate,
      language: selectedLang,
      consent,
      referencePath,
      refTranscript,
      isKana,
      selectedPresetId,
      audioQuery,
    });
  }, [
    engineId,
    mode,
    text,
    params,
    voiceId,
    designPrompt,
    format,
    mp3Bitrate,
    normalize,
    trim,
    fadeMs,
    morphTarget,
    morphRate,
    selectedLang,
    consent,
    referencePath,
    refTranscript,
    isKana,
    selectedPresetId,
    audioQuery,
  ]);

  // テキスト/話者/カナ記法が変わったら、取得済みの audio_query(編集済みアクセント)を破棄する。
  // これにより「この抑揚で生成」が古いテキスト用の抑揚を使う食い違いを物理的に排除する。
  // ただし初回マウント(復元済み audioQuery を保持)と React.StrictMode の開発時二重実行では破棄せず、
  // text/話者/カナが「実際に変化」したときだけ破棄する(依存値キーのスナップショット比較)。
  // さもないと下書き復元した audioQuery がマウント時発火で即破棄され、画面往復でアクセント編集が失われる。
  useEffect(() => {
    const key = JSON.stringify([text, voiceId, isKana]);
    if (prevAccentKeyRef.current === null) {
      prevAccentKeyRef.current = key; // 初回(復元直後)は基準キーを記録するだけで破棄しない。
      return;
    }
    if (prevAccentKeyRef.current !== key) {
      prevAccentKeyRef.current = key;
      setAudioQuery(null);
    }
  }, [text, voiceId, isKana]);

  if (!engine) {
    // ロード未確定(取得中 or 未取得)とロード完了・該当ID不在を区別し、
    // 不正/廃止IDへの遷移で永久「読み込み中」の行き止まりにならないようにする。
    const settled = !enginesLoading && engines.length > 0;
    return (
      <div className="page">
        {settled ? (
          <>
            <h1>エンジンが見つかりません</h1>
            <p className="muted">
              指定されたエンジンIDは存在しません。<Link to="/">ホームに戻る</Link>
            </p>
          </>
        ) : enginesError ? (
          <>
            <h1>エンジン</h1>
            <p className="error">バックエンドに接続できません: {enginesError}</p>
          </>
        ) : (
          <>
            <h1>エンジン</h1>
            <p>読み込み中…</p>
          </>
        )}
      </div>
    );
  }

  // 導入状態(store のステータス)。未導入なら生成を抑止し導入導線へ誘導する。
  // http_server(VOICEVOX)は起動管理が専用パネル側のため「起動中(ready=到達可能)」を導入済みとみなす。
  // py_worker/wsl_worker は install_state で判定。status 未取得(undefined)時は抑止しない。
  const status = statuses[engine.id];
  const installed =
    engine.runtime === "http_server"
      ? status?.run_state === "ready"
      : status?.install_state === "installed";
  const notInstalled = status != null && !installed;
  const notReady = status != null && status.run_state !== "ready";

  const onParam = (key: string, value: ParamValue) =>
    setParams((p) => ({ ...p, [key]: value }));
  // スタイル・感情マーカー(絵文字)をカーソル位置へ挿入する。絵文字は「効かせたいフレーズの直後」に
  // 置くほど効果が出るため(公式パレットも同挙動)、常に文末へ追記すると複数文では狙った箇所に効かない。
  // 参照不可/未フォーカス時は末尾へ追記でフォールバックする。挿入後はカーソルを絵文字直後へ復元する。
  const addEmoji = (emoji: string) => {
    const el = textRef.current;
    if (!el) {
      setText((t) => t + emoji);
      return;
    }
    const value = el.value;
    // 本文がフォーカスされている時だけカーソル位置へ挿入する。再生成や下書き復元で本文を初期投入し
    // 一度もフォーカスしていない場合、selectionStart/End は null でなく 0 を返すため、そのままだと先頭に
    // 入ってしまう。未フォーカス時は末尾へ追記し、コメントの『未フォーカス時は末尾追記』を担保する。
    const focused = document.activeElement === el;
    const start = focused ? (el.selectionStart ?? value.length) : value.length;
    const end = focused ? (el.selectionEnd ?? value.length) : value.length;
    setText(value.slice(0, start) + emoji + value.slice(end));
    const caret = start + emoji.length;
    // 制御コンポーネントのため、state 反映(再レンダー)後にカーソル位置を復元する。
    requestAnimationFrame(() => {
      el.focus();
      el.setSelectionRange(caret, caret);
    });
  };

  const fetchAccent = async () => {
    if (!voiceId) {
      setError("話者を選択してください。");
      return;
    }
    if (!text.trim()) {
      setError("テキストを入力してください。");
      return;
    }
    setError(null);
    // 世代を採番し、解決時に最新要求のときのみ反映する(text/話者を素早く変えて連打しても、
    // 後着の古いレスポンスが新しいアクセント編集内容を上書きしない)。
    const reqId = ++accentReqRef.current;
    setFetchingAccent(true);
    try {
      const q = await api.accentQuery(engine.id, { text, voice_id: voiceId, is_kana: isKana });
      if (reqId === accentReqRef.current) setAudioQuery(q);
    } catch (e) {
      if (reqId === accentReqRef.current) setError(e instanceof Error ? e.message : String(e));
    } finally {
      if (reqId === accentReqRef.current) setFetchingAccent(false);
    }
  };

  const onPickReference = async (e: ChangeEvent<HTMLInputElement>) => {
    const input = e.currentTarget; // async 後でも参照できるよう先に控える
    const file = input.files?.[0];
    if (!file) return;
    setUploading(true);
    setError(null);
    try {
      const path = await uploadReference(file);
      setReferencePath(path);
      // プリセット選択中からの差し替えなら、プリセット由来の書き起こしもクリアする
      // (新ファイルに無関係な reference_transcript が Hi-Fi クローンとして誤送出されるのを防ぐ。
      //  新規ファイル+手入力ケースを壊さないよう、プリセット選択中のときだけ消す)。
      if (selectedPresetId) setRefTranscript("");
      // ファイルを差し替えたらプリセット選択を解除し、select 表示と実 state の乖離を防ぐ。
      setSelectedPresetId("");
    } catch (err) {
      // 失敗時は直前の参照音声をクリアする(✓表示とエラーの同時表示・古い参照の誤送出を防ぐ)。
      // 書き起こしも併せて初期化し、成功パスと対称化する(null audio + 残留 transcript の不整合や、
      // 失敗後の新規アップロード成功時に旧プリセット書き起こしが残る誤送出を防ぐ)。
      setReferencePath(null);
      setRefTranscript("");
      setSelectedPresetId("");
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setUploading(false);
      // 同一ファイル再選択でも change を発火させるため value をクリアする
      // (失敗後のリトライ・同名ファイルでの差し替え再選択を機能させる)。
      input.value = "";
    }
  };

  const selectedVoice = voices.find((v) => v.id === voiceId);
  const creditText = selectedVoice ? `${engine.name}:${selectedVoice.name}` : engine.name;
  const handleCopyCredit = async () => {
    // clipboard 非対応・権限拒否・reject を握りつぶさず、成功/失敗をユーザへ明示する
    // (可視の <code> から手動コピーも可能だが、無言で何も起きない UX を避ける)。
    try {
      if (!navigator.clipboard) throw new Error("クリップボード API が利用できません");
      await navigator.clipboard.writeText(creditText);
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    } catch (e) {
      setError(`クレジットのコピーに失敗しました: ${e instanceof Error ? e.message : String(e)}`);
    }
  };
  // Hi-Fiクローン(参照音声+書き起こし)時は、括弧のボイスデザイン記述がエンジン側で
  // 無視される(VoxCPM2)。UIで明示し、送出もしない(無効な記述の保存・再prefillを防ぐ)。
  const hifiCloning = has("transcript_cloning") && Boolean(referencePath) && refTranscript.trim() !== "";
  // 2話者モーフィングが有効か(ベースと別話者が選ばれている時のみ)。
  const morphActive = has("morphing") && Boolean(morphTarget) && morphTarget !== voiceId;
  // 内蔵話者を持つエンジン(VOICEVOX)は話者選択が必須。話者未選択(voiceId="")の
  // まま送るとエンジン側で確実に 400 になるため、生成を抑止する(起動直後で話者一覧が空/
  // 取得失敗のときに発生しうる)。話者を持たないエンジンには影響しない。
  const voiceMissing = has("preset_voices") && !voiceId;

  const synth = async (useAccentQuery = false) => {
    // 他の生成・編集が実行中なら開始しない(VRAM 8GB のため同時生成を禁止。ボタンも無効化済み)。
    if (!beginGen(`${engine.name} で生成中…`)) return;
    setBusy(true);
    setError(null);
    setResultUrl(null);
    try {
      const body: SynthesisRequest = {
        engine_id: engine.id,
        text,
        voice_id: voiceId || null,
        reference_audio_path: referencePath,
        // transcript_cloning 非対応エンジン(Irodori/ZONOS2)には書き起こしを送らない(残留・誤保存防止)。
        reference_transcript: has("transcript_cloning") && refTranscript.trim() ? refTranscript.trim() : null,
        voice_design_prompt:
          has("voice_design") && designPrompt.trim() && !hifiCloning ? designPrompt.trim() : null,
        language: selectedLang || null,
        // ベースと別話者が選ばれている時のみモーフィングを送る(base==target を防ぐ二重防御)。
        morph_target_voice_id: morphActive ? morphTarget : null,
        morph_rate: morphActive ? morphRate : null,
        consent_ack: consent,
        // blur されない経路の保険として送信直前に宣言レンジへクランプする(範囲外の有効値を送らない)。
        params: clampParams(params, engine.capabilities.params),
        output_format: format,
        mp3_bitrate: mp3Bitrate,
        normalize_lufs: normalize ? -16 : null,
        trim_silence: trim,
        fade_out_ms: fadeMs > 0 ? fadeMs : null,
        audio_query: useAccentQuery && audioQuery ? (audioQuery as Record<string, unknown>) : null,
      };
      const res = await api.synthesize(body);
      const base = await getBaseUrl();
      setResultUrl(`${base}/library/${res.id}/audio`);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
      endGen();
    }
  };

  return (
    <div className="page">
      <h1>{engine.name}</h1>
      <p className="muted small">{engine.summary}</p>

      <div className="tabs">
        <button className={`tab ${mode === "simple" ? "active" : ""}`} onClick={() => setMode("simple")}>
          簡単
        </button>
        <button
          className={`tab ${mode === "advanced" ? "active" : ""}`}
          onClick={() => setMode("advanced")}
        >
          詳細
        </button>
      </div>

      {has("preset_voices") && (
        <div className="panel">
          <h2>話者</h2>
          {voices.length > 0 ? (
            <select value={voiceId} onChange={(e) => setVoiceId(e.target.value)}>
              {voices.map((v) => (
                <option key={v.id} value={v.id}>
                  {v.name}
                  {v.style ? `（${v.style}）` : ""}
                  {v.is_custom ? "［自作］" : ""}
                </option>
              ))}
            </select>
          ) : (
            <p className="muted small">話者一覧は、エンジンのインストール・起動後に取得できます。</p>
          )}
        </div>
      )}

      {has("morphing") && voices.length > 0 && (
        <div className="panel">
          <h2>2話者モーフィング</h2>
          <p className="muted small">
            上の話者をベースに、別の話者へ声質をブレンドします（話者側の許諾設定により、
            同一キャラ内のスタイル同士のみ可能な場合があります）。
          </p>
          <div className="row" style={{ marginTop: 8 }}>
            <span className="param-label">ブレンド先</span>
            <select value={morphTarget} onChange={(e) => setMorphTarget(e.target.value)}>
              <option value="">（モーフィングしない）</option>
              {voices
                // 自分自身を除外し、許諾集合が判明していればブレンド可能な話者だけに絞る
                // (不可ペアを選べないようにし、生成時の「モーフィングできません」400を未然に防ぐ)。
                .filter((v) => v.id !== voiceId && (morphableSet === null || morphableSet.has(v.id)))
                .map((v) => (
                  <option key={v.id} value={v.id}>
                    {v.name}
                    {v.style ? `（${v.style}）` : ""}
                  </option>
                ))}
            </select>
          </div>
          {morphableSet !== null &&
            voices.filter((v) => v.id !== voiceId && morphableSet.has(v.id)).length === 0 && (
              <p className="muted small" style={{ marginTop: 8 }}>
                この話者とブレンドできる話者がありません（VOICEVOX の話者ペア許諾設定によります）。
              </p>
            )}
          {morphTarget && (
            <div className="row" style={{ marginTop: 8 }}>
              <span className="param-label">ブレンド率</span>
              <input
                type="range"
                min={0}
                max={1}
                step={0.05}
                value={morphRate}
                onChange={(e) => setMorphRate(parseFloat(e.target.value))}
              />
              <span className="muted small">
                ベース {Math.round((1 - morphRate) * 100)}% / 先 {Math.round(morphRate * 100)}%
              </span>
            </div>
          )}
        </div>
      )}

      {has("voice_design") && (
        <div className="panel">
          <h2>ボイスデザイン（声を言葉で記述）</h2>
          <textarea
            rows={2}
            placeholder="例: 落ち着いた低めの女性の声、ゆっくりめ"
            value={designPrompt}
            onChange={(e) => setDesignPrompt(e.target.value)}
          />
          {hifiCloning && (
            <p className="muted small">
              ※ Hi-Fiクローン（参照音声＋書き起こし）中は、ボイスデザイン記述は無視されます。
            </p>
          )}
        </div>
      )}

      {has("voice_cloning") && (
        <div className="panel">
          <h2>ボイスクローン（参照音声）</h2>
          {presets.length > 0 && (
            <div className="row" style={{ marginBottom: 8 }}>
              <span className="param-label">保存済み</span>
              <select
                // controlled 化し、表示と実 state を一致させる(ファイル差し替え時は解除される)。
                value={selectedPresetId}
                onChange={(e) => {
                  const id = e.target.value;
                  setSelectedPresetId(id);
                  if (!id) {
                    // 「（新規アップロード）」へ戻したら前のプリセット参照をクリアし、誤送出を防ぐ。
                    setReferencePath(null);
                    setRefTranscript("");
                    return;
                  }
                  const p = presets.find((x) => x.id === id);
                  if (p) {
                    setReferencePath(p.reference_audio_path);
                    setRefTranscript(p.transcript);
                    setConsent(true);
                  }
                }}
              >
                <option value="">（新規アップロード）</option>
                {presets.map((p) => (
                  <option key={p.id} value={p.id}>
                    {p.name}
                  </option>
                ))}
              </select>
            </div>
          )}
          <label className="row">
            <input type="checkbox" checked={consent} onChange={(e) => setConsent(e.target.checked)} />
            本人、または権利者の同意を得た音声のみを使用します
          </label>
          <div className="row" style={{ marginTop: 8 }}>
            <input
              type="file"
              accept="audio/*"
              disabled={!consent || uploading}
              onChange={onPickReference}
            />
            {uploading && <span className="muted small">アップロード中…</span>}
            {referencePath && !uploading && <span className="muted small">参照音声を設定しました ✓</span>}
          </div>
          {/* 書き起こしは VoxCPM2 の Hi-Fi クローンでのみ実際に使われる(ZONOS2/Irodori は未使用)。
              transcript_cloning capability を持つエンジンのみ表示し、誤誘導を避ける。 */}
          {has("transcript_cloning") && (
            <textarea
              rows={2}
              style={{ marginTop: 8 }}
              disabled={!referencePath}
              placeholder={
                referencePath
                  ? "参照音声の書き起こし（任意・Hi-Fiクローン用。入力すると再現精度が向上します）"
                  : "参照音声をアップロードすると、書き起こし（Hi-Fiクローン用）を入力できます"
              }
              value={refTranscript}
              onChange={(e) => setRefTranscript(e.target.value)}
            />
          )}
          {has("cross_lingual") && (
            <p className="muted small">クロスリンガル（言語をまたいだ声の再現）に対応。</p>
          )}
        </div>
      )}

      {/* 言語コードを明示指定できるのは ZONOS2(wsl_worker)のみ。他エンジンは ja 固定
          またはテキストから自動判定するため、効かない言語UIは表示しない。 */}
      {engine.runtime === "wsl_worker" && engine.capabilities.languages.length > 1 && (
        <div className="panel">
          <h2>言語</h2>
          <select value={selectedLang} onChange={(e) => setSelectedLang(e.target.value)}>
            {/* 未選択時はバックエンドが ja 固定(自動判定は無い)。実体に合わせ「日本語(既定)」と明示する。 */}
            <option value="">日本語（既定）</option>
            {engine.capabilities.languages.map((l) => (
              <option key={l} value={l}>
                {LANG_LABELS[l] ?? l}
              </option>
            ))}
          </select>
        </div>
      )}

      <div className="panel">
        <h2>テキスト</h2>
        <textarea
          ref={textRef}
          rows={5}
          placeholder="読み上げるテキストを入力"
          value={text}
          onChange={(e) => setText(e.target.value)}
        />
        {/* 推奨最大文字数(max_chars=自動分割の閾値)を表示。超過は抑止せず、超過分はバックエンドが
            文単位に自動分割して合成する(表示は目安)。null のエンジン(VOICEVOX 等)では非表示。
            絵文字(サロゲート対)を1文字として数えるため code point 単位([...text])で計数する。 */}
        {engine.capabilities.max_chars != null &&
          (() => {
            const charCount = [...text].length;
            const over = charCount > engine.capabilities.max_chars;
            return (
              <p
                className="small"
                style={{ marginTop: 4, color: over ? "var(--warn)" : "var(--text-muted)" }}
              >
                {charCount} / {engine.capabilities.max_chars} 文字
                {over && `　※ 超過分は自動で文単位に分割して合成します（時間がかかります）。長文の朗読は「プロジェクト」画面も便利です。`}
              </p>
            );
          })()}
        {has("emoji_control") && (
          <div className="row" style={{ marginTop: 8, flexWrap: "wrap" }}>
            <span className="muted small">スタイル・感情マーカー:</span>
            {EMOJI_PALETTE.map((em) => (
              <button
                key={em.emoji}
                // 公式の補足説明(desc)を併記し、微妙に紛らわしい絵文字(眠そう/寝言など)を選びやすくする。
                title={`${em.label}: ${em.desc}`}
                aria-label={`${em.label}(${em.desc})を挿入`}
                onClick={() => addEmoji(em.emoji)}
              >
                {em.emoji}
              </button>
            ))}
          </div>
        )}
      </div>

      <div className="panel">
        <h2>パラメータ</h2>
        <ParamControls params={engine.capabilities.params} values={params} onChange={onParam} group="simple" />
        {mode === "advanced" && (
          <div style={{ marginTop: 12 }}>
            <ParamControls
              params={engine.capabilities.params}
              values={params}
              onChange={onParam}
              group="advanced"
            />
          </div>
        )}
      </div>

      {has("accent_editing") && (
        <div className="panel">
          <h2>アクセント・イントネーション編集</h2>
          <p className="muted small">
            テキストと話者を指定して「アクセントを取得」を押すと、モーラ単位で音高・アクセント核を手動調整できます。
          </p>
          <label className="row" style={{ marginTop: 8 }}>
            <input type="checkbox" checked={isKana} onChange={(e) => setIsKana(e.target.checked)} />
            カナ記法（AquesTalk）で入力する（上のテキストをカナ記法として解釈）
          </label>
          <div className="row" style={{ marginTop: 8 }}>
            <button
              // 連打・空入力送出・生成中の発火を防ぐ(取得中/未入力/未選択/他生成中は無効)。
              disabled={fetchingAccent || !text.trim() || !voiceId || genActive !== null}
              onClick={fetchAccent}
            >
              {fetchingAccent ? "取得中…" : "アクセントを取得"}
            </button>
            {audioQuery && (
              <button
                className="primary"
                // 空白のみは生成不可(本文が無いと抑揚適用しても無音になるため)。他の生成・編集中も無効化。
                disabled={busy || !text.trim() || notInstalled || voiceMissing || genActive !== null}
                onClick={() => synth(true)}
              >
                {busy ? "生成中…" : "この抑揚で生成"}
              </button>
            )}
          </div>
          {audioQuery && (
            <div style={{ marginTop: 12 }}>
              <AccentEditor query={audioQuery} onChange={setAudioQuery} />
            </div>
          )}
        </div>
      )}

      {mode === "advanced" && (
        <div className="panel">
          <h2>出力</h2>
          <div className="stack">
            <div className="row">
              <span className="param-label">形式</span>
              <select
                value={format}
                onChange={(e) => setFormat(e.target.value as "wav" | "mp3" | "flac")}
              >
                <option value="wav">WAV</option>
                <option value="mp3">MP3</option>
                <option value="flac">FLAC</option>
              </select>
              {format === "mp3" && (
                <select
                  aria-label="MP3 ビットレート"
                  value={mp3Bitrate}
                  onChange={(e) => setMp3Bitrate(Number(e.target.value) as 192 | 320)}
                  style={{ marginLeft: 8 }}
                >
                  <option value={192}>192kbps</option>
                  <option value={320}>320kbps</option>
                </select>
              )}
            </div>
            <label className="row">
              <input type="checkbox" checked={normalize} onChange={(e) => setNormalize(e.target.checked)} />
              ラウドネス正規化（-16 LUFS）
            </label>
            <label className="row">
              <input type="checkbox" checked={trim} onChange={(e) => setTrim(e.target.checked)} />
              前後の無音をトリム
            </label>
            <div className="row">
              <span className="param-label">フェードアウト</span>
              <input
                type="range"
                min={0}
                max={3000}
                step={100}
                value={fadeMs}
                onChange={(e) => setFadeMs(parseInt(e.target.value, 10))}
              />
              <span className="muted small">{fadeMs} ms</span>
            </div>
          </div>
        </div>
      )}

      <div className="row" style={{ marginTop: 16 }}>
        <button
          className="primary"
          // 空白のみは生成不可(無音音声の生成・ライブラリ登録を防ぐ)。他の生成・編集の
          // 実行中も無効化する(VRAM 8GB のため同時実行は不可)。
          disabled={busy || !text.trim() || notInstalled || voiceMissing || genActive !== null}
          onClick={() => synth(false)}
        >
          {busy ? "生成中…" : "音声を生成"}
        </button>
        {notInstalled &&
          (engine.runtime === "http_server" ? (
            // http_server(VOICEVOX)は「導入」概念がなく、未到達=未起動。起動/接続確認へ誘導する。
            <span className="muted small">
              このエンジンは起動していません。公式アプリを起動し、
              <Link to="/downloads">ダウンロード管理</Link>で接続を確認してください。
            </span>
          ) : (
            <span className="muted small">
              このエンジンは未導入です。
              <Link to="/downloads">ダウンロード管理</Link>から導入してください。
            </span>
          ))}
        {installed && notReady && !busy && (
          <span className="muted small">
            初回生成時はモデルの起動・読み込みに時間がかかることがあります。
          </span>
        )}
        {installed && voiceMissing && !busy && (
          <span className="muted small">
            話者を選択してください（一覧が空の場合は、公式アプリの起動・モデルの読み込みをご確認ください）。
          </span>
        )}
      </div>
      {error && <p className="error">{error}</p>}
      {resultUrl && (
        <div className="panel">
          <h2>生成結果</h2>
          <audio controls autoPlay src={resultUrl} />
          <p className="muted small">ライブラリに保存しました。</p>
          {engine.credit_required && (
            <div className="row" style={{ marginTop: 8 }}>
              <span className="muted small">クレジット:</span>
              <code>{creditText}</code>
              <button onClick={() => void handleCopyCredit()}>{copied ? "コピーしました" : "コピー"}</button>
            </div>
          )}
        </div>
      )}

      {engine.credit_required && (
        <p className="muted small" style={{ marginTop: 16 }}>
          ※ このエンジンの音声を公開する際は、規約に従いクレジット表記が必要です。
        </p>
      )}
    </div>
  );
}
