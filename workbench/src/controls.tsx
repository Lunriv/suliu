import { useId, type ReactNode } from "react";
import { Minus, Plus, Trash2 } from "lucide-react";
import { pathName, precision, templates, typeName, type Field as FieldSpec, type Path, type Value } from "./api";
import { sourceKey, sourceName, type Predicate, type Scalar, type Source } from "./calculation";
import { Field } from "./ui";

export type Change<T> = (value: T) => void;
type Control<T> = { title: string; value: T; onChange: Change<T> };
export type Options = Record<string, string>;

export function Text({ title, value, onChange, placeholder, required = false }: {
  title: string;
  value?: string | null;
  onChange: Change<string>;
  placeholder?: string;
  required?: boolean;
}) {
  return <Field title={title}>
    <input aria-label={title} value={value ?? ""} placeholder={placeholder} required={required}
      onChange={(e) => onChange(e.target.value)} />
  </Field>;
}

export function Integer({ title, value, onChange, min = 0, max = Number.MAX_SAFE_INTEGER, required = false }: {
  title: string;
  value?: number | null;
  onChange: Change<number | undefined>;
  min?: number;
  max?: number;
  required?: boolean;
}) {
  return <Field title={title}>
    <input aria-label={title} type="number" step={1} min={min} max={max} required={required} value={value ?? ""}
      onChange={(e) => onChange(e.target.value ? Number(e.target.value) : undefined)} />
  </Field>;
}

export function Choice<T extends string>({ title, value, options, onChange }: Control<T> & {
  options: Record<T, string> | Options;
}) {
  return <Field title={title}>
    <select aria-label={title} value={value} onChange={(e) => onChange(e.target.value as T)}>
      {!Object.hasOwn(options, value) && <option disabled value={value}>{value || "请选择"}</option>}
      {Object.entries<string>(options).map(([key, label]) => <option value={key} key={key}>{label}</option>)}
    </select>
  </Field>;
}

export function Toggle({ title, value, onChange }: { title: string; value?: boolean; onChange: Change<boolean> }) {
  return <label className="check">
    <input type="checkbox" aria-label={title} checked={!!value} onChange={(e) => onChange(e.target.checked)} />{title}
  </label>;
}

export function List<T>({ title, value, onChange, create, children, min = 0, compact = false }: Control<T[]> & {
  create: (index: number) => NoInfer<T>;
  children: (item: T, change: Change<T>, index: number) => ReactNode;
  min?: number;
  compact?: boolean;
}) {
  return <div className="entry-list">
    {value.map((item, i) => <div className={compact ? "entry compact" : "entry"} key={i}
      role="group" aria-label={title + " " + (i + 1)}>
      <div className="entry-main">{children(item, (next) => onChange(value.map((row, j) => i === j ? next : row)), i)}</div>
      {value.length > min && <button type="button" className="icon" title={"移除" + title + " " + (i + 1)}
        onClick={() => onChange(value.filter((_, j) => j !== i))}><Trash2 /></button>}
    </div>)}
    <button type="button" className="text" onClick={() => onChange([...value, create(value.length)])}>
      <Plus />添加{title}
    </button>
  </div>;
}

export function SourceChoice<T extends Source>({ title, value, onChange, choices }: Control<T> & { choices: T[] }) {
  const key = sourceKey(value);
  const options = new Map(choices.map((s) => [sourceKey(s), s]));
  return <Field title={title}>
    <select aria-label={title} value={key} onChange={(e) => onChange(options.get(e.target.value)!)}>
      {!options.has(key) && <option disabled value={key}>待重新选择 · {sourceName(value)}</option>}
      {[...options].map(([id, source]) => <option value={id} key={id}>{sourceName(source)}</option>)}
    </select>
  </Field>;
}

