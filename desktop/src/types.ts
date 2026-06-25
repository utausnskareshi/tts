// バックエンド(tts_backend)の pydantic モデルに対応する TypeScript 型定義。
// バックエンドの domain モデルと1対1で対応させ、型の齟齬を防ぐ。

export type ParamType = "float" | "int" | "bool" | "enum" | "string" | "text";
export type ParamGroup = "simple" | "advanced";
export type ParamValue = number | boolean | string;

export interface EnumOption {
  value: string;
  label: string;
}

export interface ParamSpec {
  key: string;
  label: string;
  type: ParamType;
  group: ParamGroup;
  default: ParamValue | null;
  min: number | null;
  max: number | null;
  step: number | null;
  options: EnumOption[] | null;
  unit: string | null;
  description: string | null;
}

export type EngineFeature =
  | "voice_cloning"
  | "voice_design"
  | "cross_lingual"
  | "emotion_control"
  | "emoji_control"
  | "accent_editing"
  | "preset_voices"
  | "custom_models"
  | "streaming"
  | "multi_speaker"
  | "morphing"
  | "transcript_cloning";

export type EngineRuntime = "http_server" | "py_worker" | "wsl_worker";

export interface EngineCapabilities {
  features: EngineFeature[];
  params: ParamSpec[];
  sample_rate: number;
  languages: string[];
  max_chars: number | null;
}

export interface EngineInfo {
  id: string;
  name: string;
  runtime: EngineRuntime;
  summary: string;
  homepage: string | null;
  license: string | null;
  requires_gpu: boolean;
  approx_vram_mb: number | null;
  heavy: boolean;
  credit_required: boolean;
  capabilities: EngineCapabilities;
}

export type InstallState = "not_installed" | "installing" | "installed" | "error";
export type RunState = "stopped" | "loading" | "ready" | "error";

export interface EngineStatus {
  engine_id: string;
  install_state: InstallState;
  run_state: RunState;
  vram_loaded: boolean;
  message: string | null;
  disk_bytes: number | null;
}

export interface Voice {
  id: string;
  name: string;
  style: string | null;
  language: string | null;
  is_custom: boolean;
  sample_url: string | null;
}

// VOICEVOX の audio_query 構造(アクセント編集用)。外部APIのため緩く型付けする。
export interface Mora {
  text: string;
  consonant: string | null;
  consonant_length: number | null;
  vowel: string;
  vowel_length: number;
  pitch: number;
}

export interface AccentPhrase {
  moras: Mora[];
  accent: number;
  pause_mora: Mora | null;
  is_interrogative: boolean;
}

export interface AudioQuery {
  accent_phrases: AccentPhrase[];
  speedScale: number;
  pitchScale: number;
  intonationScale: number;
  volumeScale: number;
  prePhonemeLength: number;
  postPhonemeLength: number;
  outputSamplingRate: number;
  outputStereo: boolean;
  kana: string;
  [key: string]: unknown;
}

export interface SynthesisRequest {
  engine_id: string;
  text: string;
  voice_id?: string | null;
  clone_preset_id?: string | null;
  reference_audio_path?: string | null;
  reference_transcript?: string | null;
  voice_design_prompt?: string | null;
  language?: string | null;
  // VOICEVOX 2話者モーフィング(voice_id を base、これを target にブレンド)。
  morph_target_voice_id?: string | null;
  morph_rate?: number | null;
  // クローン(参照音声)使用時の同意確認。サーバ側で必須チェックされる。
  consent_ack?: boolean;
  params: Record<string, ParamValue>;
  output_format?: "wav" | "mp3" | "flac";
  // MP3 のビットレート(kbps)。output_format="mp3" のときのみ意味を持つ。
  mp3_bitrate?: 192 | 320;
  normalize_lufs?: number | null;
  trim_silence?: boolean;
  fade_out_ms?: number | null;
  // 手動編集済みのエンジン固有クエリ(VOICEVOX audio_query 等)。
  audio_query?: Record<string, unknown> | null;
}

export interface SynthesisResult {
  id: string;
  engine_id: string;
  audio_path: string;
  sample_rate: number;
  duration_sec: number;
  created_at: string;
}

