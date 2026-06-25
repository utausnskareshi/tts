// 数値入力フィールド(下書き文字列方式)。
//
// controlled な number 入力で onChange に直結してクランプ/数値化すると、ユーザがフィールドを
// 全消去した瞬間に value が 0 へ強制され、カーソルや IME 入力・打ち直しを妨げる。これを避けるため、
// 入力途中は文字列(draft)で保持して空欄・符号のみ("-")・末尾"."等を許容し、有効な数値のときだけ
// 親へ通知、確定(blur)時に min/max へクランプして表示も正規化する。

import { useEffect, useState } from "react";

interface DraftNumberInputProps {
  value: number;
  onChange: (v: number) => void;
  min?: number;
  max?: number;
  step?: number;
  /** 整数として扱うか(ミリ秒など)。既定 false(小数を許容)。 */
  int?: boolean;
  className?: string;
  style?: React.CSSProperties;
  title?: string;
  "aria-label"?: string;
}

export function DraftNumberInput({
  value,
  onChange,
  min,
  max,
  step,
  int = false,
  ...rest
}: DraftNumberInputProps) {
  // int でも parseInt を使わない。parseInt は "1e3"→1 や "12px"→12 と末尾を黙って切り捨てるため、
  // Number で厳密に評価する(非数値は NaN)。
  const parse = (s: string): number => Number(s);
  // 親へ渡す/比較する数値。int 指定時は整数へ丸める(親 state と送信ペイロードの整数契約を保つ)。
  // 丸めは「親へ渡す値」にのみ適用し、draft 文字列(表示)は素のまま保持して入力途中を壊さない。
  const toValue = (n: number): number => (int ? Math.round(n) : n);
  const [draft, setDraft] = useState<string>(String(value));
  // 親由来で value が変わった時だけ draft を再同期する(入力途中の "1."/"-"/"1.5"/"1e3"/空 等は保護)。
  // 比較は toValue(int 丸め)後で行う。これをしないと int フィールドで "1.5" 入力中に親が 2 になり
  // d(1.5)!==value(2) で draft が "2" に巻き戻る(表示の取りこぼし)。
  useEffect(() => {
    const d = parse(draft);
    if (!Number.isFinite(d) || toValue(d) !== value) setDraft(String(value));
    // value 変化時のみ評価する(draft 変化では再同期しない)。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [value]);

  const commit = (s: string): void => {
    setDraft(s);
    // 入力途中(空・符号のみ等)は確定しない。有効な数値のときだけ親へ通知する(int は整数で渡す)。
    const v = parse(s);
    if (s.trim() !== "" && Number.isFinite(v)) onChange(toValue(v));
  };
  const onBlur = (): void => {
    const v = parse(draft);
    // 空/不正のまま離脱したら現在の有効値へ復帰する(未確定の空欄を残さない)。
    if (draft.trim() === "" || !Number.isFinite(v)) {
      setDraft(String(value));
      return;
    }
    let clamped = toValue(v); // int は整数化(入力途中の表示は draft 文字列で保護済み)
    if (min != null && clamped < min) clamped = min;
    if (max != null && clamped > max) clamped = max;
    setDraft(String(clamped)); // 表示を確定値へ正規化("1.5"→int丸め後の値、"1e3"→"1000"など)
    if (clamped !== value) onChange(clamped);
  };

  return (
    <input
      type="number"
      min={min}
      max={max}
      step={step}
      value={draft}
      onChange={(e) => commit(e.target.value)}
      onBlur={onBlur}
      {...rest}
    />
  );
}
