// ボイスライブラリ画面。クローン用の参照音声プリセットを保存・再利用する。

import { type ChangeEvent, useEffect, useState } from "react";

import { api, uploadReference } from "../../api/client";
import type { ClonePreset } from "../../types";

export function VoiceLibraryPage() {
  const [presets, setPresets] = useState<ClonePreset[]>([]);
  const [name, setName] = useState("");
  const [transcript, setTranscript] = useState("");
  const [consent, setConsent] = useState(false);
  const [file, setFile] = useState<File | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const reload = () => {
    api
      .listVoiceLibrary()
      .then((list) => {
        setPresets(list);
        setError(null); // 取得成功時は過去のエラー表示を消す(復帰後も古いエラーが残るのを防ぐ)。
      })
      .catch((e) => setError(e instanceof Error ? e.message : String(e)));
  };

  useEffect(() => {
    reload();
  }, []);

  const onPick = (e: ChangeEvent<HTMLInputElement>) => setFile(e.target.files?.[0] ?? null);

  const create = async () => {
    const trimmedName = name.trim();
    if (!file || !trimmedName || !consent) return;
    setBusy(true);
    setError(null);
    // uploadReference 成功後に addVoiceLibrary が失敗すると、どこからも参照されない refs ファイルが
    // 孤児化する。アップロード済みパスを保持し、失敗時に best-effort で回収する。
    let uploadedPath: string | null = null;
    try {
      uploadedPath = await uploadReference(file);
      await api.addVoiceLibrary({
        name: trimmedName,
        reference_audio_path: uploadedPath,
        transcript,
        consent_ack: consent,
      });
      uploadedPath = null; // 登録成功。ファイルはプリセットが参照するため回収不要。
      setName("");
      setTranscript("");
      setConsent(false);
      setFile(null);
      reload();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
      // 登録失敗で孤児となったアップロード済み参照音声を片付ける(失敗しても無視)。
      if (uploadedPath) void api.cleanupReference(uploadedPath).catch(() => undefined);
    } finally {
      setBusy(false);
    }
  };

  const remove = async (preset: ClonePreset) => {
    // 破壊的操作(refs 配下の参照音声ファイルごと削除され元に戻せない)。誤クリック防止のため確認する。
    if (!window.confirm(`「${preset.name}」を削除します。参照音声ファイルごと削除され元に戻せません。`)) return;
    try {
      await api.deleteVoiceLibrary(preset.id);
      setError(null);
      reload();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  };

  return (
    <div className="page">
      <h1>ボイスライブラリ</h1>
      <p className="muted">
        クローン用の参照音声を保存し、各エンジンのボイスクローンで再利用できます。登録には同意確認が必要です。
      </p>

      <div className="panel">
        <h2>追加</h2>
        <div className="stack">
          <input placeholder="名前（例: 自分の声）" value={name} onChange={(e) => setName(e.target.value)} />
          <input type="file" accept="audio/*" onChange={onPick} />
          <textarea
            rows={2}
            placeholder="書き起こし（任意・Ultimate Cloning用）"
            value={transcript}
            onChange={(e) => setTranscript(e.target.value)}
          />
          <label className="row">
            <input type="checkbox" checked={consent} onChange={(e) => setConsent(e.target.checked)} />
            本人、または権利者の同意を得た音声です
          </label>
          <div>
            <button className="primary" disabled={busy || !file || !name.trim() || !consent} onClick={create}>
              {busy ? "保存中…" : "保存"}
            </button>
          </div>
        </div>
      </div>

      {error && <p className="error">{error}</p>}

      {presets.length === 0 ? (
        <p className="muted" style={{ marginTop: 16 }}>
          登録がありません。
        </p>
      ) : (
        <table className="table" style={{ marginTop: 16 }}>
          <thead>
            <tr>
              <th>名前</th>
              <th>書き起こし</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            {presets.map((p) => (
              <tr key={p.id}>
                <td>{p.name}</td>
                <td className="muted small">{p.transcript || "—"}</td>
                <td>
                  <button onClick={() => remove(p)}>削除</button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}
