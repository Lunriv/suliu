import { Publication } from "./publication";
import { fieldAt, Rows } from "./records";
import { type CalculationLink, DraftEditor } from "./calculate";
import { SubscribeForm } from "./feedback";
import { Receive } from "./exchange";
import { QualityTrail } from "./quality";
import { Directory } from "./directory";
import type { ProfileLink } from "./profile";
import { useEffect, useState } from "react";
import { ArrowRight, ChevronRight, Database, Plus, Search, Trash2 } from "lucide-react";
import {
  coverage,
  pathName,
  precision,
  typeName,
  type Client,
  type Operation,
  type Path,
  type PublicPort,
  type Result,
  type Spec,
} from "./api";
import { Count, Empty, Field, Raw, Ref, Tabs, useTask } from "./ui";

const labels = { source_slice: "来源切面", dataset: "数据集", content: "固定内容版" };
type Kind = keyof typeof labels;
type Page = { items: { target: { ref: string; dataset?: string }; revision: string }[]; nextCursor: string | null };
type Props = { api: Client; verify: (ref: string) => void };
type DisplayRows = Omit<Result, "multiplicity" | "truncated" | "limitations"> &
  Partial<Pick<Result, "multiplicity" | "truncated" | "limitations">>;
const pathId = (p: Path) => JSON.stringify(p);
function Table({
  api,
  reply: r,
  verify,
  canVerify,
  heading,
}: {
  api: Client;
  reply: DisplayRows;
  verify: Props["verify"];
  canVerify: boolean;
  heading?: string;
}) {
  return (
    <section className="panel results">
      <div className="row">
        <h2>
          {heading || "查询结果"} <Count>{r.result.length} 条</Count>
        </h2>
        <span className="inline">
          {coverage[r.coverage]}{r.multiplicity === "bag" ? " · 保留重数" : r.multiplicity === "distinct" ? " · 已消重" : ""} ·{" "}
          {r.descriptor.ordered ? "有序" : "无序"}
        </span>
      </div>
      {r.truncated && (
        <p className="warning">
          已截断{r.limitations?.includes("unstable_prefix") ? "，无序前缀不可复现" : ""}
        </p>
      )}
      <Rows descriptor={r.descriptor} rows={r.result} encoding={r.encoding} />
      {!r.result.length && (
        <Empty>{r.truncated ? "当前上限未返回成员" : "查询成功，结果为空"}</Empty>
      )}
      {r.contents?.map((c,i) => <div key={i}>
        {c.timeBasis && <>
          <strong>{c.timeBasis.knownAt ? "当时所知" : "当前重述"}</strong>
          <p>实际采用时间 · {c.timeBasis.adoptedAt}</p>
          {c.timeBasis.knownAt && <p>获知截止 · {c.timeBasis.knownAt}</p>}
          {c.timeBasis.validAt && <p>有效时点 · {c.timeBasis.validAt}</p>}
          {c.timeBasis.content !== c.content && <Ref name="选定基版" value={c.timeBasis.content} />}
        </>}
        <Ref name={c.scopeKey ? c.scopeKey + " · 内容版" : "实际内容版"} value={c.content} />
        {c.selection && <Ref name="采用选择" value={c.selection} />}
        <QualityTrail api={api} start={c.selection ? {kind:"selection",ref:c.selection} : {kind:"content",ref:c.content}} />
      </div>)}
      <Raw
        title="结果结构与编码"
        data={{ descriptor: r.descriptor, encoding: r.encoding, limitations: r.limitations }}
      />
      {!heading && <div className="row">
        <Ref name="交付引用" value={r.deliveryRef} />
        {canVerify && (
          <button onClick={() => verify(r.deliveryRef)}>
            查证交付 <ArrowRight />
          </button>
        )}
      </div>}
    </section>
  );
}
type Projection = { key: string; path: Path; add?: Path };
function Builder({
  api,
  spec,
  op,
  verify,
  denied,
}: Props & { spec: Spec; op: Operation; denied: (e: Error) => void }) {
  const model = spec.descriptor!;
  const { project, filters, add, distinct } = op.fields!;
  const [cols, setCols] = useState<Projection[]>(() =>
    project
      .filter((p) => !project.some((a) => a.length < p.length && a.every((s, i) => s === p[i])))
      .map((p) => ({ path: p, key: p.length === 1 ? p[0] : pathId(p) })),
  );
  const [filter, setFilter] = useState("");
  const [limit, setLimit] = useState("");
  const [unique, setUnique] = useState(false);
  const [complete, setComplete] = useState(false);
  const task = useTask<Result>(denied);
  const scalar = cols.every((c) => c.add || distinct.some((p) => pathId(p) === pathId(c.path)));
  function change(next: Projection[]) {
    setCols(next);
    setUnique(false);
    task.clear();
  }
  function edit(i: number, changes: Partial<Projection>) {
    change(cols.map((c, j) => (i === j ? { ...c, ...changes } : c)));
  }
  const valid =
    cols.length > 0 &&
    cols.every((c) => c.key) &&
    new Set(cols.map((c) => c.key)).size === cols.length;
  const query = {
    inputs: op.inputs,
    projection: cols,
    filter: filter === "" ? null : filters[Number(filter)],
    limit: limit === "" ? null : Number(limit),
    distinct: unique,
    requireComplete: complete,
  };
  const compatible = (p: Path, q: Path) => {
    const a = fieldAt(model, p).value,
      b = fieldAt(model, q).value;
    const precision =
      Math.max(a.precision! - a.scale!, b.precision! - b.scale!) + Math.max(a.scale!, b.scale!) + 1;
    return (
      a.unit === b.unit &&
      a.dimension === b.dimension &&
      op.constraints?.maxAdditionPrecision !== undefined && precision <= op.constraints.maxAdditionPrecision
    );
  };
  const options = (paths: Path[]) =>
    paths.map((p) => (
      <option key={pathId(p)} value={pathId(p)}>
        {pathName(p)}
      </option>
    ));
  return (
    <>
      <section className="panel">
        <div className="row">
          <h2>
            输出字段 <Count>{cols.length}</Count>
          </h2>
          <div className="inline">
            {project.length > 0 && (
              <button onClick={() => change([...cols, { path: project[0], key: "" }])}>
                <Plus />
                投影
              </button>
            )}
            {add.length > 0 && (
              <button onClick={() => change([...cols, { path: add[0], add: add[0], key: "" }])}>
                <Plus />
                加法
              </button>
            )}
          </div>
        </div>
        <small>
          单次最多 {spec.constraints.maxMembers} 条 · 响应上限 {spec.constraints.maxResponseBytes}{" "}
          字节 · 执行时重新核权
        </small>
        <div className="stack">
          {cols.map((c, i) => {
            const v = fieldAt(model, c.path).value;
            return (
              <div key={i} className="column">
                <select
                  aria-label={"来源字段 " + (i + 1)}
                  value={pathId(c.path)}
                  onChange={(e) => {
                    const path = JSON.parse(e.target.value);
                    edit(i, c.add ? { path, add: path } : { path });
                  }}
                >
                  {options(c.add ? add : project)}
                </select>
                {c.add ? (
                  <>
                    <Plus />
                    <select
                      aria-label={"加数 " + (i + 1)}
                      value={pathId(c.add)}
                      onChange={(e) => edit(i, { add: JSON.parse(e.target.value) })}
                    >
                      {options(add.filter((p) => compatible(c.path, p)))}
                    </select>
                  </>
                ) : (
                  <small>
                    {typeName(v)}
                    {precision(v)}
                  </small>
                )}
                <ArrowRight />
                <input
                  aria-label={"输出键 " + (i + 1)}
                  placeholder="唯一输出键"
                  value={c.key}
                  onChange={(e) => edit(i, { key: e.target.value })}
                />
                <button
                  className="icon"
                  title="移除字段"
                  onClick={() => change(cols.filter((_, j) => i !== j))}
                >
                  <Trash2 />
                </button>
              </div>
            );
          })}
        </div>
        {!valid && <p className="muted">至少选择一个字段，输出键须非空且唯一。</p>}
        <div className="grid">
          <Field title="允许的筛选条件">
            <select
              value={filter}
              onChange={(e) => {
                task.clear();
                setFilter(e.target.value);
              }}
            >
              <option value="">不附加条件</option>
              {filters.map((f, i) => (
                <option key={i} value={i}>
                  {pathName(f.path)} · {f.op} {JSON.stringify(f.value ?? "")}
                </option>
              ))}
            </select>
          </Field>
          <Field title="返回上限">
            <input
              type="number"
              min={0}
              value={limit}
              placeholder={"最多 " + spec.constraints.maxMembers + " 条"}
              onChange={(e) => {
                setLimit(e.target.value);
                task.clear();
              }}
            />
          </Field>
        </div>
        <div className="row">
          <div className="inline">
            <label>
              <input
                type="checkbox"
                disabled={!scalar}
                checked={unique}
                onChange={(e) => {
                  task.clear();
                  setUnique(e.target.checked);
                }}
              />
              消重
            </label>
            <label>
              <input
                type="checkbox"
                checked={complete}
                onChange={(e) => {
                  task.clear();
                  setComplete(e.target.checked);
                }}
              />
              仅完整结果
            </label>
          </div>
          <Receive {...{ api, spec, query, verify, denied }} ready={valid} busy={task.busy} clear={task.clear}
            run={(body) => task.run(() => api.call<Result>(["query", "query"], body, undefined, spec))} />
        </div>
        {task.status}
      </section>
      {task.data && (
        <Table
          api={api}
          reply={task.data}
          verify={verify}
          canVerify={spec.operations.some((o) => o.operation === "verify_delivery")}
        />
      )}
    </>
  );
}

