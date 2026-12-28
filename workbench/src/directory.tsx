import { useEffect, useRef, useState, type ReactNode } from "react";
import { ArrowRight, ChevronRight, Search } from "lucide-react";
import {
  pathName, precision, templates, typeName,
  type Client, type Field as FieldSpec, type Path, type Spec,
} from "./api";
import { PathInput } from "./controls";
import { TraceLookup } from "./govern";
import { QualityTrail } from "./quality";
import { DatasetChanges } from "./changes";
import type { ProfileLink } from "./profile";
import { Count, Empty, Field, Pager, Raw, Ref, useTask, type Page } from "./ui";

const kinds = {
  source_slice: "来源切面", dataset: "数据集", content: "固定内容版", asset: "组合资产", product: "数据产品",
};
const attributes: Record<string, string> = {
  label: "名称", name: "名称", meaning: "含义", type: "类型", fieldType: "类型",
  unit: "单位", dimension: "维度", path: "路径", field: "字段", mapping: "映射", parent: "上层字段",
};
type Item = {
  target: { kind: keyof typeof kinds; ref: string };
  description: {
    operationId: string; kind: keyof typeof kinds; target: string; scopeKey?: string;
    dataset?: string; revision?: string; supply?: boolean;
  };
  revision?: string;
  label?: string;
  fieldsAvailable?: boolean;
  matches: { path?: Path; attribute: string; value: string }[];
  port?: string;
  role?: string;
  ordinal?: number;
  selection?: string;
};
type VisibleField = {
  path: Path;
  field: FieldSpec;
  containers: { type: "object" | "array"; itemNullable?: boolean }[];
  relations?: {
    revision: string; role: string; side: "source" | "target"; direction: "forward" | "both";
    relation: string; scopeKey?: string;
  }[];
};
type Fields = Page<VisibleField> & { grain?: string; ordered?: boolean; key?: Path[] };
type Open = (spec: Spec, denied: (e: Error) => void) => ReactNode;

function FieldList({ api, item, denied }: { api: Client; item: Item; denied: (e: Error) => void }) {
  const result = useTask<Fields>(denied);
  const [q, set] = useState("");
  const { operationId, ...target } = item.description;
  const { port, role, ordinal, selection } = item;
  const load = (cursor?: string) => result.run(() => api.call("catalog_fields", {
    ...target, port, role, ordinal, selection, q: q || undefined, limit: 8, cursor,
  }));
  useEffect(() => { load(); }, [api, item]);
  const page = result.data;
  return <>
    <form className="inline field-filter" onSubmit={(e) => {e.preventDefault(); load();}}>
      <input type="search" value={q} aria-label="在当前目标中查找字段" placeholder="查找当前目标的字段"
        onChange={(e) => {result.clear(); set(e.target.value);}} />
      <button disabled={result.busy}>查找字段</button>
    </form>
    {result.status}
    {page && <>
      {page.grain && <div>
        <strong>粒度 · {page.grain}</strong> <Count>{page.ordered ? "有序" : "无序"}</Count>
        {!!page.key?.length && <p>候选键 · {page.key.map(pathName).join("、")}</p>}
      </div>}
      {!page.items.length && <p>当前范围没有符合条件的可见字段。</p>}
      <div className="field-list">
        {page.items.map(({ path, field, containers, relations }) => {
          let v = field.value;
          while (v.type === "array" && v.items) v = v.items;
          return <details key={JSON.stringify(path)}>
            <summary>
              <strong>{pathName(path)}</strong> <small>{field.label}</small>
              <Count>{containers.some((c) => c.type === "array") && "数组 · "}{typeName(v)}{precision(v)}{v.unit && " · " + v.unit}</Count>
            </summary>
            <div className="entry-main">
              {!!containers.length && <small>层次 · {containers.map((c) =>
                typeName(c) + (c.itemNullable ? "（元素可空）" : "")).join(" › ")} › {typeName(v)}</small>}
              {field.meaning && <div>含义 · {field.meaning}</div>}
              <p>{field.required ? "必填" : "可缺席"} · {field.nullable ? "可空" : "不可空"}
                {v.dimension && " · 维度 " + v.dimension}{v.unit && " · 单位 " + v.unit}</p>
              {relations?.map((r) => <div key={JSON.stringify(r)}>
                <div>{r.relation} · {r.direction === "both" ? "双向" : "正向"} ·
                  {r.side === "source" ? " 来源端 " : " 目标端 "}{r.role}{r.scopeKey && " · " + r.scopeKey}</div>
                <Ref name="映射修订" value={r.revision} />
              </div>)}
              <Raw title="字段路径与完整参数" data={{path, containers, field}} />
            </div>
          </details>;
        })}
      </div>
      <Pager name="字段" page={page} load={load} />
    </>}
  </>;
}

