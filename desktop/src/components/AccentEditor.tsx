// VOICEVOX のモーラ単位アクセント・イントネーション編集UI。
// audio_query の accent_phrases を編集し、各モーラの音高(pitch)とアクセント核を調整する。

import type { AccentPhrase, AudioQuery } from "../types";

interface Props {
  query: AudioQuery;
  onChange: (q: AudioQuery) => void;
}

export function AccentEditor({ query, onChange }: Props) {
  const phrases = query.accent_phrases ?? [];

  const updatePhrase = (pi: number, updater: (p: AccentPhrase) => AccentPhrase) => {
    onChange({
      ...query,
      accent_phrases: phrases.map((p, i) => (i === pi ? updater(p) : p)),
    });
  };

  const setMoraPitch = (pi: number, mi: number, pitch: number) => {
    updatePhrase(pi, (p) => ({
      ...p,
      moras: p.moras.map((m, i) => (i === mi ? { ...m, pitch } : m)),
    }));
  };

  const setAccent = (pi: number, accent: number) => updatePhrase(pi, (p) => ({ ...p, accent }));

  if (phrases.length === 0) {
    return <p className="muted small">アクセント情報がありません。</p>;
  }

  return (
    <div className="accent-editor">
      {phrases.map((phrase, pi) => (
        <div key={pi} className="accent-phrase">
          <div className="mora-row">
            {phrase.moras.map((mora, mi) => {
              // このモーラがアクセント核(音が下がる位置)かどうか。
              // 色だけでなく aria/記号でも示し、色覚やスクリーンリーダ利用者にも伝える。
              const isNucleus = phrase.accent === mi + 1;
              return (
                <div key={mi} className={`mora ${isNucleus ? "accent-nucleus" : ""}`}>
                  <input
                    className="mora-slider"
                    type="range"
                    min={3}
                    max={6.5}
                    step={0.05}
                    // 無声モーラ(pitch=0)はレンジ外の 0 ではなく min(3)へ寄せる(disabled だが内部値の整合)。
                    value={mora.pitch || 3}
                    disabled={!mora.pitch}
                    aria-label={
                      mora.pitch
                        ? `音高: ${mora.text} ${mora.pitch.toFixed(2)}`
                        : `${mora.text} 無声（音高編集不可）`
                    }
                    // title も aria-label と同じく出し分け、無声モーラに「音高: 0.00」の誤表示を出さない。
                    title={mora.pitch ? `音高: ${mora.pitch.toFixed(2)}` : `${mora.text} 無声（音高編集不可）`}
                    onChange={(e) => setMoraPitch(pi, mi, parseFloat(e.target.value))}
                  />
                  <button
                    className="mora-label"
                    onClick={() => setAccent(pi, mi + 1)}
                    aria-pressed={isNucleus}
                    aria-label={`${mora.text}${isNucleus ? "（アクセント核）" : ""}、クリックでアクセント核に設定`}
                    title="クリックでアクセント核に設定"
                  >
                    {mora.text}
                  </button>
                </div>
              );
            })}
          </div>
          <div className="muted small">
            アクセント核: {phrase.accent} / {phrase.moras.length}
          </div>
        </div>
      ))}
    </div>
  );
}
