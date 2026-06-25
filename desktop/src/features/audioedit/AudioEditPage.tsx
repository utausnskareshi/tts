// 音声ファイル編集画面。
// 出力ライブラリの音声や取り込んだ外部音声を素材に、ffmpeg(バックエンド)で
// トリム/区間削除/連結/合成/効果音挿入/BGMループ等を行い、結果を新しい
// ライブラリ項目(engine_id=editor)として保存する。区間指定は波形ドラッグで行う。

import { useEffect, useMemo, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";

import { api, getBaseUrl, uploadAudio } from "../../api/client";
import { DraftNumberInput } from "../../components/DraftNumberInput";
import { useGenerationStore } from "../../store/generation";
import type { LibraryItem } from "../../types";
import { Waveform } from "./Waveform";

// --- 操作(op)の定義 ---

type OpKind = "region" | "single" | "multi" | "mix" | "pair" | "region_pair" | "split";

type Field =
  | {
      kind: "number";
      key: string;
      label: string;
      def: number;
      min?: number;
      max?: number;
      step?: number;
      unit?: string;
    }
  | { kind: "select"; key: string; label: string; def: string; options: { value: string; label: string }[] }
  | { kind: "bool"; key: string; label: string; def: boolean };

interface OpDef {
  key: string;
  label: string;
  kind: OpKind;
  min: number; // 必要な最小ソース数
  desc: string;
  fields: Field[];
  /** pair の場合の各ソースの役割表示(先頭2件)。 */
  roles?: [string, string];
}

const OPS: OpDef[] = [
  {
    key: "trim",
    label: "トリム(区間を残す)",
    kind: "region",
    min: 1,
    desc: "波形上でドラッグして選んだ区間だけを残します。",
    fields: [],
  },
  {
    key: "cut",
    label: "区間削除",
    kind: "region",
    min: 1,
    desc: "波形上で選んだ区間を削除し、前後をつなげます。",
    fields: [],
  },
  {
    key: "gain",
    label: "音量調整",
    kind: "single",
    min: 1,
    desc: "音量を dB 単位で増減します。",
    fields: [{ kind: "number", key: "db", label: "ゲイン", def: 0, min: -30, max: 30, step: 1, unit: "dB" }],
  },
  {
    key: "normalize",
    label: "ラウドネス正規化",
    kind: "single",
    min: 1,
    desc: "EBU R128 で目標ラウドネスに揃えます。",
    fields: [
      { kind: "number", key: "lufs", label: "目標ラウドネス", def: -16, min: -30, max: -6, step: 1, unit: "LUFS" },
    ],
  },
  {
    key: "fade",
    label: "フェードイン/アウト",
    kind: "single",
    min: 1,
    desc: "先頭/末尾にフェードをかけます(0で無効)。",
    fields: [
      { kind: "number", key: "in_ms", label: "フェードイン", def: 0, min: 0, max: 10000, step: 100, unit: "ms" },
      { kind: "number", key: "out_ms", label: "フェードアウト", def: 0, min: 0, max: 10000, step: 100, unit: "ms" },
    ],
  },
  {
    key: "trim_silence",
    label: "無音トリム(前後)",
    kind: "single",
    min: 1,
    desc: "先頭と末尾の無音(-50dB以下)を自動で除去します。",
    fields: [],
  },
  {
    key: "speed",
    label: "速度変更(ピッチ維持)",
    kind: "single",
    min: 1,
    desc: "再生速度を変えます。声の高さは保たれます。",
    fields: [{ kind: "number", key: "factor", label: "速度倍率", def: 1.0, min: 0.25, max: 4, step: 0.05 }],
  },
  {
    key: "reverse",
    label: "逆再生",
    kind: "single",
    min: 1,
    desc: "音声を逆再生にします。",
    fields: [],
  },
  {
    key: "convert",
    label: "形式/サンプルレート/チャンネル変換",
    kind: "single",
    min: 1,
    desc: "出力形式(下の選択)・サンプルレート・チャンネル数を変換します。",
    fields: [
      { kind: "number", key: "sample_rate", label: "サンプルレート(0=維持)", def: 0, min: 0, max: 48000, step: 1000, unit: "Hz" },
      {
        kind: "select",
        key: "channels",
        label: "チャンネル",
        def: "0",
        options: [
          { value: "0", label: "維持" },
          { value: "1", label: "モノラル" },
          { value: "2", label: "ステレオ" },
        ],
      },
    ],
  },
  {
    key: "pitch",
    label: "ピッチ変更(声の高さ)",
    kind: "single",
    min: 1,
    desc: "声の高さを半音単位で上下します(長さは維持)。",
    fields: [{ kind: "number", key: "semitones", label: "ピッチ", def: 0, min: -12, max: 12, step: 1, unit: "半音" }],
  },
  {
    key: "freq_filter",
    label: "周波数フィルタ(低域/高域カット)",
    kind: "single",
    min: 1,
    desc: "指定周波数より低い/高い成分を削ります(0で無効)。ノイズや帯域整えに。",
    fields: [
      { kind: "number", key: "low_cut_hz", label: "低域カット", def: 0, min: 0, max: 2000, step: 10, unit: "Hz" },
      { kind: "number", key: "high_cut_hz", label: "高域カット", def: 0, min: 0, max: 20000, step: 100, unit: "Hz" },
    ],
  },
  {
    key: "denoise",
    label: "ノイズ低減",
    kind: "single",
    min: 1,
    desc: "FFTベースで定常ノイズ(サーッという音)を低減します。",
    fields: [{ kind: "number", key: "amount_db", label: "低減量", def: 12, min: 0, max: 60, step: 1, unit: "dB" }],
  },
  {
    key: "insert_silence",
    label: "無音を挿入",
    kind: "single",
    min: 1,
    desc: "指定位置に、指定した長さの無音を差し込みます。",
    fields: [
      { kind: "number", key: "at_ms", label: "挿入位置", def: 0, min: 0, max: 600000, step: 100, unit: "ms" },
      { kind: "number", key: "dur_ms", label: "無音の長さ", def: 500, min: 0, max: 60000, step: 100, unit: "ms" },
    ],
  },
  {
    key: "repeat",
    label: "リピート(繰り返し)",
    kind: "single",
    min: 1,
    desc: "同じ音声を指定回数つなげて繰り返します。",
    fields: [{ kind: "number", key: "times", label: "回数", def: 2, min: 2, max: 10, step: 1, unit: "回" }],
  },
  {
    key: "equalizer",
    label: "イコライザ(3バンド)",
    kind: "single",
    min: 1,
    desc: "低音(100Hz)/中音(1kHz)/高音(8kHz)のゲインを調整します。",
    fields: [
      { kind: "number", key: "bass_db", label: "低音", def: 0, min: -15, max: 15, step: 1, unit: "dB" },
      { kind: "number", key: "mid_db", label: "中音", def: 0, min: -15, max: 15, step: 1, unit: "dB" },
      { kind: "number", key: "treble_db", label: "高音", def: 0, min: -15, max: 15, step: 1, unit: "dB" },
    ],
  },
  {
    key: "concat",
    label: "連結",
    kind: "multi",
    min: 2,
    desc: "選んだ複数の音声を上から順番につなげます。間に無音を挟めます。",
    fields: [{ kind: "number", key: "gap_ms", label: "間の無音", def: 0, min: 0, max: 5000, step: 100, unit: "ms" }],
  },
  {
    key: "crossfade",
    label: "クロスフェード連結",
    kind: "multi",
    min: 2,
    desc: "複数の音声を、重なり部分をなめらかに繋いで連結します。重なり時間は最短クリップに合わせて自動調整されます。",
    fields: [{ kind: "number", key: "cross_ms", label: "重なり時間", def: 500, min: 50, max: 5000, step: 50, unit: "ms" }],
  },
  {
    key: "mix",
    label: "合成(重ねる)",
    kind: "mix",
    min: 2,
    desc: "複数の音声を同時に重ねて1つにします。各音声ごとに開始位置・音量・左右を指定できます。",
    fields: [],
  },
  {
    key: "sfx",
    label: "効果音を挿入",
    kind: "pair",
    min: 2,
    roles: ["本体", "効果音"],
    desc: "本体音声(1番目)の指定位置に、効果音(2番目)を重ねます。本体の長さは保たれます。",
    fields: [
      { kind: "number", key: "at_ms", label: "挿入位置", def: 0, min: 0, max: 600000, step: 100, unit: "ms" },
      { kind: "number", key: "volume_db", label: "効果音の音量", def: 0, min: -30, max: 12, step: 1, unit: "dB" },
    ],
  },
  {
    key: "bgm",
    label: "BGMをループ合成",
    kind: "pair",
    min: 2,
    roles: ["音声", "BGM"],
    desc: "音声(1番目)の下に、BGM(2番目)をループさせて敷きます。音声の長さに合わせます。",
    fields: [
      { kind: "number", key: "volume_db", label: "BGM音量", def: -12, min: -40, max: 0, step: 1, unit: "dB" },
      { kind: "number", key: "fade_in_ms", label: "フェードイン", def: 0, min: 0, max: 10000, step: 100, unit: "ms" },
      { kind: "number", key: "fade_out_ms", label: "フェードアウト", def: 0, min: 0, max: 10000, step: 100, unit: "ms" },
      { kind: "bool", key: "duck", label: "音声中はBGMを自動で下げる(ダッキング)", def: false },
    ],
  },
  {
    key: "replace",
    label: "区間を別音声で置換",
    kind: "region_pair",
    min: 2,
    roles: ["置換対象", "差し込む音声"],
    desc: "1番目の音声の波形で選んだ区間を、2番目の音声(全体)で置き換えます。",
    fields: [],
  },
  {
    key: "split",
    label: "分割(複数ファイルに切り出し)",
    kind: "split",
    min: 1,
    desc: "指定した位置(秒)で音声を複数のファイルに分割します。例: 3, 7.5, 12",
    fields: [],
  },
];

type TrackParam = { offset_ms: number; volume_db: number; pan: string };

const DEFAULT_TRACK: TrackParam = { offset_ms: 0, volume_db: 0, pan: "center" };

// 1リクエストの素材数の上限。バックエンド editor._MAX_SOURCES / EditRequest.source_ids(max_length)と
// 一致させ、超過選択時はフロントで先頭64件に打ち切る(生の 422 を防ぎ「先頭N件のみ使用」と表示する)。
const MAX_SOURCES = 64;

function defaultParams(op: OpDef): Record<string, number | string | boolean> {
  const p: Record<string, number | string | boolean> = {};
  for (const f of op.fields) p[f.key] = f.def;
  return p;
}

export function AudioEditPage() {
  const [base, setBase] = useState("");
  const [library, setLibrary] = useState<LibraryItem[]>([]);
  const [filter, setFilter] = useState("");
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [opKey, setOpKey] = useState<string>(OPS[0].key);
  const [params, setParams] = useState<Record<string, number | string | boolean>>(() =>
    defaultParams(OPS[0]),
  );
  const [tracks, setTracks] = useState<Record<string, TrackParam>>({});
  const [region, setRegion] = useState<{ start: number; end: number } | null>(null);
  // 区間の数値入力(キーボード/スクリーンリーダー用の代替UI)。波形ドラッグと同じ region を更新する。
  const [regionStartInput, setRegionStartInput] = useState("");
  const [regionEndInput, setRegionEndInput] = useState("");
  const [outputFormat, setOutputFormat] = useState<"wav" | "mp3" | "flac">("wav");
  const [mp3Bitrate, setMp3Bitrate] = useState<192 | 320>(192); // MP3出力時のビットレート(kbps)
  const [splitPoints, setSplitPoints] = useState(""); // 分割位置(秒)のカンマ区切り入力
  const [running, setRunning] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [results, setResults] = useState<LibraryItem[]>([]); // 実行結果(分割は複数)
  // 生成・編集の画面横断排他(VRAM 8GB のため同時に1つだけ。生成中は編集も走らせない)。
  const genActive = useGenerationStore((s) => s.active);
  const beginGen = useGenerationStore((s) => s.begin);
  const endGen = useGenerationStore((s) => s.end);
  const [uploading, setUploading] = useState(false);
  const fileInput = useRef<HTMLInputElement>(null);
  const navigate = useNavigate();

  const op = useMemo(() => OPS.find((o) => o.key === opKey) ?? OPS[0], [opKey]);

  // silent: true のときは一覧再取得の失敗/成功でエラーバナーを触らない。
  // 編集本処理(run)成功直後の再取得が失敗しても、編集成功表示の上にエラーが出て
  // ユーザが「失敗した」と誤解するのを防ぐため(一覧の再取得失敗は編集成功表示を壊さないため握る。
  // 本処理のエラーは握りつぶさない)。初期ロード等の通常呼び出しは従来どおりエラーを表示する。
  const reload = (opts?: { silent?: boolean }) => {
    const silent = opts?.silent ?? false;
    api
      .listLibrary()
      .then((list) => {
        setLibrary(list);
        if (!silent) setError(null);
      })
      .catch((e) => {
        if (!silent) setError(e instanceof Error ? e.message : String(e));
      });
  };

  useEffect(() => {
    void getBaseUrl().then(setBase);
    reload();
  }, []);

  // 操作を切り替えたらパラメータ・区間選択・分割位置・結果をリセットする。
  useEffect(() => {
    setParams(defaultParams(op));
    setRegion(null);
    setRegionStartInput("");
    setRegionEndInput("");
    setSplitPoints("");
    setResults([]);
    setError(null);
  }, [op]);

  const toggleSelect = (id: string) => {
    const removing = selectedIds.includes(id);
    setSelectedIds((prev) => (prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id]));
    // 外したソースの mix トラック設定(開始位置/音量/パン)も破棄する。
    // 残すと、再選択時に古い設定が蘇って意図しない合成になる。
    if (removing) {
      setTracks((t) => {
        if (!(id in t)) return t;
        const next = { ...t };
        delete next[id];
        return next;
      });
    }
    setResults([]);
  };

  const move = (idx: number, dir: -1 | 1) => {
    setSelectedIds((prev) => {
      const next = [...prev];
      const j = idx + dir;
      if (j < 0 || j >= next.length) return prev;
      [next[idx], next[j]] = [next[j], next[idx]];
      return next;
    });
  };

  const setTrack = (id: string, patch: Partial<TrackParam>) => {
    setTracks((prev) => ({ ...prev, [id]: { ...DEFAULT_TRACK, ...prev[id], ...patch } }));
  };

  const onUpload = async (file: File | undefined) => {
    if (!file) return;
    setUploading(true);
    setError(null);
    try {
      const item = await uploadAudio(file);
      // 取り込んだ項目を即座にライブラリへ反映してから選択に追加する。reload は非同期で
      // 後から一覧を更新するため、これをしないと選択直後に itemById から引けず、行の表示や
      // sourceDuration(全長検証)が一時的に古いままになる(reload はサーバ正本との整合のため後追い)。
      setLibrary((prev) => (prev.some((x) => x.id === item.id) ? prev : [item, ...prev]));
      setSelectedIds((prev) => (prev.includes(item.id) ? prev : [...prev, item.id]));
      reload();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setUploading(false);
      if (fileInput.current) fileInput.current.value = "";
    }
  };

  const itemById = useMemo(() => {
    const m = new Map<string, LibraryItem>();
    for (const it of library) m.set(it.id, it);
    return m;
  }, [library]);

  const filtered = useMemo(() => {
    const q = filter.trim().toLowerCase();
    if (!q) return library;
    return library.filter(
      (it) => it.text.toLowerCase().includes(q) || it.engine_id.toLowerCase().includes(q),
    );
  }, [library, filter]);

  // 実際に使用するソース(op種別ごとに必要数だけ切り出す)。
  const usedIds = useMemo(() => {
    if (op.kind === "region" || op.kind === "single" || op.kind === "split") return selectedIds.slice(0, 1);
    if (op.kind === "pair" || op.kind === "region_pair") return selectedIds.slice(0, 2);
    // multi/mix は素材数の上限(MAX_SOURCES)で打ち切る。超過分は「先頭N件のみ使用」と表示され、
    // バックエンドの 422(source_ids 上限)に到達させない。
    return selectedIds.slice(0, MAX_SOURCES);
  }, [op.kind, selectedIds]);

  // 波形対象(先頭ソース)が変わったら、旧ソースで選択した区間・分割位置を破棄する。
  // これをしないと素材Aで選んだ区間/位置のまま素材Bを処理し、空/誤った出力になり得る。
  useEffect(() => {
    setRegion(null);
    setRegionStartInput("");
    setRegionEndInput("");
    setSplitPoints("");
  }, [usedIds[0]]);

  // 区間の数値入力(開始/終了秒)を反映する。両方が有効で start<end のときだけ region を確定する。
  const applyRegionInput = (startStr: string, endStr: string) => {
    // 空欄(クリア/入力途中)は未確定として扱う。Number("")=0 のため、空欄を先に弾かないと
    // 開始欄が空でも 0 始まりの区間を黙って確定してしまう。
    if (startStr.trim() === "" || endStr.trim() === "") {
      setRegion(null);
      return;
    }
    const s = Number(startStr);
    let e = Number(endStr);
    if (!(Number.isFinite(s) && Number.isFinite(e) && s >= 0 && e > s)) {
      setRegion(null); // 不完全/不正な入力中は未確定扱い(canRun=false)
      return;
    }
    // HTML の max 属性は手入力を制限しないため、全長が判明していれば上限を担保する(split と整合)。
    // 開始秒が全長以上なら空区間になるため未確定に、終了秒は全長へクランプする。
    if (sourceDuration != null) {
      if (s >= sourceDuration) {
        setRegion(null);
        return;
      }
      if (e > sourceDuration) {
        e = round2(sourceDuration);
        // クランプ後の値を終了欄にも反映し、入力欄/region/波形ハイライトの表示を一致させる
        // (生値が残ると「999秒のつもりで実処理は全長」という乖離が起きるため)。
        setRegionEndInput(String(e));
      }
    }
    setRegion({ start: s, end: e });
  };

  // 先頭ソースの全長(秒)。分割位置の上限チェックに使う(未取得中は null)。
  const sourceDuration = useMemo(
    () => itemById.get(usedIds[0])?.duration_sec ?? null,
    [itemById, usedIds],
  );

  // 分割位置(秒)の入力をパースする(正の有限数・全長未満のみ、昇順・重複排除)。
  // 全長以上の点はバックエンドで黙って捨てられるため、フロントでも除外して件数表示を一致させる。
  const parsedPoints = useMemo(() => {
    const nums = splitPoints
      .split(/[,、\s]+/)
      .map((s) => Number(s))
      .filter(
        (n) =>
          Number.isFinite(n) && n > 0 && (sourceDuration == null || n < sourceDuration - 0.01),
      );
    // 分割点はサーバ上限(_MAX_SPLIT_POINTS=200)に合わせて打ち切り、生の 422 を防ぐ。
    return Array.from(new Set(nums))
      .sort((a, b) => a - b)
      .slice(0, 200);
  }, [splitPoints, sourceDuration]);

  // 有効な分割点がサーバ上限(200)を超えた件数(超過分は打ち切られ無視される。注意表示用)。
  const truncatedPoints = useMemo(() => {
    const valid = new Set(
      splitPoints
        .split(/[,、\s]+/)
        .map((s) => Number(s))
        .filter(
          (n) =>
            Number.isFinite(n) && n > 0 && (sourceDuration == null || n < sourceDuration - 0.01),
        ),
    ).size;
    return valid > 200 ? valid - 200 : 0;
  }, [splitPoints, sourceDuration]);

  // 入力されたが全長を超えるため無視される点の数(注意表示用)。
  const droppedPoints = useMemo(() => {
    if (sourceDuration == null) return 0;
    const raw = splitPoints
      .split(/[,、\s]+/)
      .map((s) => Number(s))
      .filter((n) => Number.isFinite(n) && n > 0);
    return raw.filter((n) => n >= sourceDuration - 0.01).length;
  }, [splitPoints, sourceDuration]);

  const usesRegion = op.kind === "region" || op.kind === "region_pair";

  const canRun = useMemo(() => {
    if (selectedIds.length < op.min) return false;
    // 波形側 finishDrag の確定閾値(>0.01)と揃える。ちょうど0.01の確定済み region も実行可能にする。
    if (usesRegion && (!region || region.end - region.start < 0.01)) return false;
    if (op.kind === "split" && parsedPoints.length === 0) return false;
    // convert は「何も変えない」と無変換コピーが量産されるため、最低1つの変更を要求する
    // (サンプルレート>0 / チャンネル変更 / 出力形式が元と異なる、のいずれか)。
    if (op.key === "convert") {
      const srcFmt = itemById.get(usedIds[0])?.audio_format;
      const changed =
        Number(params.sample_rate ?? 0) > 0 ||
        String(params.channels ?? "0") !== "0" ||
        (srcFmt != null && outputFormat !== srcFmt);
      if (!changed) return false;
    }
    return true;
  }, [
    selectedIds.length,
    op.min,
    op.kind,
    op.key,
    usesRegion,
    region,
    parsedPoints.length,
    params,
    outputFormat,
    usedIds,
    itemById,
  ]);

  const buildParams = (): Record<string, unknown> => {
    if (usesRegion) {
      return { start: region?.start ?? 0, end: region?.end ?? 0 };
    }
    if (op.kind === "mix") {
      return {
        tracks: usedIds.map((id) => ({ ...DEFAULT_TRACK, ...tracks[id] })),
      };
    }
    const out: Record<string, unknown> = {};
    for (const f of op.fields) {
      const v = params[f.key];
      if (f.kind === "number") out[f.key] = Number(v);
      else if (f.kind === "bool") out[f.key] = Boolean(v);
      else out[f.key] = v;
    }
    return out;
  };

  const run = async () => {
    if (!canRun) return;
    // 他の生成・編集が実行中なら開始しない(VRAM/負荷保護のため同時実行を禁止。ボタンも無効化済み)。
    if (!beginGen("音声編集を実行中…")) return;
    setRunning(true);
    setError(null);
    setResults([]);
    try {
      if (op.kind === "split") {
        // 分割は複数ファイルを返す専用エンドポイント。
        const items = await api.editorSplit({
          source_id: usedIds[0],
          points: parsedPoints,
          output_format: outputFormat,
          mp3_bitrate: mp3Bitrate,
        });
        setResults(items);
      } else {
        const item = await api.editorRun({
          op: op.key,
          source_ids: usedIds,
          params: buildParams(),
          output_format: outputFormat,
          mp3_bitrate: mp3Bitrate,
        });
        setResults([item]);
      }
      // 結果を素材一覧にも反映(続けて編集できるように)。再取得失敗は編集成功表示を壊さないため握る。
      reload({ silent: true });
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setRunning(false);
      endGen();
    }
  };

  const waveSrc = usedIds[0] && base ? `${base}/library/${usedIds[0]}/audio` : "";

  return (
    <div className="page">
      <h1>音声ファイル編集</h1>
      <p className="muted small">
        出力ライブラリの音声や取り込んだ外部音声を、切り取り・連結・合成・BGM/効果音の重ねなどで編集します。
        結果は出力ライブラリに保存されます。
      </p>
      {error && <p className="error">{error}</p>}

      {/* 1) 素材選択 */}
      <div className="panel">
        <div className="row spread">
          <h2 style={{ margin: 0 }}>1. 素材を選ぶ</h2>
          <div className="row">
            <input
              ref={fileInput}
              type="file"
              accept="audio/*,.wav,.mp3,.flac,.ogg,.m4a"
              style={{ display: "none" }}
              onChange={(e) => void onUpload(e.target.files?.[0])}
            />
            <button onClick={() => fileInput.current?.click()} disabled={uploading}>
              {uploading ? "取り込み中…" : "外部ファイルを取り込む"}
            </button>
          </div>
        </div>

        <input
          placeholder="テキスト/エンジンで絞り込み"
          value={filter}
          onChange={(e) => setFilter(e.target.value)}
          style={{ marginTop: 12, width: 280 }}
        />

        {library.length === 0 ? (
          <p className="muted" style={{ marginTop: 12 }}>
            素材がありません。エンジンで音声を生成するか、外部ファイルを取り込んでください。
          </p>
        ) : (
          <div style={{ maxHeight: 220, overflowY: "auto", marginTop: 12 }}>
            <table className="table">
              <thead>
                <tr>
                  <th style={{ width: 36 }} />
                  <th>テキスト</th>
                  <th>エンジン</th>
                  <th>長さ</th>
                  <th>試聴</th>
                </tr>
              </thead>
              <tbody>
                {filtered.map((it) => {
                  const checked = selectedIds.includes(it.id);
                  return (
                    <tr
                      key={it.id}
                      style={{ background: checked ? "var(--accent-soft)" : undefined, cursor: "pointer" }}
                      onClick={() => toggleSelect(it.id)}
                    >
                      <td onClick={(e) => e.stopPropagation()}>
                        <input type="checkbox" checked={checked} onChange={() => toggleSelect(it.id)} />
                      </td>
                      <td title={it.text}>{truncate(it.text, 28)}</td>
                      <td>{it.engine_id}</td>
                      <td>{it.duration_sec.toFixed(1)}秒</td>
                      <td onClick={(e) => e.stopPropagation()}>
                        {base && (
                          <audio
                            controls
                            preload="none"
                            src={`${base}/library/${it.id}/audio`}
                            style={{ height: 28, width: 180 }}
                          />
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}

        {/* 選択中のソース(順序＝処理順。連結/合成/効果音/BGMで意味を持つ) */}
        {selectedIds.length > 0 && (
          <div style={{ marginTop: 12 }}>
            <div className="param-label" style={{ marginBottom: 6 }}>
              選択中({selectedIds.length}件) — 上から処理順
            </div>
            <div className="stack" style={{ gap: 6 }}>
              {selectedIds.map((id, idx) => {
                const it = itemById.get(id);
                const used = idx < usedIds.length;
                const role =
                  (op.kind === "pair" || op.kind === "region_pair") && op.roles && idx < 2
                    ? op.roles[idx]
                    : null;
                return (
                  <div
                    key={id}
                    className="row spread"
                    style={{
                      padding: "6px 10px",
                      border: "1px solid var(--border)",
                      borderRadius: 8,
                      opacity: used ? 1 : 0.45,
                    }}
                  >
                    <div className="row" style={{ gap: 8 }}>
                      <span className="muted small">{idx + 1}.</span>
                      {role && <span className="badge">{role}</span>}
                      <span>{it ? truncate(it.text, 30) : id}</span>
                      {it && <span className="muted small">({it.engine_id})</span>}
                    </div>
                    <div className="row" style={{ gap: 4 }}>
                      <button
                        onClick={() => move(idx, -1)}
                        disabled={idx === 0}
                        title="上へ"
                        aria-label={`${idx + 1}番目を上へ移動`}
                      >
                        ↑
                      </button>
                      <button
                        onClick={() => move(idx, 1)}
                        disabled={idx === selectedIds.length - 1}
                        title="下へ"
                        aria-label={`${idx + 1}番目を下へ移動`}
                      >
                        ↓
                      </button>
                      <button
                        onClick={() => toggleSelect(id)}
                        title="外す"
                        aria-label={`${idx + 1}番目を選択から外す`}
                      >
                        ×
                      </button>
                    </div>
                  </div>
                );
              })}
            </div>
            {usedIds.length < selectedIds.length && (
              <p className="muted small" style={{ marginTop: 6 }}>
                この操作では先頭{usedIds.length}件のみ使用します(薄い行は未使用)。
              </p>
            )}
          </div>
        )}
      </div>

      {/* 2) 操作選択 */}
      <div className="panel">
        <h2>2. 操作を選ぶ</h2>
        <div className="param-row">
          <label className="param-label">操作</label>
          <select value={opKey} onChange={(e) => setOpKey(e.target.value)} style={{ width: 320 }}>
            {OPS.map((o) => (
              <option key={o.key} value={o.key}>
                {o.label}
              </option>
            ))}
          </select>
        </div>
        <p className="muted small" style={{ marginTop: 8 }}>
          {op.desc}
        </p>
        {selectedIds.length < op.min && (
          <p className="error small">この操作には素材が{op.min}件以上必要です。</p>
        )}
      </div>

      {/* 3) パラメータ */}
      <div className="panel">
        <h2>3. パラメータ</h2>

        {/* 区間選択(波形): トリム/区間削除/区間置換 */}
        {usesRegion &&
          (waveSrc ? (
            <>
              {op.kind === "region_pair" && (
                <p className="muted small" style={{ marginTop: 0 }}>
                  「置換対象」(1番目)の波形です。ドラッグで置換区間を選び、「差し込む音声」(2番目)を選択してください。
                </p>
              )}
              <Waveform
                src={waveSrc}
                value={region}
                onSelect={(s, e) => {
                  if (e > s) {
                    // 2桁に丸めて数値入力欄と表示を揃える(ffmpeg側は :.3f 整形なので影響なし)。
                    const r = { start: round2(s), end: round2(e) };
                    setRegion(r);
                    setRegionStartInput(String(r.start));
                    setRegionEndInput(String(r.end));
                  } else {
                    setRegion(null);
                    setRegionStartInput("");
                    setRegionEndInput("");
                  }
                }}
              />
              {/* キーボード/スクリーンリーダー向けの数値入力(波形ドラッグと同じ region を更新) */}
              <div className="param-group" style={{ marginTop: 8 }}>
                <div className="param-row">
                  <label className="param-label" htmlFor="region-start">
                    開始 (秒)
                  </label>
                  <input
                    id="region-start"
                    className="num-input"
                    type="number"
                    min={0}
                    max={sourceDuration ?? undefined}
                    step={0.01}
                    value={regionStartInput}
                    onChange={(e) => {
                      setRegionStartInput(e.target.value);
                      applyRegionInput(e.target.value, regionEndInput);
                    }}
                  />
                </div>
                <div className="param-row">
                  <label className="param-label" htmlFor="region-end">
                    終了 (秒)
                  </label>
                  <input
                    id="region-end"
                    className="num-input"
                    type="number"
                    min={0}
                    max={sourceDuration ?? undefined}
                    step={0.01}
                    value={regionEndInput}
                    onChange={(e) => {
                      setRegionEndInput(e.target.value);
                      applyRegionInput(regionStartInput, e.target.value);
                    }}
                  />
                </div>
              </div>
            </>
          ) : (
            <p className="muted">先に素材を選んでください。</p>
          ))}

        {/* 分割: 波形(位置確認用)＋分割位置の数値入力 */}
        {op.kind === "split" &&
          (waveSrc ? (
            <div className="stack">
              <Waveform src={waveSrc} />
              <div className="param-row">
                <label className="param-label" htmlFor="split-points">
                  分割位置(秒)
                </label>
                <input
                  id="split-points"
                  placeholder="例: 3, 7.5, 12"
                  value={splitPoints}
                  onChange={(e) => setSplitPoints(e.target.value)}
                  style={{ width: 280 }}
                />
              </div>
              <p className="muted small">
                {parsedPoints.length > 0
                  ? `${parsedPoints.length}箇所で分割 → ${parsedPoints.length + 1}個のファイル (位置: ${parsedPoints.join(", ")}秒)`
                  : "カンマ区切りで分割したい秒数を入力してください。"}
              </p>
              {droppedPoints > 0 && (
                <p className="error small">
                  全長({sourceDuration?.toFixed(1)}秒)付近以降の分割位置{droppedPoints}件は無視されます。
                </p>
              )}
              {truncatedPoints > 0 && (
                <p className="error small">
                  分割位置は最大200箇所までです。超過した{truncatedPoints}件は無視されます。
                </p>
              )}
            </div>
          ) : (
            <p className="muted">先に素材を1件選んでください。</p>
          ))}

        {/* 合成(mix): ソースごとのトラック設定 */}
        {op.kind === "mix" && (
          <div className="stack">
            {usedIds.length === 0 && <p className="muted">先に素材を2件以上選んでください。</p>}
            {usedIds.map((id, idx) => {
              const it = itemById.get(id);
              const t = { ...DEFAULT_TRACK, ...tracks[id] };
              return (
                <div key={id} style={{ border: "1px solid var(--border)", borderRadius: 8, padding: 10 }}>
                  <div className="param-label" style={{ marginBottom: 8 }}>
                    {idx + 1}. {it ? truncate(it.text, 30) : id}
                  </div>
                  <div className="param-group">
                    <div className="param-row">
                      <label className="param-label">開始位置 (ms)</label>
                      <DraftNumberInput
                        className="num-input"
                        int
                        min={0}
                        max={600000}
                        step={100}
                        value={t.offset_ms}
                        onChange={(v) => setTrack(id, { offset_ms: v })}
                      />
                    </div>
                    <div className="param-row">
                      <label className="param-label">音量 (dB)</label>
                      <DraftNumberInput
                        className="num-input"
                        min={-30}
                        max={12}
                        step={1}
                        value={t.volume_db}
                        onChange={(v) => setTrack(id, { volume_db: v })}
                      />
                    </div>
                    <div className="param-row">
                      <label className="param-label">左右(パン)</label>
                      <select value={t.pan} onChange={(e) => setTrack(id, { pan: e.target.value })}>
                        <option value="center">中央</option>
                        <option value="left">左</option>
                        <option value="right">右</option>
                      </select>
                    </div>
                  </div>
                </div>
              );
            })}
          </div>
        )}

        {/* 通常のフィールド(single/multi/pair) */}
        {op.fields.length > 0 && (
          <div className="param-group">
            {op.fields.map((f) => (
              <div className="param-row" key={f.key}>
                <label className="param-label">
                  {f.label}
                  {f.kind === "number" && f.unit ? ` (${f.unit})` : ""}
                </label>
                {f.kind === "number" && (
                  <DraftNumberInput
                    className="num-input"
                    min={f.min}
                    max={f.max}
                    step={f.step}
                    // op切替直後は params がまだ旧opのキーのため、欠落時は既定値で表示する(NaN回避)。
                    value={Number(params[f.key] ?? f.def)}
                    onChange={(v) => setParams((p) => ({ ...p, [f.key]: v }))}
                  />
                )}
                {f.kind === "select" && (
                  <select
                    value={String(params[f.key] ?? f.def)}
                    onChange={(e) => setParams((p) => ({ ...p, [f.key]: e.target.value }))}
                  >
                    {f.options.map((o) => (
                      <option key={o.value} value={o.value}>
                        {o.label}
                      </option>
                    ))}
                  </select>
                )}
                {f.kind === "bool" && (
                  <input
                    type="checkbox"
                    checked={Boolean(params[f.key])}
                    onChange={(e) => setParams((p) => ({ ...p, [f.key]: e.target.checked }))}
                  />
                )}
              </div>
            ))}
          </div>
        )}

        {op.kind === "single" && op.fields.length === 0 && (
          <p className="muted small">この操作にパラメータはありません。</p>
        )}

        {/* 出力形式 */}
        <div className="param-row" style={{ marginTop: 12 }}>
          <label className="param-label">出力形式</label>
          <select
            value={outputFormat}
            onChange={(e) => setOutputFormat(e.target.value as "wav" | "mp3" | "flac")}
            style={{ width: 120 }}
          >
            <option value="wav">WAV</option>
            <option value="mp3">MP3</option>
            <option value="flac">FLAC</option>
          </select>
          {outputFormat === "mp3" && (
            <select
              aria-label="MP3 ビットレート"
              value={mp3Bitrate}
              onChange={(e) => setMp3Bitrate(Number(e.target.value) as 192 | 320)}
              style={{ marginLeft: 8, width: 120 }}
            >
              <option value={192}>192kbps</option>
              <option value={320}>320kbps</option>
            </select>
          )}
        </div>
      </div>

      {/* 4) 実行 */}
      <div className="row" style={{ marginTop: 16, gap: 12 }}>
        <button
          className="primary"
          onClick={() => void run()}
          // 他の生成・編集の実行中も無効化(VRAM 8GB/負荷保護のため同時実行は不可)。
          disabled={!canRun || running || genActive !== null}
        >
          {running ? "編集中…" : "編集を実行"}
        </button>
        {!canRun && selectedIds.length >= op.min && usesRegion && (
          <span className="muted small">波形上で区間をドラッグして選択してください。</span>
        )}
        {!canRun && selectedIds.length >= op.min && op.key === "convert" && (
          <span className="muted small">
            サンプルレート・チャンネル・出力形式のいずれかを変更してください（無変更だとコピーになります）。
          </span>
        )}
        {!canRun && selectedIds.length >= op.min && op.kind === "split" && parsedPoints.length === 0 && (
          // 有効な分割位置が無い理由をボタン直下で常に明示する。全長超過のみ入力した場合
          // (droppedPoints>0)は「無視される」案内だけでは実行不可の理由が伝わらないため出し分ける。
          <span className="muted small">
            {droppedPoints > 0
              ? "有効な分割位置がありません。全長未満の位置を入力してください。"
              : "分割位置(秒)を入力してください。"}
          </span>
        )}
      </div>

      {/* 結果 */}
      {results.length > 0 && (
        <div className="panel">
          <h2>結果</h2>
          <p className="small">
            出力ライブラリに{results.length > 1 ? `${results.length}件 ` : ""}保存しました。
          </p>
          <div className="stack" style={{ gap: 10 }}>
            {results.map((r) => (
              <div key={r.id}>
                <div className="param-label small">
                  {r.text}（長さ {r.duration_sec.toFixed(1)}秒 / {r.audio_format.toUpperCase()}）
                </div>
                {base && (
                  <audio controls src={`${base}/library/${r.id}/audio`} style={{ width: "100%", marginTop: 4 }} />
                )}
              </div>
            ))}
          </div>
          <div className="row" style={{ marginTop: 10 }}>
            <button onClick={() => navigate("/library")}>出力ライブラリで開く(保存・ダウンロード)</button>
          </div>
        </div>
      )}
    </div>
  );
}

function truncate(s: string, n: number): string {
  return s.length > n ? `${s.slice(0, n)}…` : s;
}

/**
 * 数値入力(下書き文字列方式)。全消去・途中入力・先頭マイナス符号を許容し、
 * 有効数値のときだけ親へ通知、フォーカス離脱時に min/max へクランプする。
 * 生の type=number + Number(value) では空欄が 0 に化け、負値の入力途中も壊れるため使う。
 */
/** 秒を小数2桁に丸める(波形ドラッグ結果と数値入力欄の表示精度を揃える)。 */
function round2(n: number): number {
  return Math.round(n * 100) / 100;
}