type PublicResult = {
  deliveryRef: string; encoding: Result["encoding"];
  outputs: (Pick<Result,"descriptor"|"result"|"coverage"> & {role:string;ordinal:number;port:string})[];
};
type OutputField = {path:Path; key:string};
type Participation = {port:PublicPort; role:string; ordinal:number; fields:OutputField[]};

function SupplyBuilder({api, verify, spec,ports,denied}: Props & {
  spec: Spec; ports: PublicPort[]; denied?: (error: Error) => void;
}) {
  const [slots,setSlots]=useState<Participation[]>([]);
  const run=useTask<PublicResult>(denied);
  const [serial,setSerial]=useState(1);
  function update(next: Participation[]) {run.clear();setSlots(next)}
  function add(port:PublicPort) {
    const {role}=port.input;
    let ordinal=Number.isSafeInteger(port.input.ordinal)?port.input.ordinal:0;
    while(slots.some(s=>s.role===role && s.ordinal===ordinal)) ordinal++;
    update([...slots,{port,role,ordinal,fields:[{path:port.project[0],key:"out"+serial}]}]);
    setSerial(serial+1)
  }
  const inputs=slots.map(({port,role,ordinal})=>({...port.input,role,ordinal}));
  const projection=slots.flatMap(({role,ordinal,fields})=>fields.map(f=>({...f,role,ordinal})));
  const conflict=new Set(projection.map(p=>p.key)).size!==projection.length ||
    new Set(inputs.map(i=>JSON.stringify([i.role,i.ordinal]))).size!==inputs.length;
  const ready = slots.length > 0 && !conflict && slots.every(s => s.role.trim() && s.ordinal >= 0 && s.fields.every(f => f.key.trim()));
  const reply=run.data;
  return <div className="stack">
    <section className="panel stack">
      <h2>公开端口</h2>
      <Ref name="当前供应选择" value={ports[0].input.selection}/>
      <p>只读取加入查询的端口。同一端口可以多次加入，每个角色独立返回结果。</p>
      <div className="inline">{ports.map(p=><button key={p.input.port} onClick={()=>add(p)}><Plus/>加入 {p.input.port}</button>)}</div>
      {slots.map((s,n)=>{
        const edit=(change:Partial<Participation>)=>update(slots.map((v,i)=>i===n?{...s,...change}:v));
        return <div className="notice stack" key={n}>
          <div className="row"><strong>{s.port.input.port} · {s.port.descriptor.grain}</strong>
            <button onClick={()=>update(slots.filter((_,i)=>i!==n))}>移除角色</button></div>
          <div className="row">
            <Field title="输入角色"><input value={s.role} onChange={e=>edit({role:e.target.value})}/></Field>
            <Field title="角色序号"><input type="number" min="0" max={Number.MAX_SAFE_INTEGER} value={s.ordinal} onChange={e=>edit({ordinal:Number(e.target.value)})}/></Field>
          </div>
          {s.fields.map((f,j)=>{
            const change=(v:Partial<OutputField>)=>edit({fields:s.fields.map((item,k)=>k===j?{...item,...v}:item)});
            return <div className="row" key={j}>
              <Field title="投影字段"><select value={pathId(f.path)} onChange={e=>change({path:JSON.parse(e.target.value)})}>
                {s.port.project.map(p=><option value={pathId(p)} key={pathId(p)}>{pathName(p)} · {typeName(fieldAt(s.port.descriptor,p).value)}</option>)}
              </select></Field>
              <Field title="输出键"><input value={f.key} onChange={e=>change({key:e.target.value})}/></Field>
              {s.fields.length>1 && <button onClick={()=>edit({fields:s.fields.filter((_,k)=>k!==j)})}>移除字段</button>}
            </div>})}
          <button onClick={()=>{edit({fields:[...s.fields,{key:"out"+serial,path:s.port.project[0]}]});setSerial(serial+1)}}>增加投影</button>
        </div>
      })}
      {conflict && <p className="warning">角色与序号的组合、各输出键须分别唯一。</p>}
      <Receive {...{ api, spec, ready, verify, denied }} query={{ inputs, projection }} busy={run.busy} clear={run.clear}
        run={(body) => run.run(() => api.call(["query", "query"], body, undefined, spec))} />
      {run.status}
      {ready && api.permits(["subscribe", "subscribe"]) && new Set(inputs.map(i => i.port)).size === inputs.length &&
        <SubscribeForm api={api} plan={{ inputs, projection }} />}
      <Raw data={spec}/>
    </section>
    {reply && <>
      <div className="panel row"><Ref name="交付引用" value={reply.deliveryRef}/>
      {spec.operations.some(o=>o.operation==="verify_delivery") && <button onClick={()=>verify(reply.deliveryRef)}>查证交付 <ArrowRight/></button>}</div>
      {reply.outputs.map(o=><Table key={JSON.stringify([o.role,o.ordinal])} api={api} verify={verify} canVerify={false}
        heading={o.port+" · "+o.role+" / "+o.ordinal}
        reply={{...o,encoding:reply.encoding,deliveryRef:reply.deliveryRef}}/>)}
    </>}
  </div>
}

