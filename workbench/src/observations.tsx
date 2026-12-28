import { useEffect, useState } from "react";
import { ArrowRight, ChevronRight, Search } from "lucide-react";
import { coverage, pathName, typeName, type Client, type Path } from "./api";
import { List, PathInput } from "./controls";
import { Count, Empty, Field, Pager, Raw, Ref, useTask, type Page } from "./ui";

const record = ["manage_source_metadata", "recordSchemaObservation"] as const;
const list = ["manage_source_metadata", "listSchemaObservations"] as const;
export const inspectObservation = ["manage_source_metadata", "getSchemaObservation"] as const;
const compare = ["manage_source_metadata", "compareSchemaObservations"] as const;

type Summary = {
  namespace: string;
  objectKey: string;
  kind: string;
  coverage: string;
  observedAt: string;
};
type SummaryRow = Summary & { observationRef: string; recordedAt: string };
export type Observation = {
  observationRef: string;
  recordedAt: string;
  bindings?: { source: string; bindingRevision: number; modelRevision?: string; fieldMappings?: Mapping[] }[];
  observation: Summary & {
    nativeId?: string;
    fields: {
      path: Path; nativeType: string; type?: string; label?: string; meaning?: string;
      dimension?: string; unit?: string; nullable?: boolean;
    }[];
    limitations?: string[];
  };
};
const changes = {
  added: "新增", removed: "移除", unobserved: "本次未观察到", changed: "定义变化",
  renamed: "改名", newly_observed: "首次观察到",
};
const states = { compatible: "可对应", review: "待确认", unmapped: "尚未对应" };
type Difference = {
  changes: { path: Path; change: keyof typeof changes; before?: unknown; after?: unknown }[];
  modelRevision?: string;
  correspondence: { path: Path; target?: Path; status: keyof typeof states }[];
  missingModelFields: Path[];
};
type Mapping = { path: Path; target: Path };
export type Link = { observationRef: string; fields: Mapping[] };

export function bindingFields(links: Link[]) {
  if (!links.length) return {};
  const fieldMappings = links.flatMap(({ observationRef, fields }) =>
    fields.map(({path, target}) => {
      if (!path.length || !target.length || path.includes("") || target.includes("")) {
        throw new Error("请补全原字段和目标字段的路径，或移除未填写的对应。");
      }
      return { observationRef, path, target };
    }));
  return {
    observationRefs: links.map((item) => item.observationRef),
    fieldMappings: fieldMappings.length ? fieldMappings : undefined,
  };
}

export function BindingLinks({ value, onChange, selected, canDescribe }: {
  value: Link[]; onChange: (links: Link[]) => void; selected?: Observation; canDescribe: boolean;
}) {
  return <section className="studio entry-main">
    <h3>关联外部观察</h3>
    <p>可选。只记录本次绑定使用的结构依据。填写字段对应还需能查看目标模型修订。实际转换由来源适配器完成。</p>
    <List title="观察依据" value={value} onChange={onChange} create={() => ({observationRef:"", fields:[]})}>
      {(link, change, i) => {
        const current = selected?.observationRef === link.observationRef ? selected : undefined;
        return <>
          {current
            ? <><strong>{current.observation.namespace} / {current.observation.objectKey}</strong>
              <Ref name="观察引用" value={current.observationRef} /></>
            : <Field title={"观察引用 " + (i + 1)}><input required value={link.observationRef}
              onChange={(e) => change({observationRef:e.target.value, fields:[]})} /></Field>}
          {canDescribe && <List title="字段对应" value={link.fields} onChange={(fields) => change({...link, fields})}
            create={() => ({path:[], target:[]})}>
            {({path, target}, edit) => <div className="grid">
              <PathInput title="原字段路径" paths={current?.observation.fields.map((f) => f.path)} value={path}
                onChange={(v) => edit({path:v, target})} />
              <PathInput title="目标字段路径" value={target} onChange={(v) => edit({path, target:v})} />
            </div>}
          </List>}
        </>;
      }}
    </List>
  </section>;
}

