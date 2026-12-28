import { coverage, pathName, typeName, type Client, type Path, type Spec } from "./api";
import { type Target } from "./calculation";
import { targetLabels } from "./bindings";
import { Count, Raw, Ref, useTask } from "./ui";

const kinds = { measure: "计量值", length: "长度", time: "时间", category: "类别", presence: "仅计数" };
const reasons = {
  coverage_changed: "覆盖变化", availability_changed: "有效观测变化", distribution_changed: "分布变化",
  range_changed: "取值范围变化", volume_changed: "成员数量变化",
};
const checks = { coverage: "覆盖范围", frequency: "频次分布", describe: "描述统计", range: "取值边界", count: "成员数" };
const metrics = {
  present: "有效非空", missing: "缺席", nulls: "显式空", distinct: "不同值数",
  minimum: "最小值", maximum: "最大值", mean: "均值",
};
type Feature = { path: Path; kind: keyof typeof kinds };
type Field = Feature & {
  type: string; dimension?: string; unit?: string; present: number; missing: number; nulls: number; distinct: number;
  minimum?: string; maximum?: string; mean?: string;
  meanFraction?: { numerator: string; denominator: string };
};
type Question = Feature & { reason: keyof typeof reasons; check: keyof typeof checks };
type Input = { role: string; ordinal: number; target: Target; revision?: string };
type Snapshot = {
  profileRef: string; workRef: string; methodVersion: string; reused: boolean; input: Input;
  members: number; coverage: string; truncated: boolean; fields: Field[];
};
export type Profile = {
  state: string; reason: string; reopen: string; cost: Record<string, number>; workRefs: string[];
  current?: Snapshot; reference?: Snapshot; deliveryRef?: string; explorationRef?: string;
  questions: Question[]; limitations: string[];
};
export type FollowUp = {
  current: Input; reference?: Input; profileRef: string; path: Path; title: string;
};
export const profile = ["profile", "profileData"] as const;
export const canProfile = (api: Client) => api.permits(profile) && api.has("analyze") && api.permits("explore");

type Adoption = { adoptedAt: string; selection: string; modelRevision: string };
type Pinned = Input & { target: Target & { knownAt: string; selections: [string] } };
export type ProfileEntry = { current: Pinned; reference: Pinned; defaults: Path[]; explicitPaths: Path[] };
export type ProfileLink = { compareProfiles: (entry: ProfileEntry) => void };

export function CompareSelections({ api, dataset, scopeKey, current, previous, compareProfiles }: ProfileLink & {
  api: Client; dataset: string; scopeKey: string | null; current: Adoption; previous: Adoption;
}) {
  const task = useTask<ProfileEntry>();
  async function read(version: Adoption) {
    const scope = { knownAt: version.adoptedAt, scopeKey: scopeKey ?? undefined };
    const spec = await api.call<Spec>("capabilities", { target: dataset, kind: "dataset", ...scope, revision: version.modelRevision });
    const rules = spec.operations.find((op) => op.operation === "profile")?.constraints;
    if (!api.permits(profile, spec) || !rules?.paths) throw new Error("所选范围尚未开放画像。");
    const input: Pinned = { role: "dataset", ordinal: 0, revision: version.modelRevision,
      target: { kind: "dataset", ref: dataset, ...scope, selections: [version.selection] } };
    return { input, paths: rules.paths, explicit: rules.explicitPaths ?? [] };
  }
  async function prepare() {
    const [a, b] = await Promise.all([read(current), read(previous)]);
    const other = new Set(b.paths.map((p) => JSON.stringify(p)));
    const paths = a.paths.filter((p) => other.has(JSON.stringify(p)));
    if (!paths.length) throw new Error("两个切面没有共同开放的画像字段。");
    const explicit = new Set([...a.explicit, ...b.explicit].map((p) => JSON.stringify(p)));
    return { current: a.input, reference: b.input, defaults: paths.filter((p) => !explicit.has(JSON.stringify(p))),
      explicitPaths: paths.filter((p) => explicit.has(JSON.stringify(p))) };
  }
  return <div className="entry-main">
    <div className="row start">
      <button type="button" disabled={task.busy} onClick={() => task.run(prepare, compareProfiles)}>带入画像对照</button>
      <small>先核对两端可用字段，确认生成后才读取数据。</small>
    </div>
    {task.status}
  </div>;
}

