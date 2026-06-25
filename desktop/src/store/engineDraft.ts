// エンジン生成画面(EnginePage)のフォーム下書きを、画面遷移(アンマウント)をまたいで保持する。
//
// EnginePage の入力(テキスト・話者・パラメータ・モーフィング・出力設定など)はすべて
// ローカル useState のため、別画面へ遷移するとコンポーネントがアンマウントされて状態が失われる。
// 生成中に別画面へ切り替えて戻るとテキストが消える、という不具合の原因。ここに engineId 別の
// スナップショットをセッション内(モジュールスコープ)で保持し、再マウント時に復元する。
//
// zustand を使わない素の Map で十分(マウント時に読み、変更時に書くだけで、購読/再描画は不要)。
// ライブラリからの再生成(location.state=prefill)が優先で、その場合は下書きを使わない
// (新しい内容で上書きする。呼び出し側で制御)。

import type { AudioQuery, ParamValue } from "../types";

/** EnginePage のユーザー編集可能な全フォーム状態のスナップショット。 */
export interface EngineDraft {
  mode: "simple" | "advanced";
  text: string;
  params: Record<string, ParamValue>;
  voiceId: string;
  designPrompt: string;
  format: "wav" | "mp3" | "flac";
  mp3Bitrate: 192 | 320;
  normalize: boolean;
  trim: boolean;
  fadeMs: number;
  morphTarget: string;
  morphRate: number;
  language: string;
  consent: boolean;
  referencePath: string | null;
  refTranscript: string;
  isKana: boolean;
  selectedPresetId: string;
  audioQuery: AudioQuery | null;
}

const drafts = new Map<string, EngineDraft>();

/** engineId の保存済み下書きを返す(無ければ undefined)。 */
export function getEngineDraft(engineId: string): EngineDraft | undefined {
  return engineId ? drafts.get(engineId) : undefined;
}

/** engineId の下書きを保存する(変更のたびに上書き)。 */
export function setEngineDraft(engineId: string, draft: EngineDraft): void {
  if (engineId) drafts.set(engineId, draft);
}

// エンジン削除時に、そのエンジンに紐づく下書き(参照パス等の古い情報)を破棄する。
// 削除後に同名エンジンを再導入した際、存在しないファイルパスなどを誤って復元しないため。
/** engineId の保存済み下書きを削除する(無ければ何もしない)。 */
export function clearEngineDraft(engineId: string): void {
  if (engineId) drafts.delete(engineId);
}