type Continue = (tab: string, basis: Observation, fields?: Mapping[]) => void;

function Compare({ api, entry, start, denied }: {
  api: Client; entry: Observation; start: Continue; denied: (err: Error) => void;
}) {
  const [model, setModel] = useState("");
  const [prior, setPrior] = useState("");
  const [chosen, choose] = useState<boolean[]>([]);
  const diff = useTask<Difference>(denied);
  const review = diff.data;
  const observation = entry.observation;
  const fields = review?.correspondence.flatMap(({path, target}, i) =>
    chosen[i] && target ? [{path, target}] : []);
  return <section className="stack">
    <div>
      <h2>{observation.objectKey}</h2>
      <p>{observation.namespace} · {observation.kind} · {coverage[observation.coverage]}</p>
      <Ref name="观察引用" value={entry.observationRef} />
      <p>来源观察 · {observation.observedAt}</p>
      <p>平台收到 · {entry.recordedAt}</p>
    </div>
    {entry.bindings && <details>
      <summary>关联的来源绑定 · {entry.bindings.length}</summary>
      {entry.bindings.map((b) => <div className="entry" key={b.source + b.bindingRevision}>
        <div>
          <Ref name="来源引用" value={b.source} />
          {b.modelRevision && <Ref name="模型修订" value={b.modelRevision} />}
          {b.fieldMappings?.map(({path, target}) => <p key={JSON.stringify(path)}>
            {pathName(path)} → {pathName(target)}
          </p>)}
        </div>
        <Count>绑定版本 {b.bindingRevision}</Count>
      </div>)}
    </details>}
    {observation.limitations?.map((note, i) => <p className="warning" key={i}>{note}</p>)}
    <div>
      <h3>来源字段 <Count>{observation.fields.length}</Count></h3>
      <div className="field-list">
        {observation.fields.map((f) => <details key={JSON.stringify(f.path)}>
          <summary>
            <strong>{pathName(f.path)}</strong> <small>{f.nativeType}</small>
            <Count>{f.type ? typeName({type:f.type}) : "类型待定"}{f.unit && " · " + f.unit}</Count>
          </summary>
          <pre>{JSON.stringify(f, null, 2)}</pre>
        </details>)}
      </div>
    </div>
    {api.permits(compare) && <form className="entry-main" onChange={diff.clear} onSubmit={(e) => {
      e.preventDefault();
      diff.run(
        () => api.call(compare, { previous:prior || undefined, modelRevision:model || undefined }, entry.observationRef),
        (result) => choose(result.correspondence.map((c) => c.status === "compatible")),
      );
    }}>
      <h3>核对变化</h3>
      <Field title="上一次观察引用">
        <input value={prior} onChange={(e) => setPrior(e.target.value)} />
      </Field>
      {api.has("describe_revision") && <Field title="对照模型修订">
        <input value={model} onChange={(e) => setModel(e.target.value)} />
      </Field>}
      <button disabled={diff.busy || !(model || prior)}>比较结构</button>
      {diff.status}
    </form>}
    {review && <div className="entry-main">
      {prior && <div>
        <h3>与前次观察的差异</h3>
        {!review.changes.length && <p>已比较范围内没有字段变化。</p>}
        {review.changes.map((c,i) => <Raw key={i} title={pathName(c.path) + " · " + changes[c.change]} data={c} />)}
      </div>}
      {review.modelRevision && <div>
        <h3>与模型的对应</h3>
        {review.correspondence.map((c, i) => <p key={JSON.stringify(c.path)}>
          {c.target ? <label>
            <input type="checkbox" checked={chosen[i]}
              onChange={() => choose(chosen.map((v, index) => index === i ? !v : v))} />
            {pathName(c.path)} → {pathName(c.target)} · {states[c.status]}
          </label> : <>{pathName(c.path)} · {states[c.status]}</>}
        </p>)}
        {review.missingModelFields.map((p) => <p key={JSON.stringify(p)}>模型中未对应 · {pathName(p)}</p>)}
        <small>勾选的路径会带入来源登记或换绑。待确认项请先核实含义、单位和粒度，再手动勾选。</small>
      </div>}
    </div>}
    <div className="inline">
      {(api.has("register") || api.has("revise")) &&
        <button onClick={() => start("定义编辑", entry)}>整理模型 <ArrowRight /></button>}
      {api.permits("register_source") &&
        <button onClick={() => start("来源登记", entry, fields)}>带入来源登记 <ArrowRight /></button>}
      {api.permits("rebind") &&
        <button onClick={() => start("换绑来源", entry, fields)}>带入换绑 <ArrowRight /></button>}
    </div>
    <Raw data={observation} title="原始结构观察" />
  </section>;
}