function Details({ api, item, children, denied, compareProfiles }: ProfileLink & {
  api: Client; item: Item; children: Open; denied: (e: Error) => void;
}) {
  const spec = useTask<Spec>(denied);
  const heading = useRef<HTMLHeadingElement>(null);
  const controls = useRef<HTMLDivElement>(null);
  useEffect(() => { heading.current?.focus(); }, [item]);
  useEffect(() => { if (spec.data) controls.current?.focus(); }, [spec.data]);
  const { operationId, ...params } = item.description;
  const { kind, target, scopeKey, supply } = params;
  function inspect() {
    spec.run(async () => {
      const next = await api.call<Spec>("capabilities", params);
      if (supply && !next.operations.some((op) =>
        op.ports?.some((p) => p.input.selection === item.selection && p.input.port === item.port))) {
        throw new Error("供应选择或可见端口已变化，请重新搜索。");
      }
      return next;
    });
  }
  return <div className="stack">
    <section className="panel">
      <div className="row">
        <h2 ref={heading} tabIndex={-1}>{item.label || kinds[kind]}</h2>
        {operationId === "getCapabilities" && <button className="primary" onClick={inspect} disabled={spec.busy}>
          {supply ? "查看供应端口" : "查看可用操作"} <ArrowRight />
        </button>}
      </div>
      <div>
        <Ref name={kinds[kind]} value={target} />
        {params.dataset && <Ref name="所属数据集" value={params.dataset} />}
        {scopeKey && <p>分区 · {scopeKey}</p>}
        {item.revision && <Ref name="模型修订" value={item.revision} />}
        {item.selection && <Ref name="供应选择" value={item.selection} />}
        {supply && <p>公开端口 · {item.port}　角色 · {item.role} / {item.ordinal}</p>}
      </div>
      {item.fieldsAvailable === false ? <p>当前范围只可列举对象，未开放字段说明。</p>
        : api.permits("catalog_fields") && <FieldList api={api} item={item} denied={denied} />}
      {kind === "content" && <QualityTrail api={api} start={{kind, ref:target}} />}
      {kind === "dataset" && !supply && api.permits("inspect_changes") && <details>
        <summary>核查本分区的采用变化</summary>
        <DatasetChanges api={api} dataset={target} scopeKey={scopeKey} compareProfiles={compareProfiles} />
      </details>}
      {api.permits("trace") && <details>
        <summary>核查血缘与影响</summary>
        <TraceLookup api={api} initial={item.selection ?? target}
          kind={supply ? "supply_selection" : kind === "source_slice" ? "submission" : kind} />
      </details>}
      {spec.status}
    </section>
    {spec.data && <div ref={controls} tabIndex={-1} aria-label="所选目标的可用操作" className="stack">
      {children(spec.data, denied)}
    </div>}
  </div>;
}