export function SelectedVersions({ data, reset }: { data: ProfileEntry; reset: () => void }) {
  return <div className="notice">
    <div className="row">
      <strong>沿用变化核查的两次采用</strong>
      <button type="button" onClick={reset}>重新选择画像对象</button>
    </div>
    <Ref name="数据集" value={data.current.target.ref} />
    {data.current.target.scopeKey && <p>分区 · {data.current.target.scopeKey}</p>}
    {[data.reference, data.current].map(({ target }, i) => <div key={i}>
      <Ref name={i ? "本次选择" : "对照选择"} value={target.selections[0]} />
      <small>获知截止 · {target.knownAt}</small>
    </div>)}
  </div>;
}

function Summary({ data, title }: { data: Snapshot; title: string }) {
  const { target } = data.input;
  return <section className="notice" aria-label={title}>
    <div className="row">
      <h3>{title} · {data.members} 项</h3>
      <Count>{coverage[data.coverage]}{data.truncated && " · 已截断"}</Count>
    </div>
    <Ref name={targetLabels[target.kind]} value={target.ref} />
    <Ref name="画像引用" value={data.profileRef} />
    <details>
      <summary>{data.reused ? "复用已有画像" : "本次生成画像"} · 方法 {data.methodVersion}</summary>
      <Ref name="原始计量工作" value={data.workRef} />
      {data.input.revision && <Ref name="模型修订" value={data.input.revision} />}
      {target.dataset && <Ref name="所属数据集" value={target.dataset} />}
      {target.scopeKey && <p>分区 · {target.scopeKey}</p>}
      {target.selections?.map((id) => <Ref name="采用选择" key={id} value={id} />)}
    </details>
  </section>;
}

function Statistics({ field, prior, compare }: { field: Field; prior?: Field; compare: boolean }) {
  const label = pathName(field.path);
  const unit = field.kind === "length" ? field.unit === "characters" ? "字符" : "元素" : field.unit;
  function cell(name: keyof typeof metrics, value?: Field) {
    const exact = name === "mean" && value?.meanFraction;
    return <td>{value?.[name] ?? "未提供"}
      {exact && <div><small>精确均值 · {exact.numerator} / {exact.denominator}</small></div>}
    </td>;
  }
  return <section className="entry-main" aria-label={label}>
    <h3>{label} <Count>{[kinds[field.kind], typeName(field), field.dimension, unit].filter(Boolean).join(" · ")}</Count></h3>
    <table className="comparison" aria-label={label + "的字段统计"}>
      <thead><tr><th scope="col">统计项</th>{compare && <th scope="col">对照</th>}<th scope="col">本次</th></tr></thead>
      <tbody>{(Object.keys(metrics) as (keyof typeof metrics)[]).map((name) =>
        field[name] == null && prior?.[name] == null ? null : <tr key={name}>
          <th scope="row">{metrics[name]}</th>
          {compare && cell(name, prior)}
          {cell(name, field)}
        </tr>)}</tbody>
    </table>
  </section>;
}

export function ProfileComparison({ data, follow }: { data: Profile; follow: (next: FollowUp) => void }) {
  const { current, reference } = data;
  if (!current) return null;
  const prior = new Map(reference?.fields.map((f) => [JSON.stringify(f.path), f]));
  return <>
    <div className="comparison">
      {reference && <Summary data={reference} title="对照" />}
      <Summary data={current} title="本次" />
    </div>
    {data.questions.map((q, i) => {
      const title = pathName(q.path) + " · " + reasons[q.reason];
      return <div className="input-trail" key={i}>
        <div className="row">
          <strong>{title}</strong>
          {current.input.target.kind !== "result" &&
            <button type="button" aria-label={"带入主动探索 · " + title} onClick={() => follow({
              title, current: current.input, reference: reference?.input, profileRef: current.profileRef, path: q.path,
            })}>带入主动探索</button>}
        </div>
        <small>{kinds[q.kind]} · 建议核对{checks[q.check]}，尚未独立验证。</small>
      </div>;
    })}
    <div className="comparison">
      {current.fields.map((f) => <Statistics key={JSON.stringify(f.path)} field={f}
        prior={prior.get(JSON.stringify(f.path))} compare={!!reference} />)}
    </div>
  </>;
}

export function FixedQuestion({ data, reset }: { data: FollowUp; reset: () => void }) {
  return <div className="notice">
    <div className="row">
      <strong>待核问题 · {data.title}</strong>
      <button type="button" onClick={reset}>重新选择探索对象</button>
    </div>
    <Ref name="画像引用" value={data.profileRef} />
    <Ref name="本次输入" value={data.current.target.ref} />
    {data.reference && <Ref name="对照输入" value={data.reference.target.ref} />}
    <Raw title="核对原切面与字段" data={{ inputs: [data.current], reference: data.reference, paths: [data.path] }} />
    <small>沿用画像的原始切面和字段，提交后按当前权限与预算重新筛查。</small>
  </div>;
}