export function Observations({ api, start }: { api: Client; start: Continue }) {
  const [namespace, setNamespace] = useState("");
  const [objectKey, setKey] = useState("");
  const [history, setHistory] = useState(false);
  const [warning, warn] = useState("");
  const page = useTask<Page<SummaryRow>>();
  const entry = useTask<Observation>(denied);
  function clear() {
    entry.clear();
    page.clear();
    warn("");
  }
  function denied(err: Error) {
    clear();
    warn(err.message);
  }
  function load(cursor?: string) {
    clear();
    page.run(() => api.call(list, {
      namespace:namespace || undefined, objectKey:objectKey || undefined,
      history, limit:8, cursor,
    }));
  }
  useEffect(() => { if (api.permits(list)) load(); }, [api]);
  const active = entry.data;
  return <div className="studio stack">
    <p>核对来源结构后再决定是否接入。观察记录仅供获授权的接入维护者查阅。</p>
    {api.permits(record) && <details>
      <summary>登记结构观察</summary>
      <form className="stack" onSubmit={(e) => {
        e.preventDefault();
        const form = e.currentTarget;
        const text = String(new FormData(form).get("observation"));
        clear();
        entry.run(async () => api.call(record, { observation:JSON.parse(text) }), () => {
          form.reset();
          form.closest("details")!.open = false;
        });
      }}>
        <Field title="单个结构观察 · JSON">
          <textarea required rows={6} name="observation" placeholder="仅粘贴结构说明，不含连接信息、凭据或数据正文。" />
        </Field>
        <button disabled={entry.busy} className="primary">保存观察</button>
      </form>
    </details>}
    {warning && <p className="warning" role="alert">{warning}</p>}
    <div className="discovery-grid">
      {api.permits(list) && <div className="discovery-items entry-list">
        <form className="entry-main" onChange={clear} onSubmit={(e) => {e.preventDefault(); load();}}>
          <Field title="来源命名空间"><input value={namespace} onChange={(e) => setNamespace(e.target.value)} /></Field>
          <Field title="外部对象键"><input value={objectKey} onChange={(e) => setKey(e.target.value)} /></Field>
          <label><input type="checkbox" checked={history} onChange={(e) => setHistory(e.target.checked)} />包括历史观察</label>
          <button disabled={page.busy}><Search />查看观察记录</button>
        </form>
        {page.status}
        {page.data && <>
          {!page.data.items.length && <p>没有符合条件的观察。</p>}
          {page.data.items.map((row) => <button key={row.observationRef} className="item" title={row.observationRef}
            disabled={!api.permits(inspectObservation)} aria-pressed={active?.observationRef === row.observationRef}
            onClick={() => entry.run(() => api.call(inspectObservation, {
              includeBindings:api.acceptsQuery(inspectObservation, "includeBindings") || undefined,
            }, row.observationRef))}>
            <span>
              <strong>{row.objectKey}</strong>
              <small>{row.namespace} · {coverage[row.coverage]}</small>
              <small>{row.observedAt}</small>
            </span>
            <ChevronRight />
          </button>)}
          <Pager name="观察" load={load} page={page.data} />
        </>}
      </div>}
      {entry.status || (active
        ? <Compare key={active.observationRef} api={api} entry={active} start={start} denied={denied} />
        : <Empty>选择一份观察记录，查看来源字段、观察范围及差异。</Empty>)}
    </div>
  </div>;
}