function Supply({api,verify}:Props) {
  const description=useTask<Spec>();
  const spec=description.data;
  const ports=spec?.operations.find(o=>o.operation==="query")?.ports;
  return <div className="explore">
    <div className="panel catalog">
      <h2>供应目标</h2>
      {api.root.supplies?.map(t=><button className="item" key={t.ref} title={t.ref}
          onClick={()=>{const {target,kind,supply}=t.description;description.run(()=>api.call("capabilities",{target,kind,supply}))}}>
        {{dataset:"数据集",asset:"组合资产",product:"数据产品"}[t.kind]} · {t.ref.slice(0,8)}<ChevronRight/></button>)}
    </div>
    {spec && ports?.length ? <SupplyBuilder {...{api,verify,spec,ports}}/> :
      description.status || <Empty>选择供应目标，查看当前可用的公开端口。</Empty>}
  </div>
}

function EndPublication({api}:{api:Client}) {
  const [cancel,setCancel]=useState(false);
  const result=useTask<{decision:string;selection:string|null;effectiveAt:string;allowPrepared:boolean}>();
  return <form className="panel stack" onChange={e=>{
    result.clear();
    if (!e.target.matches("[name=confirmed]")) e.currentTarget.querySelector<HTMLInputElement>("[name=confirmed]")!.checked=false;
  }} onSubmit={e=>{
    e.preventDefault();
    const data=new FormData(e.currentTarget);
    result.run(()=>api.call("withdraw_release",{instruction:{
      action:cancel?"cancel_candidate":"stop_supply",scopeKey:data.get("key"),recipient:data.get("recipient"),
      reason:data.get("reason"),issuedAt:new Date().toISOString(),
      ...(!cancel && {selection:data.get("selection"),allowPrepared:data.get("completion")==="allow"})
    }},String(data.get("release"))))
  }}>
    <h2>供应退出</h2>
    <fieldset className="stack" disabled={result.busy}>
      <Field title="退出方式"><select value={cancel?"cancel":"end"} onChange={e=>setCancel(e.target.value==="cancel")}>
        <option value="end">结束当前供应</option><option value="cancel">撤销未选候选</option>
      </select></Field>
      <div className="row">
        <Field title="服务范围键"><input name="key" required/></Field>
        <Field title="接收方"><input name="recipient" required/></Field>
      </div>
      <Field title="发布清单引用"><input name="release" required/></Field>
      {!cancel && <>
        <Field title="当前供应选择引用"><input name="selection" required/></Field>
        <Field title="已登记的在途交接"><select required name="completion" defaultValue="">
          <option value="" disabled>请选择处理方式</option>
          <option value="stop">在下一个可中止处停止</option>
          <option value="allow">权限与来源仍有效时允许完成</option>
        </select></Field>
      </>}
      <Field title="退出原因"><input required name="reason"/></Field>
      <p>{cancel?"仅未被选择过的候选可撤销，撤销后不能再选。":"立即结束这次选择。其他供应及合法直读保持独立，历史交付仍可清查。"}</p>
      <label><input required name="confirmed" type="checkbox"/> 已核对范围，确认此次操作不会删除数据</label>
      <button className="danger" disabled={!!result.data}>{cancel?"确认撤销候选":"确认结束供应"}</button>
    </fieldset>
    {result.status}
    {result.data && <div className="notice">
      <strong>{result.data.selection?"已结束指定供应":"已撤销候选"}</strong>
      <p>生效于 {result.data.effectiveAt}</p>
      <Ref name="退出决定" value={result.data.decision}/>
      <Raw title="退出依据" data={result.data}/>
    </div>}
  </form>
}