export function Directory({ api, children, compareProfiles }: ProfileLink & { api: Client; children: Open }) {
  const [path, setPath] = useState<Path>([]);
  const [selected, select] = useState<Item>();
  const [warning, setWarning] = useState("");
  const page = useTask<Page<Item>>();
  const [filters, setFilters] = useState<object>({});
  function clear() {
    select(undefined);
    setWarning("");
    page.clear();
  }
  function load(cursor?: string, conditions = filters) {
    clear();
    page.run(() => api.call("catalog_search", { ...conditions, cursor, limit: 8 }));
  }
  function denied(e: Error) {
    clear();
    setWarning(e.message);
  }
  return <div className="studio stack directory">
    <form className="panel" role="search" aria-label="目录搜索" onChange={clear}
      onReset={() => {setPath([]); clear();}} onSubmit={(e) => {
      e.preventDefault();
      const values = new FormData(e.currentTarget);
      const next = Object.fromEntries([...values].filter(([, value]) => value !== ""));
      const conditions = { ...next, path: path.length && path[0] ? path : undefined };
      setFilters(conditions);
      load(undefined, conditions);
    }}>
      <div className="search-row">
        <Field title="搜索目录">
          <input name="q" type="search" placeholder="输入名称、字段或含义" />
        </Field>
        <Field title="对象类型"><select name="kind" aria-label="对象类型">
          <option value="">全部对象</option>
          {Object.entries(kinds).map(([key, value]) => <option value={key} key={key}>{value}</option>)}
        </select></Field>
        <Field title="字段类型"><select name="fieldType" aria-label="字段类型">
          <option value="">全部类型</option>
          {Object.keys(templates).map((type) => <option key={type} value={type}>{typeName({type})}</option>)}
        </select></Field>
        <Field title="单位"><input name="unit" placeholder="准确单位" /></Field>
        <button className="primary" disabled={page.busy || (path.length > 1 && path.includes(""))}><Search />查找数据</button>
      </div>
      <button type="reset" className="text clear-catalog">清除筛选</button>
      <details>
        <summary>更多条件</summary>
        <div className="entry-main">
          <div className="grid">
            <Field title="字段含义"><input name="meaning" /></Field>
            <Field title="计量维度"><input name="dimension" /></Field>
            <Field title="提供方式"><select name="supply" aria-label="提供方式">
              <option value="">全部方式</option><option value="false">直接读取</option><option value="true">正式供应</option>
            </select></Field>
            <Field title="映射修订"><input name="mapping" /></Field>
          </div>
          <PathInput title="字段完整路径" value={path} onChange={(v) => { clear(); setPath(v); }} />
        </div>
      </details>
    </form>
    {page.status}
    {warning && <p role="alert" className="warning">{warning}。请刷新当前范围。</p>}
    {page.data ? !page.data.items.length ? <Empty>没有找到匹配的可见对象。请尝试减少筛选条件。</Empty> :
      <div className="discovery-grid">
        <section className="panel discovery-items">
          <h2>搜索结果 <span role="status"><Count>本页 {page.data.items.length} 项</Count></span></h2>
          {page.data.items.map((item, i) => {
            const {kind, target, supply, scopeKey} = item.description;
            return <button key={i} className="item" aria-pressed={selected === item} onClick={() => select(item)}>
              <span>
                <strong>{item.label || kinds[kind]} · {target.slice(0,8)}</strong>
                <small>{supply ? "正式供应 · " + kinds[kind] : "直接读取"}{scopeKey && " · " + scopeKey}</small>
                {item.matches.map((m,j) => <small key={j}>
                  {m.path && pathName(m.path) + " · "}{attributes[m.attribute] ?? m.attribute} · {m.value}
                </small>)}
              </span>
              <ChevronRight />
            </button>;
          })}
          <Pager page={page.data} name="目标" load={load} />
        </section>
        {selected
          ? <Details key={JSON.stringify([selected.description, selected.port, selected.role, selected.ordinal])}
              item={selected} api={api} denied={denied} compareProfiles={compareProfiles}>{children}</Details>
          : <Empty>选择一个目标，查看它的说明与可用范围。</Empty>}
      </div>
      : !warning && !page.status && <Empty>可以留空搜索，浏览当前权限内的目录。查看说明不会读取数据正文。</Empty>}
  </div>;
}