// 每一格对应一个原始键段。斜线、点号或空白都可以是合法键的一部分。
export function PathInput({ title, value, onChange, paths = [], name }: Control<Path> & { paths?: Path[]; name?: string }) {
  const list = useId();
  const segments = value.length ? value : [""];
  const options = new Map(paths.map((p) => [JSON.stringify(p), p]));
  return <div className="path-field">
    <div className="row">
      <span>{title}</span>
      {!!options.size && <select aria-label={"选择" + title} value="" onChange={(e) => onChange(options.get(e.target.value)!)}>
        <option value="" disabled>选取路径</option>
        {[...options].map(([key, path]) => <option key={key} value={key}>{pathName(path)}</option>)}
      </select>}
    </div>
    <div className="path-parts">
      {segments.map((part, i) => {
        const hints = paths.filter((p) => i < p.length && p.slice(0, i).every((v, j) => v === segments[j]));
        const id = list + "-" + i;
        return <div key={i}>
          <input name={i === 0 ? name : undefined} aria-label={i ? title + " · 第 " + (i + 1) + " 层" : title}
            list={hints.length ? id : undefined}
            placeholder={i ? "子键" : name ? "字段键或完整路径数组" : "字段键"} value={part}
            onChange={(e) => onChange(segments.map((v, j) => i === j ? e.target.value : v))} />
          {hints.length > 0 && <datalist id={id}>
            {[...new Set(hints.map((p) => p[i]))].map((s) => <option key={s} value={s} />)}
          </datalist>}
        </div>;
      })}
      <button type="button" className="icon" onClick={() => onChange([...segments, ""])} title={title + " · 添加子键"}><Plus /></button>
      {segments.length > 1 && <button type="button" className="icon" onClick={() => onChange(segments.slice(0, -1))}
        title={title + " · 移除末级"}><Minus /></button>}
    </div>
  </div>;
}

export function Paths({ title, value, onChange, paths }: Control<Path[]> & { paths?: Path[] }) {
  return <List title={title} value={value} onChange={onChange} create={() => [""]} compact>
    {(p, change, i) => <PathInput title={title + " " + (i + 1)} paths={paths} value={p} onChange={change} />}
  </List>;
}

export function ScalarInput({ title, value, onChange, nullable = true }: Control<Scalar> & { nullable?: boolean }) {
  const kind = value == null ? "null" : typeof value;
  const options: Options = { string: "文本或精确数值", number: "整数", boolean: "布尔值" };
  if (nullable) options.null = "显式空";
  return <div className="fields">
    <Choice title={title + "类型"} value={kind} options={options}
      onChange={(t) => onChange(t === "boolean" ? true : t === "number" ? 0 : t === "null" ? null : "")} />
    {typeof value === "boolean" ? <Choice title={title} value={String(value)} options={{ true: "真", false: "假" }}
      onChange={(v) => onChange(v === "true")} />
      : typeof value === "number" ? <Integer title={title} value={value} min={Number.MIN_SAFE_INTEGER}
        onChange={(v) => onChange(v ?? 0)} />
      : value !== null && <Text title={title} value={value} onChange={onChange} />}
  </div>;
}

export const comparisons: Options = {
  eq: "等于", lt: "小于", le: "小于等于", gt: "大于", ge: "大于等于", missing: "缺席", null: "显式空",
};
export function Condition({ value, onChange, paths = [], title }: Control<Predicate> & { paths?: Path[] }) {
  return <div className="fields">
    <PathInput title={title + "字段"} paths={paths} value={value.path} onChange={(path) => onChange({ ...value, path })} />
    <Choice title={title + "判断"} value={value.op}
      options={comparisons}
      onChange={(op) => onChange({ ...value, op, value: ["missing", "null"].includes(op) ? undefined : value.value ?? "" })} />
    {!["missing", "null"].includes(value.op) && <ScalarInput title={title + "值"} nullable={false}
      value={value.value ?? ""} onChange={(next) => onChange({ ...value, value: next })} />}
  </div>;
}

export const newCondition = (): Predicate => ({ path: [""], op: "eq", value: "" });
export const emptySpec = (): FieldSpec => ({ value: { type: "text" }, required: true, nullable: false });