export function Explore({ api, verify, calculate, compareProfiles }: Props & CalculationLink & ProfileLink) {
  const [kind, setKind] = useState<Kind>("source_slice");
  const [tab,setTab]=useState("直接读取");
  const choices=["直接读取"];
  if (api.permits("catalog_search")) choices.push("目录搜索");
  if (api.permits(["evaluate", "query"], api.root, "calculation")) choices.push("临时计算");
  if (api.root.supplies?.length) choices.push("正式供应");
  if (["prepare_release","select_release","verify_release"].some(api.has)) choices.push("发布核查");
  if (api.has("withdraw_release")) choices.push("供应退出");
  return <>
    {choices.length>1 && <Tabs choices={choices} active={tab} select={setTab}/>}
    {tab === "目录搜索" ? <Directory api={api} compareProfiles={compareProfiles}>
      {(spec, denied) => <ReadTarget {...{api, verify, spec, denied}} />}
    </Directory>
      : tab === "临时计算" ? <DraftEditor api={api} verify={verify}
      locate={(result) => calculate({ tab: "确定结果", result })}
      call={api.permits(["call", "describeCalculation"]) ? (revision) => calculate({ tab: "调用修订", revision }) : undefined} />
      : tab === "供应退出" ? <EndPublication api={api} />
      : tab === "正式供应" ? <Supply api={api} verify={verify} />
      : tab === "发布核查" ? <Publication api={api} />
      : <Catalog key={kind} {...{api, verify, kind, setKind}} />}
  </>;
}

