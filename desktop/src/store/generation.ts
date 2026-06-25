// 音声生成・編集処理のグローバル排他状態。
// VRAM 8GB の制約上、GPUエンジンのモデルは同時に1つしか動かせない。誤って複数の生成を
// 走らせると VRAM 不足や先発生成の破壊を招くため、生成・編集は画面横断で「同時に1つだけ」に
// 制限する。実行中は active に処理ラベルを保持し、全画面の実行ボタンを事前に無効化する
// (バックエンドの GPU 排他ロックと合わせた多層防御の UI 側ガード)。

import { create } from "zustand";

interface GenerationState {
  // 実行中の処理ラベル(null=アイドル)。例: "ZONOS2 で生成中…"
  active: string | null;
  // 処理開始を試みる。既に別処理が実行中なら false を返す(呼び出し側は開始を中断する)。
  begin: (label: string) => boolean;
  // 処理終了(成功・失敗を問わず必ず呼ぶ)。
  end: () => void;
}

export const useGenerationStore = create<GenerationState>((set, get) => ({
  active: null,
  begin: (label) => {
    // 二重起動防止: 既に何かが実行中なら開始しない。
    if (get().active !== null) return false;
    set({ active: label });
    return true;
  },
  end: () => set({ active: null }),
}));