export function ValueEditor({ title, value, onChange, scalar = false }: Control<Value> & { scalar?: boolean }) {
  const type = value.type;
  const update = (patch: Partial<Value>) => onChange({ ...value, ...patch });
  const options = Object.fromEntries(Object.keys(templates)
    .filter((k) => !scalar || !["object", "array"].includes(k)).map((k) => [k, typeName({ type: k })]));
  return <div className="entry-main">
    <div className="fields">
      <Choice title={title} value={type} options={options} onChange={(t) => onChange({ type: t, ...templates[t] })} />
      {type === "integer" && <>
        <Text title="最小值" value={value.minimum} onChange={(minimum) => update({ minimum })} />
        <Text title="最大值" value={value.maximum} onChange={(maximum) => update({ maximum })} />
      </>}
      {(type === "decimal" || type === "instant") && <Integer title={type === "decimal" ? "总位数" : "秒后位数"}
        min={type === "decimal" ? 1 : 0} max={type === "instant" ? 6 : undefined}
        value={value.precision} onChange={(digits) => update({ precision: digits })} />}
      {type === "decimal" && <Integer title="小数位数" value={value.scale} max={value.precision} onChange={(scale) => update({ scale })} />}
      {(type === "integer" || type === "decimal") && <>
        <Text title="量纲" value={value.dimension} onChange={(s) => update({ dimension: s || undefined })} />
        <Text title="单位" value={value.unit} onChange={(s) => update({ unit: s || undefined })} />
      </>}
      {type === "decimal" && <Choice title="可加性" value={value.additive == null ? "" : String(value.additive)}
        options={{ "": "未声明", true: "可加", false: "不可加" }}
        onChange={(s) => update({ additive: s ? s === "true" : undefined })} />}
      {type === "enum" && <>
        <Text title="词表" value={value.vocabulary} onChange={(vocabulary) => update({ vocabulary })} />
        <Field title="枚举值 · 每行一项">
          <textarea rows={3} value={value.values?.join("\n") ?? ""} onChange={(e) => update({ values: e.target.value.split("\n") })} />
        </Field>
      </>}
    </div>
    {type === "array" && value.items && <>
      <Toggle title="元素允许为空" value={value.itemNullable} onChange={(itemNullable) => update({ itemNullable })} />
      <ValueEditor title="元素类型" value={value.items} onChange={(items) => update({ items })} />
    </>}
    {type === "object" && <List title="子字段" value={Object.entries(value.fields ?? {})}
      create={(n): [string, FieldSpec] => ["key" + (n + 1), emptySpec()]}
      onChange={(rows) => update({ fields: Object.fromEntries(rows) })}>
      {([key, spec], change) => <>
        <Text title="子字段键" value={key} onChange={(s) => {
          if (!Object.hasOwn(value.fields ?? {}, s)) change([s, spec]);
        }} />
        <SpecEditor title="子字段类型" value={spec} onChange={(s) => change([key, s])} />
      </>}
    </List>}
  </div>;
}
export function SpecEditor({ title, value, onChange, scalar }: Control<FieldSpec> & { scalar?: boolean }) {
  return <>
    <ValueEditor title={title} scalar={scalar} value={value.value} onChange={(v) => onChange({ ...value, value: v })} />
    <div className="row start">
      <Toggle title="必须提供" value={value.required !== false} onChange={(required) => onChange({ ...value, required })} />
      <Toggle title="允许显式空" value={value.nullable} onChange={(nullable) => onChange({ ...value, nullable })} />
    </div>
    <details>
      <summary>字段说明</summary>
      <div className="fields">
        <Text title="显示名" value={value.label} onChange={(s) => onChange({ ...value, label: s || undefined })} />
        <Text title="含义" value={value.meaning} onChange={(s) => onChange({ ...value, meaning: s || undefined })} />
      </div>
    </details>
  </>;
}
export const typeLabel = (v: Value) => [typeName(v) + precision(v), v.dimension, v.unit].filter(Boolean).join(" · ");