function ReadTarget({ api, verify, spec, denied }: Props & { spec: Spec; denied: (e: Error) => void }) {
  const op = spec.operations.find((o) => o.operation === "query");
  if (!op) return <Empty>{spec.descriptor ? "仅可查看说明，当前无可用查询。" : "仅可查看引用。"}</Empty>;
  if (op.ports?.length) return <SupplyBuilder {...{api, verify, spec, ports: op.ports, denied}} />;
  if (op.fields && spec.descriptor && op.outputs?.mode === "inline" &&
      op.outputs.shape === "records" && op.outputs.mediaType === "application/json") {
    return <Builder {...{api, verify, spec, op, denied}} />;
  }
  return <Empty>该操作的输出形式尚不支持。</Empty>;
}

function Catalog({api, verify, kind, setKind}: Props & { kind: Kind; setKind: (k: Kind) => void }) {
  const [parent, setParent] = useState("");
  const [validAt, setValidAt] = useState("");
  const [knownAt, setKnownAt] = useState("");
  const [partition, setPartition] = useState("");
  const list = useTask<Page>();
  const target = useTask<Spec>();
  const explanation = useTask<{ descriptor: unknown }>();
  const [ref, setRef] = useState("");
  const [denied, setDenied] = useState("");
  const load = (cursor?: string) => list.run(() => api.call("catalog", { kind, cursor, limit: 8 }));
  useEffect(() => {
    if (api.has("catalog")) load();
  }, [api]);
  function open(id: string, dataset = parent) {
    explanation.clear();
    setParent(dataset);
    setRef(id);
    setDenied("");
    target.run(() => api.call("capabilities", { kind, target: id, dataset: dataset || undefined, scopeKey: partition || undefined,
      validAt: validAt.trim() || undefined, knownAt: knownAt.trim() || undefined }));
  }
  const spec = target.data;
  return (
    <div className="explore">
      <div className="panel catalog">
        <h2>
          <Database />
          可见目录
        </h2>
        <Field title="目标类型">
          <select value={kind} onChange={e => setKind(e.target.value as Kind)}>
            {Object.entries(labels).map(([k, v]) => <option value={k} key={k}>{v}</option>)}
          </select>
        </Field>
        {list.status}
        {!api.has("catalog") ? (
          <p>无列举权限，可使用已知引用。</p>
        ) : list.data?.items.length === 0 ? (
          <p>当前类型没有可列举的目标。</p>
        ) : (
          list.data?.items.map(({ target: t, revision }) => (
            <button
              className={"item " + (ref === t.ref ? "chosen" : "")}
              key={t.ref}
              title={t.ref}
              onClick={() => open(t.ref,t.dataset)}
            >
              <span>
                {kind === "source_slice" ? "切面" : labels[kind]} · {t.ref.slice(0, 8)}
                <small>修订 {revision.slice(0, 8)}</small>
              </span>
              <ChevronRight />
            </button>
          ))
        )}
        {list.data && (
          <div className="row">
            <button className="text" onClick={() => load()}>
              回到首页
            </button>
            {list.data.nextCursor && (
              <button className="text" onClick={() => load(list.data?.nextCursor ?? undefined)}>
                下一页
              </button>
            )}
          </div>
        )}
      </div>
      <div className="stack">
        <section className="panel">
          {kind === "content" && <Field title="所属数据集">
            <input value={parent} onChange={e => {target.clear(); setParent(e.target.value);}} />
          </Field>}
          {kind === "dataset" && <>
            <div className="grid">
              <Field title="有效时点">
                <input value={validAt} placeholder="带时区，如 2025-01-01T00:00:00Z"
                  onChange={e => { target.clear(); setValidAt(e.target.value); }} />
              </Field>
              <Field title="获知截止">
                <input value={knownAt} placeholder="可粘贴采用时间，保留小数位"
                  onChange={e => { target.clear(); setKnownAt(e.target.value); }} />
              </Field>
            </div>
            <small>{knownAt ? "当时所知 · 仅使用截止时该目标已采用的内容" :
              validAt ? "当前重述 · 按目标当前采用的修订解释有效时点" : "当前采用 · 留空读取整个选定版"}</small>
          </>}
          {kind === "dataset" && <Field title="分区名称 · 整读留空">
            <input value={partition} onChange={e => {target.clear(); setPartition(e.target.value);}} />
          </Field>}
          <form
            className="inline"
            onSubmit={(e) => {
              e.preventDefault();
              open(ref);
            }}
          >
            <input
              required
              aria-label={kind === "source_slice" ? "切面引用" : labels[kind] + "引用"}
              value={ref}
              placeholder={"输入已知" + labels[kind] + "引用"}
              onChange={(e) => {
                target.clear();
                setRef(e.target.value);
                setDenied("");
              }}
            />
            <button disabled={target.busy}>
              <Search />
              读取能力
            </button>
          </form>
          {target.status}
          {denied && (
            <p role="alert" className="warning">
              {denied}，已移除上次预览。请刷新当前范围。
            </p>
          )}
          {spec && (
            <>
              <Ref name="模型修订" value={spec.revision!} />
              {spec.descriptor && <Raw data={spec.descriptor} title="可见字段与结构" />}
              {kind === "content" && api.permits(["describe", "readDatasetRevision"], spec) && (
                <>
                  <button type="button" disabled={explanation.busy} onClick={() => explanation.run(() =>
                    api.call(["describe", "readDatasetRevision"], {}, { id: parent, rev: ref }, spec)
                  )}>核对固定版结构</button>
                  {explanation.status}
                  {explanation.data && <Raw data={explanation.data.descriptor} title="原固定版结构" />}
                </>
              )}
              {kind==="content" && <QualityTrail key={ref} api={api} start={{kind:"content",ref}} />}
            </>
          )}
        </section>
        {!spec && !target.busy && !target.status && !denied && (
          <Empty>从目录选择目标，或输入已知引用读取可用操作。</Empty>
        )}
        {spec && <ReadTarget {...{api, spec, verify}} denied={(e) => {
          target.clear();
          list.clear();
          setDenied(e.message);
        }} />}
      </div>
    </div>
  );
}
