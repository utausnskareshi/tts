// 発音辞書(ユーザー辞書)画面。表記→読み を登録し、全エンジンの合成前に自動適用される。

import { useEffect, useState } from "react";

import { api } from "../../api/client";
import type { PronunciationEntry } from "../../types";

export function DictionaryPage() {
  const [entries, setEntries] = useState<PronunciationEntry[]>([]);
  const [surface, setSurface] = useState("");
  const [reading, setReading] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // 行操作(トグル/削除)の処理中フラグ。連打で消えたIDへ操作が走り 404 誤エラーが残るのを防ぐ。
  const [pendingId, setPendingId] = useState<string | null>(null);

  const reload = () => {
    // Promise を返す(toggle/remove が一覧反映の完了を await できるようにする)。
    return api
      .listDictionary()
      .then((list) => {
        setEntries(list);
        setError(null); // 取得成功時は過去のエラー表示を消す(復帰後も古いエラーが残るのを防ぐ)。
      })
      .catch((e) => setError(e instanceof Error ? e.message : String(e)));
  };

  useEffect(() => {
    reload();
  }, []);

  const add = async () => {
    // 空白のみの表記/読みを弾く(空白 surface は合成テキストの空白を一括置換し出力を壊す)。
    const s = surface.trim();
    const r = reading.trim();
    // 二重送信を防ぐ(連打で同一表記の重複行が永続化されるのを防止。surfaceに一意制約は無い)。
    if (!s || !r || busy) return;
    setBusy(true);
    try {
      await api.addDictionary({ surface: s, reading: r });
      setSurface("");
      setReading("");
      reload();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const toggle = async (entry: PronunciationEntry) => {
    // 別の行操作の処理中は弾く(連打での多重PATCH→消えたID 404 の誤エラー残留を防ぐ)。
    if (pendingId) return;
    setPendingId(entry.id);
    try {
      await api.updateDictionary(entry.id, { enabled: !entry.enabled });
      // 一覧反映の完了後にロックを解放する(削除済み行の再操作による 404 誤エラーを防ぐ)。
      await reload();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setPendingId(null);
    }
  };

  const remove = async (id: string) => {
    // 同上。1回目成功後の2回目が消えたIDへの 404 となり、誤エラーが残るのを防ぐ。
    if (pendingId) return;
    setPendingId(id);
    try {
      await api.deleteDictionary(id);
      // 一覧反映の完了後にロックを解放する(削除済み行の再操作による 404 誤エラーを防ぐ)。
      await reload();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setPendingId(null);
    }
  };

  return (
    <div className="page">
      <h1>発音辞書</h1>
      <p className="muted">
        固有名詞・専門用語の「表記 → 読み(かな)」を登録すると、全エンジンの合成前に自動で適用されます。
      </p>

      <div className="panel">
        <h2>追加</h2>
        <div className="row" style={{ flexWrap: "wrap" }}>
          <input placeholder="表記（例: 国立）" value={surface} onChange={(e) => setSurface(e.target.value)} />
          <input placeholder="読み（例: こくりつ）" value={reading} onChange={(e) => setReading(e.target.value)} />
          <button className="primary" onClick={add} disabled={busy || !surface.trim() || !reading.trim()}>
            {busy ? "追加中…" : "追加"}
          </button>
        </div>
      </div>

      {error && <p className="error">{error}</p>}

      {entries.length === 0 ? (
        <p className="muted" style={{ marginTop: 16 }}>
          登録がありません。
        </p>
      ) : (
        <table className="table" style={{ marginTop: 16 }}>
          <thead>
            <tr>
              <th>表記</th>
              <th>読み</th>
              <th>有効</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            {entries.map((entry) => (
              <tr key={entry.id}>
                <td>{entry.surface}</td>
                <td>{entry.reading}</td>
                <td>
                  <input
                    type="checkbox"
                    checked={entry.enabled}
                    disabled={pendingId !== null}
                    // どの表記のトグルかをSRが読み上げられるよう関連付ける(状態はcheckboxのroleが読む)。
                    aria-label={`${entry.surface} の適用`}
                    onChange={() => toggle(entry)}
                  />
                </td>
                <td>
                  <button onClick={() => remove(entry.id)} disabled={pendingId !== null}>
                    削除
                  </button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}