export interface LibraryItem {
  id: string;
  engine_id: string;
  text: string;
  voice_label: string | null;
  voice_id: string | null;
  voice_design_prompt: string | null;
  reference_audio_path: string | null;
  reference_transcript: string | null;
  language: string | null;
  // 再生成で生成設定を復元するための追加フィールド。
  morph_target_voice_id: string | null;
  morph_rate: number | null;
  normalize_lufs: number | null;
  trim_silence: boolean | null;
  fade_out_ms: number | null;
  params_json: string;
  audio_path: string;
  sample_rate: number;
  duration_sec: number;
  audio_format: string;
  created_at: string;
  favorite: boolean;
  tags: string;
}

export interface GpuInfo {
  name: string;
  total_mb: number;
  used_mb: number;
  free_mb: number;
}

export interface EngineDiskInfo {
  id: string;
  name: string;
  runtime: string;
  installed: boolean;
  disk_bytes: number;
  requires_gpu: boolean;
  approx_vram_mb: number | null;
  vram_fits: boolean;
}

export interface WslPrereqItem {
  key: string;
  label: string;
  ok: boolean;
  hint: string | null;
}

export interface WslPrereqReport {
  wsl_available: boolean;
  distro: string | null;
  checked: boolean;
  items: WslPrereqItem[];
  all_ok: boolean;
}

export interface WslStatus {
  feature_ready: boolean; // WSL2 機能(カーネル/VMプラットフォーム)が利用可能か
  distro_registered: boolean; // アプリ専用ディストロが作成済みか
  distro_name: string;
}

// VOICEVOX ENGINE(単体)の自動セットアップ状態。
export interface VoicevoxVariantInfo {
  key: string; // "cpu" | "gpu"
  label: string;
  use_gpu: boolean;
}

export interface VoicevoxStatus {
  installed: boolean; // run.exe が展開済みか
  installed_variant: string | null; // 導入済み版(cpu/gpu)
  running: boolean; // 本アプリが起動したプロセスが生存しているか
  reachable: boolean; // :50021 に到達できるか(外部起動も含む)
  installing: boolean; // セットアップ実行中か
  disk_bytes: number;
  phase: string; // idle | downloading | extracting | done | error
  progress: number; // 0.0-1.0
  message: string;
  error: string | null;
  variants: VoicevoxVariantInfo[];
}

export interface Diagnostics {
  gpu: GpuInfo | null;
  ffmpeg_available: boolean;
  wsl_available: boolean;
  loaded_engine_ids: string[];
  data_dir: string;
  engines: EngineDiskInfo[];
}

export interface PronunciationEntry {
  id: string;
  surface: string;
  reading: string;
  enabled: boolean;
  created_at: string;
}

export interface ClonePreset {
  id: string;
  name: string;
  reference_audio_path: string;
  transcript: string;
  consent_ack: boolean;
  created_at: string;
}

export interface SynthesisSegment {
  engine_id: string;
  text: string;
  voice_id?: string | null;
  voice_design_prompt?: string | null;
  reference_audio_path?: string | null;
  reference_transcript?: string | null;
  language?: string | null;
  consent_ack?: boolean;
  params?: Record<string, ParamValue>;
  speaker_label?: string | null;
  pause_after_ms?: number;
}

export interface SegmentTiming {
  index: number;
  start_sec: number;
  end_sec: number;
  text: string;
  speaker_label: string | null;
}

export interface BatchResult {
  id: string;
  audio_path: string;
  sample_rate: number;
  duration_sec: number;
  created_at: string;
  segments: SegmentTiming[];
  srt: string;
}

// 長文ナレーション(話者固定)の結果。連結音声・SRT に加え、再現/再利用のための情報を含む。
export interface NarrateResult extends BatchResult {
  used_seed: number | null; // 使用した seed(seed 対応エンジンのみ)
  reference_audio_path: string | null; // 全区間で使った基準音声(refs パス)。同じ声の再利用に使う
  reference_transcript: string | null; // 基準音声の書き起こし
}
