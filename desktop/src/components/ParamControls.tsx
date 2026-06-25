// ケイパビリティ駆動の汎用パラメータコントロール。
// バックエンドが宣言する ParamSpec[] から、簡単/詳細モードのUIを自動生成する。

import { useEffect, useState } from "react";

import type { ParamSpec, ParamValue } from "../types";

interface Props {
  params: ParamSpec[];
  values: Record<string, ParamValue>;
  onChange: (key: string, value: ParamValue) => void;
  group: "simple" | "advanced";
}

/** 指定グループ(simple/advanced)のパラメータコントロールを描画する。 */
export function ParamControls({ params, values, onChange, group }: Props) {
  const items = params.filter((p) => p.group === group);
  if (items.length === 0) return null;
  return (
    <div className="param-group">
      {items.map((p) => (
        <div key={p.key} className="param-row">
          <label className="param-label" title={p.description ?? undefined}>
            {p.label}
            {p.unit ? `（${p.unit}）` : ""}
          </label>
          <ParamInput
            spec={p}
            value={values[p.key] ?? p.default ?? defaultFor(p)}
            onChange={(v) => onChange(p.key, v)}
          />
        </div>
      ))}
    </div>
  );
}

/** パラメータ型ごとの既定値。 */
function defaultFor(p: ParamSpec): ParamValue {
  if (p.type === "bool") return false;
  if (p.type === "int" || p.type === "float") return p.min ?? 0;
  if (p.type === "enum") return p.options?.[0]?.value ?? "";
  return "";
}

function ParamInput({
  spec,
  value,
  onChange,
}: {
  spec: ParamSpec;
  value: ParamValue;
  onChange: (v: ParamValue) => void;
}) {
  if (spec.type === "bool") {
    return (
      <input
        type="checkbox"
        checked={Boolean(value)}
        onChange={(e) => onChange(e.target.checked)}
      />
    );
  }
  if (spec.type === "enum") {
    return (
      <select value={String(value)} onChange={(e) => onChange(e.target.value)}>
        {spec.options?.map((o) => (
          <option key={o.value} value={o.value}>
            {o.label}
          </option>
        ))}
      </select>
    );
  }
  if (spec.type === "text") {
    return (
      <textarea value={String(value)} rows={3} onChange={(e) => onChange(e.target.value)} />
    );
  }
  if (spec.type === "string") {
    return <input type="text" value={String(value)} onChange={(e) => onChange(e.target.value)} />;
  }

  // int / float: スライダ + 数値入力。
  const isInt = spec.type === "int";
  const step = spec.step ?? (isInt ? 1 : 0.01);
  const raw = typeof value === "number" ? value : Number(value);
  // 数値化できない値(空文字/不正値)で value に NaN が渡るのを防ぐ。
  const num = Number.isNaN(raw) ? Number(defaultFor(spec)) : raw;
  return <NumberInput isInt={isInt} step={step} num={num} spec={spec} onChange={onChange} />;
}

/** 数値入力(int/float)。表示は文字列ローカルstateで保持し、全消去・打ち直し・符号変更を許容する。 */
function NumberInput({
  isInt,
  step,
  num,
  spec,
  onChange,
}: {
  isInt: boolean;
  step: number;
  num: number;
  spec: ParamSpec;
  onChange: (v: ParamValue) => void;
}) {
  // 入力途中の空文字・符号のみ("-")等を許容するため、表示は文字列でローカル保持する。
  const [draft, setDraft] = useState<string>(String(num));
  // 親由来で num が変わった時だけ draft を再同期する。入力中(draft の数値が既に num と等しい)は
  // 上書きしない(末尾の "0"/"." 等の入力途中状態を保護=制御inputの値巻き戻しを回避)。
  useEffect(() => {
    const d = isInt ? parseInt(draft, 10) : parseFloat(draft);
    if (Number.isNaN(d) || d !== num) setDraft(String(num));
    // num が変わった時のみ評価する(draft 変化では再同期しない)。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [num]);

  const commit = (s: string): void => {
    // 生文字列はローカルに即反映し、有効数値の時だけ親へ通知する。
    setDraft(s);
    const v = isInt ? parseInt(s, 10) : parseFloat(s);
    if (!Number.isNaN(v)) onChange(v);
  };
  const onBlur = (): void => {
    const v = isInt ? parseInt(draft, 10) : parseFloat(draft);
    // 空/不正のまま離脱したら現在の有効値へ復帰する(未確定の空欄を残さない)。
    if (Number.isNaN(v)) {
      setDraft(String(num));
      return;
    }
    // 確定値が宣言レンジ(min/max)外なら範囲内へクランプする。スライダ表示・バックエンドの
    // 想定範囲と整合させ、範囲外値が送出されて 422 等になるのを防ぐ(入力途中は妨げない=blur時のみ)。
    let clamped = v;
    if (spec.min !== null && clamped < spec.min) clamped = spec.min;
    if (spec.max !== null && clamped > spec.max) clamped = spec.max;
    if (clamped !== v) {
      setDraft(String(clamped));
      onChange(clamped);
    }
  };

  // min/max が極端に広い(例: seed の -1〜2147483647)とスライダは1px=数百万刻みで実用不能になる。
  // ステップ数が現実的な範囲のときだけスライダを出す(数値入力は常に表示するので指定は可能)。
  const sliderSteps =
    spec.min !== null && spec.max !== null ? (spec.max - spec.min) / step : Infinity;
  const showSlider = Number.isFinite(sliderSteps) && sliderSteps > 0 && sliderSteps <= 2000;
  return (
    <div className="slider-row">
      {showSlider ? (
        <input
          type="range"
          min={spec.min ?? undefined}
          max={spec.max ?? undefined}
          step={step}
          value={num}
          onChange={(e) => commit(e.target.value)}
        />
      ) : null}
      <input
        type="number"
        className="num-input"
        min={spec.min ?? undefined}
        max={spec.max ?? undefined}
        step={step}
        value={draft}
        onChange={(e) => commit(e.target.value)}
        onBlur={onBlur}
      />
    </div>
  );
}
