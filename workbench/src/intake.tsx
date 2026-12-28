import { Counts, DecideQuality, QualityTrail, qualityLabels, type Summary } from "./quality";
import { Fragment, useState } from "react";
import { Plus, Trash2 } from "lucide-react";
import { coverage, templates, typeName, type Client, type Descriptor } from "./api";
import { Empty, Field, Raw, Ref, Tabs, useTask } from "./ui";
import { BindingLinks, Observations, bindingFields, type Link, type Observation } from "./observations";
import { BatchScope, SourceProgress, segmentFrom, sourceScope, type SourceScope } from "./progress";

type Props = { api: Client };
type Receipt = { definition: string; revision: string; number: number; issued: boolean };
type Draft = {
  label: string;
  structureVersion: string;
  semanticVersion: string;
  body: { kind: string; descriptor?: Descriptor; modelRevision?: string; changes?: object };
};
type Revision = {
  definition: Draft;
  definitionRef: string;
  revision: string;
  number: number;
  issued: boolean;
  historical: boolean;
  retirements: Decision[];
};
type Row = {
  key: string;
  type: string;
  params: string;
  label: string;
  meaning: string;
  required: boolean;
  nullable: boolean;
};
const blank = (): Row => ({
  key: "",
  type: "text",
  params: "{}",
  label: "",
  meaning: "",
  required: true,
  nullable: false,
});
function rowsFrom(d: Descriptor) {
  return Object.entries(d.fields).map(([key, field]) => {
    const { type, ...params } = field.value;
    return {
      key,
      type,
      params: JSON.stringify(params),
      label: field.label ?? "",
      meaning: field.meaning ?? "",
      required: !!field.required,
      nullable: !!field.nullable,
    };
  });
}
function exact(raw: string) {
  return JSON.parse(raw, (_, v) => {
    if (typeof v === "number" && !Number.isSafeInteger(v))
      throw new Error("精确数值请用字符串填写");
    return v;
  });
}
function modelFields(rows: Row[]) {
  if (rows.some((r) => !r.key) || new Set(rows.map((r) => r.key)).size !== rows.length)
    throw new Error("字段键须非空且唯一");
  return Object.fromEntries(
    rows.map((row) => [
      row.key,
      {
        value: { ...exact(row.params), type: row.type },
        label: row.label || null,
        meaning: row.meaning || null,
        nullable: row.nullable,
        required: row.required,
      },
    ]),
  );
}
function RevisionTag({ r }: { r: Receipt }) {
  return (
    <div className="notice">
      <strong>
        {r.issued ? "已签发" : "草稿"} · 第 {r.number} 版
      </strong>
      <Ref name="定义引用" value={r.definition} />
      <Ref name="修订引用" value={r.revision} />
    </div>
  );
}
function observedRows(entry: Observation): Row[] {
  return entry.observation.fields.filter((f) => f.path.length === 1).map((f) => ({
    key: f.path[0],
    type: f.type && Object.hasOwn(templates, f.type) ? f.type : "",
    label: f.label ?? "",
    meaning: f.meaning ?? "",
    params: JSON.stringify({ dimension: f.dimension, unit: f.unit }),
    required: false,
    nullable: f.nullable ?? false,
  }));
}

function Editor({ api, source, basis }: Props & { source?: Revision; basis?: Observation }) {
  const draft = source?.definition,
    desc = draft?.body.descriptor;
  const [rows, setRows] = useState<Row[]>(() => desc ? rowsFrom(desc) : basis ? observedRows(basis) : [blank()]);
  const [kind, setKind] = useState(draft?.body.kind ?? "model");
  const [revise, setRevise] = useState(!!source || !api.has("register"));
  const saved = useTask<Receipt>();
  const [preview, show] = useState(false);
  const change = (i: number, p: Partial<Row>) =>
    setRows(rows.map((r, j) => (j === i ? { ...r, ...p } : r)));
  function submit(f: FormData) {
    const val = (k: string) => String(f.get(k) ?? "");
    saved.run(async () => {
      const body =
        kind === "source_contract"
          ? { kind, format: "json", modelRevision: val("modelRevision"),
              ...(val("changes").trim() ? { changes: exact(val("changes")) } : {}) }
          : {
              kind,
              descriptor: {
                fields: modelFields(rows),
                grain: val("grain"),
                key: exact(val("key")),
                ordered: f.has("ordered"),
                coverage: val("coverage"),
              },
            };
      const common = {
        scope: ["definition"],
        draft: {
          label: val("label"),
          structureVersion: val("structure"),
          semanticVersion: val("semantic"),
          body,
        },
      };
      return revise
        ? api.call("revise", { ...common, expectedRevision: val("previous") }, val("def"))
        : api.call("register", {
            ...common,
            expectedRevision: null,
            namespace: val("namespace"),
            shortKey: val("shortKey"),
          });
    });
  }
  let structure: unknown;
  if (preview)
    try {
      structure = modelFields(rows);
    } catch {
      structure = "请检查字段键和参数格式";
    }
  return (
    <form
      className="stack"
      onChange={saved.clear}
      onSubmit={(e) => {
        e.preventDefault();
        submit(new FormData(e.currentTarget));
      }}
    >
      <div className="row">
        <h2>定义编辑</h2>
        {api.has("register") && api.has("revise") && (
          <label>
            <input type="checkbox" checked={revise} onChange={(e) => setRevise(e.target.checked)} />
            修订已有定义
          </label>
        )}
      </div>
      {basis && <div className="notice">
        <strong>整理候选结构 · {basis.observation.objectKey}</strong>
        <Ref name="观察引用" value={basis.observationRef} />
        <p>只带入已观察的顶层字段。请补充嵌套结构和类型参数，核对必填、可空、单位和语义，再登记草稿。</p>
        <Raw title="核对原始观察" data={basis.observation} />
      </div>}
      <div className="grid">
        {revise ? (
          <Fragment key="revise">
            <Field title="定义引用">
              <input name="def" required defaultValue={source?.definitionRef} />
            </Field>
            <Field title="预期前版">
              <input name="previous" required defaultValue={source?.revision} />
            </Field>
          </Fragment>
        ) : (
          <Fragment key="register">
            <Field title="命名空间">
              <input name="namespace" required />
            </Field>
            <Field title="稳定键">
              <input name="shortKey" required />
            </Field>
          </Fragment>
        )}
        <Field title="定义名称">
          <input name="label" required defaultValue={draft?.label} />
        </Field>
        <Field title="定义类别">
          <select value={kind} onChange={(e) => setKind(e.target.value)}>
            <option value="model">数据模型</option>
            <option value="source_contract">来源契约</option>
          </select>
        </Field>
        <Field title="结构版本">
          <input name="structure" required defaultValue={draft?.structureVersion ?? "1"} />
        </Field>
        <Field title="语义版本">
          <input name="semantic" required defaultValue={draft?.semanticVersion ?? "1"} />
        </Field>
      </div>
      {kind === "source_contract" ? (
        <>
          <Field title="已签模型修订">
            <input name="modelRevision" defaultValue={draft?.body.modelRevision} required />
          </Field>
          <Field title="变化契约 · JSON（普通批次留空）">
            <textarea name="changes" defaultValue={draft?.body.changes ? JSON.stringify(draft.body.changes) : ""}
              placeholder='{"actions":["append"],"identity":"occurrence"}' rows={3} />
          </Field>
        </>
      ) : (
        <>
          <div className="grid">
            <Field title="粒度">
              <input name="grain" required defaultValue={desc?.grain} />
            </Field>
            <Field title="候选键路径数组">
              <input name="key" defaultValue={JSON.stringify(desc?.key ?? [])} />
            </Field>
            <Field title="覆盖声明">
              <select name="coverage" defaultValue={desc?.coverage ?? "unknown"}>
                {Object.entries(coverage).map(([k, v]) => (
                  <option key={k} value={k}>
                    {v}
                  </option>
                ))}
              </select>
            </Field>
            <label>
              <input type="checkbox" name="ordered" defaultChecked={desc?.ordered} />
              保留顺序
            </label>
          </div>
          <h3>字段结构</h3>
          {rows.map((r, i) => (
            <div key={i} className="editrow">
              <div className="inline">
                <input
                  aria-label={"字段键 " + (i + 1)}
                  placeholder="字段键"
                  required
                  value={r.key}
                  onChange={(e) => change(i, { key: e.target.value })}
                />
                <select
                  aria-label={"字段类型 " + (i + 1)}
                  required
                  value={r.type}
                  onChange={(e) =>
                    change(i, {
                      type: e.target.value,
                      params: JSON.stringify(templates[e.target.value]),
                    })
                  }
                >
                  {!r.type && <option value="">请选择类型</option>}
                  {Object.keys(templates).map((type) => (
                    <option value={type} key={type}>
                      {typeName({ type })}
                    </option>
                  ))}
                </select>
                <label>
                  <input
                    type="checkbox"
                    checked={r.required}
                    onChange={(e) => change(i, { required: e.target.checked })}
                  />
                  必填
                </label>
                <label>
                  <input
                    type="checkbox"
                    checked={r.nullable}
                    onChange={(e) => change(i, { nullable: e.target.checked })}
                  />
                  可空
                </label>
                <button
                  type="button"
                  className="icon"
                  title="删除字段"
                  onClick={() => setRows(rows.filter((_, j) => j !== i))}
                >
                  <Trash2 />
                </button>
              </div>
              <div className="inline">
                <input
                  aria-label="显示名"
                  placeholder="显示名（可选）"
                  value={r.label}
                  onChange={(e) => change(i, { label: e.target.value })}
                />
                <input
                  aria-label="语义"
                  placeholder="语义（可选）"
                  value={r.meaning}
                  onChange={(e) => change(i, { meaning: e.target.value })}
                />
              </div>
              {r.params !== "{}" || Object.keys(templates[r.type] ?? {}).length > 0 ? (
                <Field title="类型参数与嵌套结构 · JSON">
                  <textarea
                    rows={2}
                    value={r.params}
                    onChange={(e) => change(i, { params: e.target.value })}
                  />
                </Field>
              ) : null}
            </div>
          ))}
          <div className="inline">
            <button type="button" onClick={() => setRows([...rows, blank()])}>
              <Plus />
              添加字段
            </button>
            <button type="button" onClick={() => show(!preview)}>
              预览结构
            </button>
          </div>
          {preview && <pre>{JSON.stringify(structure, null, 2)}</pre>}
        </>
      )}
      <button className="primary" disabled={saved.busy}>
        {revise ? "提交修订" : "登记定义"}
      </button>
      {saved.status}
      {saved.data && <RevisionTag r={saved.data} />}
    </form>
  );
}
const uses = {
  contract: "来源契约", binding: "来源绑定", submission: "接收批次",
  dataset: "数据集要求", content: "内容版", delivery: "历史交接", release: "正式供应",
};
const actions = {
  review_binding: "复核绑定", review_input: "复核来件解释", review_requirement: "复核目标要求",
  review_content: "复核内容版", review_query: "复核原查询", review_release: "复核供应范围", keep_interpretation: "保留原解释",
  verify_evidence: "补充证据",
};
type Impact = {
  nextAfter: string | null;
  items: {
    kind: keyof typeof uses; ref: string; binding: number | null; current: boolean | null;
    confirmed: boolean | null; status: "affected" | "unknown" | "excluded"; action: keyof typeof actions;
    differences: Difference[];
  }[];
};

type Difference = { operation: {action: string}; path: string[]; reason: string; status: string };
const ranges = { all: "全部范围", binding: "契约签发与来源绑定", adoption: "目标登记与内容采用" };
type Decision = {
  decision: string; action: "stop_adoption" | "retire"; appliesTo: keyof typeof ranges;
  effectiveAt: string; effective: boolean;
};
type Retirement = {
  outcome: "recorded" | "blocked"; decision: Decision | null;
  impact: {
    bindings: number; selections: number; products: number; releases: number; unselected: number; retainedOrigins: number;
    confirmed: number; unconfirmed: number; truncated: boolean;
    items: {action: "rebind" | "migrate" | "unselected" | "revise_product" | "switch_release"; ref: string; scopeKey?: string}[];
  };
};
function DecisionLine({item}: {item: Decision}) {
  return <p>{item.action === "retire" ? "退役" : "停止新增采用"} · {ranges[item.appliesTo]} ·
    {item.effective ? " 已生效 " : " 将生效 "}{item.effectiveAt}</p>;
}
function RetirementForm({api,id,clear}:Props & {id:string;clear:()=>void}) {
  const task = useTask<Retirement>(clear);
  const [action, change] = useState("stop_adoption");
  const report = task.data?.impact;
  return <form className="stack" onChange={task.clear} onSubmit={e=>{
    e.preventDefault();
    const f = new FormData(e.currentTarget);
    task.run(()=>api.call("retire", {scope:["definition"],action,reason:f.get("reason"),
      appliesTo:f.get("appliesTo") || "all",effectiveAt:f.get("effectiveAt") || null},id));
  }}>
    <Field title="停止与退役">
      <select value={action} onChange={e=>change(e.target.value)}>
        <option value="stop_adoption">停止新增采用</option><option value="retire">复核并退役</option>
      </select>
    </Field>
    {action === "stop_adoption" && <Field title="停止范围">
      <select name="appliesTo">{Object.entries(ranges).map(([k,v])=><option key={k} value={k}>{v}</option>)}</select>
    </Field>}
    <Field title="决定原因"><input name="reason" required /></Field>
    <Field title="生效时间 · 留空立即生效"><input name="effectiveAt" placeholder="带时区的未来时间" /></Field>
    <small>现有来源须先换绑，已采用的分区须先迁出，在用产品须调整承诺后才可退役。原交付仍按当前权限查证。</small>
    <button disabled={!id || task.busy}>{action === "retire" ? "复核并退役" : "确认停止新增采用"}</button>
    {task.status}
    {report && <div className="notice">
      <strong>{task.data?.outcome==="blocked" ? "存在未迁依赖，未退役" : "决定已登记"}</strong>
      {task.data?.decision && <DecisionLine item={task.data.decision} />}
      <p>待换绑 {report.bindings} · 待迁出 {report.selections} · 尚未采用 {report.unselected}{report.products > 0 && <> · 待调整产品 {report.products}</>}{report.releases > 0 && <> · 待切换供应 {report.releases}</>}</p>
      <p>保留旧来源的范围 {report.retainedOrigins} · 历史实发 {report.confirmed} · 未确认 {report.unconfirmed}</p>
      {report.items.map((v,i)=><Ref key={i} name={{rebind:"换绑",migrate:"迁出",unselected:"未采用",revise_product:"调整产品",switch_release:"切换供应"}[v.action]+(v.scopeKey?" · "+v.scopeKey:"")} value={v.ref} />)}
      {report.truncated && <p>仅展示部分范围，可从使用影响继续查阅。</p>}
      <small>未登记的外部使用情况未知。</small>
    </div>}
  </form>;
}
function Differences({items}:{items: Difference[]}) {
  return <ul>{items.map((d,i)=><li key={i}>
    {d.operation.action} · {d.path.join(" / ") || "集合"} · {d.reason} · {d.status==="unknown"?"待核":"冲突"}
  </li>)}</ul>;
}

function Review({ api, edit }: Props & { edit: (r: Revision) => void }) {
  const [id, set] = useState("");
  const desc = useTask<Revision>(),
    compare = useTask<Difference[]>(desc.clear),
    impact = useTask<Impact>(desc.clear),
    issue = useTask<Receipt>(desc.clear);
  return (
    <div className="stack">
      <Field title="修订引用">
        <input
          value={id}
          onChange={(e) => {
            set(e.target.value);
            desc.clear();
            compare.clear();
            impact.clear();
            issue.clear();
          }}
        />
      </Field>
      {api.has("describe_revision") && (
        <>
          <button
            disabled={!id || desc.busy}
            onClick={() => desc.run(() => api.call("describe_revision", {}, id))}
          >
            查看修订
          </button>
          {desc.status}
          {desc.data && (
            <div className="notice">
              <strong>
                {desc.data.historical ? "历史版" : desc.data.issued ? "已签发" : "草稿"} · 第{" "}
                {desc.data.number} 版
              </strong>
              {desc.data.retirements.map(d=><DecisionLine key={d.decision} item={d} />)}
              <Raw data={desc.data.definition} />
              {api.has("revise") && desc.data.issued && ["model", "source_contract"].includes(desc.data.definition.body.kind) && (
                <button onClick={() => edit(desc.data!)}>以此版编辑修订</button>
              )}
            </div>
          )}
        </>
      )}
      {api.has("compare") && (
        <>
          <form
            className="stack"
            onSubmit={(e) => {
              e.preventDefault();
              const f = new FormData(e.currentTarget);
              const mode = (e.nativeEvent as SubmitEvent).submitter?.getAttribute("value");
              if (mode === "impact" || mode === "more") {
                const after = mode === "more" ? impact.data?.nextAfter : undefined;
                impact.run(() => api.call("compare", {
                  scope: ["definition"], readerRevision: f.get("reader"),
                  operations: exact(String(f.get("operations"))),
                  impact: { baseline: f.get("baseline"), after, limit: 5 },
                }, id));
                return;
              }
              compare.run(() =>
                api.call(
                  "compare",
                  {
                    scope: ["definition"],
                    readerRevision: f.get("reader"),
                    operations: exact(String(f.get("operations"))),
                  },
                  id,
                ),
              );
            }}
          >
            <small>上方修订为写方，按下方读方的操作逐项核对。</small>
            <Field title="读取方修订">
              <input name="reader" onChange={() => { compare.clear(); impact.clear(); }} required />
            </Field>
            <Field title="所需操作与字段路径 · JSON">
              <textarea name="operations" rows={2} required defaultValue={'[{"action":"read"}]'} onChange={()=>{ compare.clear(); impact.clear(); }} />
            </Field>
            <button disabled={!id || compare.busy}>比较读取兼容性</button>
            {api.has("trace") && (
              <>
                <Field title="影响定位方向">
                  <select name="baseline" onChange={impact.clear}>
                    <option value="writer">旧写方数据交给新读方</option>
                    <option value="reader">原读方接收新写方数据</option>
                  </select>
                </Field>
                <button value="impact" disabled={!id || impact.busy}>查看使用影响</button>
                {impact.status}
                {impact.data && (
                  <div className="notice">
                    <strong>已登记及实际使用范围</strong>
                    <p>未登记的外部使用情况未知。历史交接仅说明当次使用。</p>
                    {!impact.data.items.length && <p>本页没有已知依赖。</p>}
                    {impact.data.items.map((item) => (
                      <div key={[item.kind, item.ref, item.binding].join(":")}>
                        <Ref name={uses[item.kind]} value={item.ref} />
                        <p>
                          {item.binding && "绑定 " + item.binding + " · "}
                          {item.current !== null && (item.current ? "当前 · " : "历史 · ")}
                          {item.confirmed !== null && (item.confirmed ? "已发 · " : "实发未确认 · ")}
                          {{affected:"受影响",unknown:"待核",excluded:"本次可排除"}[item.status]}
                          {" · "}{actions[item.action]}
                        </p>
                        {!!item.differences.length && <Differences items={item.differences} />}
                        <Raw title="操作与差异路径" data={item} />
                      </div>
                    ))}
                    {impact.data.nextAfter && <button value="more">本页已截断，查看下一页</button>}
                  </div>
                )}
              </>
            )}
          </form>
          {compare.status}
          {compare.data &&
            (compare.data.length ? (
              <Differences items={compare.data} />
            ) : (
              <p>未发现读取差异</p>
            ))}
        </>
      )}
      {api.has("issue") && (
        <>
          <form
            className="stack"
            onSubmit={(e) => {
              e.preventDefault();
              const f = new FormData(e.currentTarget);
              desc.clear();
              issue.run(() =>
                api.call(
                  "issue",
                  {
                    scope: ["definition"],
                    expectedRevision: f.get("previous") || null,
                    review: f.get("review"),
                  },
                  id,
                ),
              );
            }}
          >
            <Field title="预期前版（首版留空）">
              <input name="previous" />
            </Field>
            <Field title="评审依据">
              <input name="review" required />
            </Field>
            <button className="primary" disabled={!id || issue.busy}>
              签发修订
            </button>
          </form>
          {issue.status}
          {issue.data && <RevisionTag r={issue.data} />}
        </>
      )}
      {api.has("retire") && <RetirementForm key={id} api={api} id={id} clear={desc.clear} />}
    </div>
  );
}
type Batch = {
  submission: string;
  received: number;
  validCount: number;
  coverage: string;
  missing?: number | string;
  excess?: number | string;
  change?: {
    action: string;
    quality?: {
      verdict: string; inherited: number; rechecked: number;
      observation: { total: number | null; passed: number; failed: number; unknown: number; unchecked: number } | null;
    };
    pending: Record<string, number[]>;
    differences?: { effect: string; incoming: number | null; prior: number | null; reason: string }[];
  };
  conflicts?: unknown[];
  unknown?: unknown[];
};
type Handoff = { basis: Observation; link: Link };

function IntakeAction({ api, tab, handoff, inspect }: Props & {
  tab: string; handoff?: Handoff; inspect: (scope: SourceScope) => void;
}) {
  const [links, setLinks] = useState<Link[]>(handoff ? [handoff.link] : []);
  const [mode, setMode] = useState("");
  const task = useTask<Batch>();
  const binding = useTask<{ source: string; bindingRevision: number; contractRevision: string }>();
  const source = ["来源登记", "换绑来源"].includes(tab),
    submit = tab === "提交批次",
    create = tab === "来源登记";
  const b = task.data;
  return (
    <form
      className="stack"
      onChange={() => {
        binding.clear();
        task.clear();
      }}
      onSubmit={(e) => {
        e.preventDefault();
        const f = new FormData(e.currentTarget),
          id = String(f.get("ref"));
        if (source) {
          const contractRevision = f.get("contract");
          binding.run(async () =>
            create
              ? api.call("register_source", {
                  ...bindingFields(links),
                  sourceKey: id,
                  protocol: "json",
                  expectedRevision: null,
                  trustedKeys: f.has("trusted"),
                  contractRevision,
                })
              : api.call(
                  "rebind",
                  { contractRevision, expectedRevision: Number(f.get("version")), ...bindingFields(links) },
                  id,
                ),
          );
        } else
          task.run(async () =>
            submit
              ? api.call(
                  "submit",
                  {
                    bindingRevision: Number(f.get("version")),
                    expectedCount: f.get("count") || null,
                    submissionKey: f.get("key") || null,
                    segment: segmentFrom(f),
                    change: String(f.get("change") || "").trim() ? exact(String(f.get("change"))) : undefined,
                  },
                  id,
                  undefined,
                  String(f.get("members")),
                )
              : api.call("receipt", { dataset: f.get("dataset") || undefined, quality: f.has("quality") || undefined }, id),
          );
      }}
    >
      <fieldset disabled={task.busy || binding.busy} className="stack">
        <Field title={create ? "来源稳定键" : source || submit ? "来源引用" : "提交引用"}>
          <input name="ref" required />
        </Field>
        {source && (
          <Field title="契约修订">
            <input name="contract" required />
          </Field>
        )}
        {source && api.has("manage_source_metadata") &&
          <BindingLinks canDescribe={api.has("describe_revision")} value={links} selected={handoff?.basis} onChange={(value) => {
            binding.clear();
            setLinks(value);
          }} />}
        {create && (
          <label>
            <input type="checkbox" name="trusted" />
            来源具备可信送达编号
          </label>
        )}
        {!create && (source || submit) && (
          <Field title={source ? "预期绑定版本" : "绑定版本"}>
            <input type="number" required name="version" min="1" max={Number.MAX_SAFE_INTEGER} />
          </Field>
        )}
        {!submit && !source && <Field title="对照数据集引用（仅评估变化时填写）">
          <input name="dataset" />
        </Field>}
        {!submit && !source && <label>
          <input type="checkbox" name="quality" /> 按对照数据集规则预检质量
        </label>}
        {submit && (
          <>
            <BatchScope mode={mode} select={api.acceptsBody("submit", "segment") ? setMode : undefined} />
            <Field title="变化声明 · JSON（普通批次留空）">
              <textarea name="change" rows={2} placeholder='{"action":"append","generation":"1"}' />
            </Field>
            <small>局部修改每项填写操作数组，移除每项填写空对象。成员与声明中的引用按位置对应。</small>
            <Field title="成员数组 · JSON">
              <textarea name="members" rows={7} required placeholder="[]" />
            </Field>
            <small>大整数和精确小数请使用十进制字符串。</small>
          </>
        )}
        <button disabled={task.busy || binding.busy} className="primary">
          {tab}
        </button>
      </fieldset>
      {binding.status}
      {task.status}
      {binding.data && (
        <div className="notice">
          绑定版本 {binding.data.bindingRevision}
          <Ref name="来源引用" value={binding.data.source} />
          <Ref name="契约修订" value={binding.data.contractRevision} />
        </div>
      )}
      {b && (
        <div className="notice">
          <strong>
            已收 {b.received} 条 · 有效 {b.validCount} 条 · {coverage[b.coverage]}
          </strong>
          <Ref name="提交引用" value={b.submission} />
            {mode && api.permits("inspect_source_progress") && <button type="button"
              onClick={(e) => inspect(sourceScope(new FormData(e.currentTarget.form!)))}>
              查看分区接收进度
            </button>}
          {b.change && (
            <>
              <p>已接收变化材料。采用情况以目标的选择记录为准。</p>
              {"revision_conflict" in b.change.pending && <p className="warning">源修订存在争议，冲突范围待核。</p>}
              {!!Object.keys(b.change.pending).length && <p>待核事项 {Object.keys(b.change.pending).length} 类</p>}
              {b.change.differences && <p>
                {Object.entries({add:"新增",modify:"修改",exit:"退出",retain:"沿用",pending:"待核"})
                  .map(([effect,label]) => label + " " + b.change!.differences!.filter(d => d.effect === effect).length)
                  .join(" · ")}
              </p>}
              {b.change.quality && <div>
                <strong>质量预检 · {qualityLabels[b.change.quality.verdict]}</strong>
                {b.change.quality.observation && <>
                  <p>沿用 {b.change.quality.inherited} · 重核 {b.change.quality.rechecked}</p>
                  <p>适用总数 {b.change.quality.observation.total ?? "未知"} · 通过 {b.change.quality.observation.passed}
                    {" · 失败 "}{b.change.quality.observation.failed} · 未判 {b.change.quality.observation.unknown}
                    {" · 未检 "}{b.change.quality.observation.unchecked}</p>
                </>}
              </div>}
              <Raw title="变化依据与差异" data={b.change} />
            </>
          )}
          {b.conflicts && (
            <>
              <p>
                缺少 {b.missing ?? "待核"} · 超出 {b.excess ?? "待核"} · 可见冲突{" "}
                {b.conflicts.length} · 可见未知项 {b.unknown?.length}
              </p>
              <Raw data={b} title="查看对账详情" />
            </>
          )}
        </div>
      )}
    </form>
  );
}
function DatasetAction({ api, tab }: Props & { tab: string }) {
  const task = useTask<{
    dataset: string;
    requirement: string;
    content?: string;
    selection?: string;
    adoptedAt?: string;
    judgment?: string;
    approval?: string;
    quality?: Summary;
    coverage: string;
    memberCount: number;
    pendingPositions?: number[];
  }>();
  const balance = useTask<string[]>();
  const [mode, setMode] = useState("new");
  const [inline, setInline] = useState(false);
  const [parts, setParts] = useState([{ submission: "", positions: "" }]);
  const result = task.data;
  const register = tab === "登记数据集";
  const adopt = tab === "采用内容";
  return (
    <form className="stack" onChange={() => {task.clear(); balance.clear();}} onSubmit={(e) => {
      e.preventDefault();
      const form = new FormData(e.currentTarget);
      const value = (key: string) => String(form.get(key) ?? "").trim();
      task.run(async () => {
        const modelRevision = value("model");
        if (register) return api.call("register_dataset", {
          namespace: value("namespace"), stableKey: value("key"), modelRevision,
          partitions: exact(value("partitions")), requirements: exact(value("rules")),
        });
        const requirement = value("requirement");
        if (!adopt) return api.call("manage_dataset", {
          kind: "dataset", action: "replace_requirements", expectedRequirement: requirement,
          requirements: exact(value("rules")),
        }, value("dataset"));
        const input = mode === "migration"
          ? { migration: { content: value("migration"), readers: exact(value("readers")) } }
          : mode === "correction" ? { correction: value("correction") } : mode === "old" ? { content: value("content") } : {
          parts: parts.map(({ submission, positions }, ordinal) => ({
            role: "input", ordinal, submission: submission.trim(),
            positions: positions.trim() ? exact(positions) : null,
          })),
        };
        return api.call(["adopt", "adoptDataset"], { candidate: {
          approval: form.has("inline") ? "inline" : value("approval") || undefined,
          requirement, modelRevision, basis: value("basis"), ...input,
          expectedSelection: value("previous") || null, scopeKey: value("scopeKey") || null,
        } }, { id: value("dataset") });
      });
    }}>
      {register ? (
        <div className="grid">
          <Field title="命名空间"><input required name="namespace" /></Field>
          <Field title="数据集稳定键"><input required name="key" /></Field>
        </div>
      ) : (
        <div className="grid">
          <Field title="数据集引用"><input required name="dataset" /></Field>
          <Field title="当前要求引用"><input required name="requirement" /></Field>
        </div>
      )}
      {(register || adopt) && <Field title={mode === "migration" ? "迁入的已签发模型修订" : "已签发的模型修订"}><input required name="model" /></Field>}
      {register && <Field title="独立分区名称 · 空数组表示整版">
        <input name="partitions" required defaultValue="[]" />
      </Field>}
      {!adopt ? (
        <Field title="完整采用要求 · JSON">
          <textarea name="rules" rows={4} required defaultValue="{}" />
          <small>独立保存可填 <code>{'{"independent":true}'}</code>。填写 retainUntil 可指定保留期限。另存范围须有来源的 copyUntil 许可。</small>
        </Field>
      ) : (
        <>
          <div className="grid">
            <Field title="前次选择 · 首次留空"><input name="previous" required={mode === "migration"} /></Field>
            <Field title="分区名称 · 整版留空"><input name="scopeKey" /></Field>
          </div>
          <Field title="采用依据"><input required name="basis" /></Field>
          <Field title="采用方式">
            <select name="mode" value={mode} onChange={(e) => {setInline(false); setMode(e.target.value);}}>
              <option value="new">按来源顺序组成新版</option>
              <option value="old">切回本集已有内容</option>
              <option value="correction">按变化提交修订</option>
              <option value="migration">迁移当前内容的模型</option>
            </select>
          </Field>
          {mode === "old" && <Field title="独立批准引用 · 按规则填写"><input disabled={inline} name="approval" pattern="[0-9a-fA-F-]{36}" /></Field>}
          {api.has("approve_quality") && <label key={mode}>
            <input type="checkbox" name="inline" checked={inline} onChange={e=>setInline(e.target.checked)} /> 同时以本次采用依据批准质量放行
            <small> · 仅用于要求批准且未引用已有批准的情况</small>
          </label>}
          {mode === "migration" ? <><Field title="迁移前的内容版引用">
            <input required name="migration" />
            <small>先比较旧写方与新读方。只迁移选定范围，保留原内容版和历史交付。</small>
          </Field>
          <Field title="需继续支持的读方 · JSON">
            <textarea name="readers" required rows={2} defaultValue="[]" />
            <small>每项填写 readerRevision 和所需的 operations。省略操作时检查整版读取。</small>
          </Field></> : mode === "correction" ? <Field title="变化提交引用">
            <input required name="correction" />
            <small>按前次选择重新核对差异、权限与质量。整组未通过时保留原选择。</small>
          </Field> : mode === "old" ? <Field title="已有内容版引用"><input required name="content" /></Field> : (
            <>
              {parts.map((part, i) => (
                <div className="grid" key={i}>
                  <Field title={`来源 ${i + 1} · 提交引用`}>
                    <input required value={part.submission} onChange={(e) =>
                      setParts(parts.map((p, n) => n === i ? { ...p, submission: e.target.value } : p))} />
                  </Field>
                  <Field title="位置数组 · 留空取全部有效项">
                    <input placeholder="[0, 1]" value={part.positions} onChange={(e) =>
                      setParts(parts.map((p, n) => n === i ? { ...p, positions: e.target.value } : p))} />
                  </Field>
                </div>
              ))}
              <div className="inline">
                <button type="button" onClick={() => {task.clear(); balance.clear(); setParts([...parts, {submission:"",positions:""}]);}}>添加来源</button>
                {parts.length > 1 && <button type="button" onClick={() => {task.clear(); balance.clear(); setParts(parts.slice(0,-1));}}>移除末段</button>}
                {api.has("receipt") && <button type="button" disabled={balance.busy || parts.some(p => !p.submission.trim())}
                  onClick={() => balance.run(async () => {
                    const refs = [...new Set(parts.map(p => p.submission.trim()))];
                    return Promise.all(refs.map(async ref => {
                      const batch = await api.call<Batch>("receipt", {}, ref);
                      const ranges = parts.filter(p => p.submission.trim() === ref).map(p => p.positions.trim());
                      const selected = new Set<number>();
                      for (const range of ranges.filter(Boolean)) {
                        const indices = exact(range);
                        if (!Array.isArray(indices) || indices.some(i => !Number.isInteger(i) || i < 0 || i >= batch.received))
                          throw new Error("请填写实收范围内的位置数组");
                        indices.forEach(i => selected.add(i));
                      }
                      const count = ranges.includes("") ? batch.validCount : selected.size;
                      return ref.slice(0, 8) + " · 实收 " + batch.received + " · 有效 " + batch.validCount +
                        " · 拟取 " + count + " · 实收差额 " + (batch.received - count);
                    }));
                  })}>预览实收差额</button>}
              </div>
              {balance.status}
              {balance.data && <div className="notice">
                <small>按提交内位置去重，指定位置是否可用以采用核验为准。</small>
                {balance.data.map((line,i) => <p key={i}>{line}</p>)}
              </div>}
            </>
          )}
        </>
      )}
      <button className="primary" disabled={task.busy}>{tab}</button>
      {task.status}
      {result && <div className="notice">
        <strong>{result.content ? `已采用 ${result.memberCount} 项 · ${coverage[result.coverage]}` : "数据集要求已登记"}</strong>
        <Ref name="数据集引用" value={result.dataset} />
        <Ref name="要求引用" value={result.requirement} />
        {result.content && <Ref name="内容版引用" value={result.content} />}
        {!!result.pendingPositions?.length && <p>本次未采用的来件位置（从零起） · {result.pendingPositions.join("、")}</p>}
        {result.adoptedAt && <p>采用时间 · {result.adoptedAt}</p>}
        {result.selection && <Ref name="选择引用" value={result.selection} />}
        {result.quality && <>
          <strong>采用判断 · 用途 {result.quality.purpose} · 达到当时要求</strong>
          <Counts value={result.quality} />
        </>}
        {result.judgment && <Ref name="质量判断引用" value={result.judgment} />}
        {result.approval && <Ref name="实际批准引用" value={result.approval} />}
        {result.selection && <QualityTrail api={api} start={{kind:"selection",ref:result.selection}} />}
      </div>}
    </form>
  );
}

export function Intake({ api }: Props) {
  const choices = [
    ...(api.has("register") || api.has("revise") ? ["定义编辑"] : []),
    ...(["describe_revision", "issue", "compare", "retire"].some(api.has) ? ["修订与签发"] : []),
    ...Object.entries({
      register_source: "来源登记",
      rebind: "换绑来源",
      submit: "提交批次",
      receipt: "批次对账",
      register_dataset: "登记数据集",
      manage_dataset: "更新要求",
      adopt: "采用内容",
    })
      .filter(([k]) => api.has(k))
      .map(([, v]) => v),
    ...(["assess_quality","approve_quality"].some(api.has) ? ["质量决定"] : []),
    ...(api.has("manage_source_metadata") ? ["外部结构"] : []),
    ...(api.permits("inspect_source_progress") ? ["接收进度"] : []),
  ];
  const [tab, select] = useState(choices[0]);
  const [source, set] = useState<Revision>();
  const [handoff, send] = useState<Handoff>();
  const [progress, setProgress] = useState<SourceScope>();
  if (!tab) return <Empty>当前范围没有开放模型或接入操作。</Empty>;
  return (
    <section className="panel">
      <Tabs
        choices={choices}
        active={tab}
        select={(t) => {
          if (t === tab) return;
          set(undefined);
          send(undefined);
          setProgress(undefined);
          select(t);
        }}
      />
      {tab === "接收进度" ? <SourceProgress api={api} initial={progress} /> : tab === "外部结构" ? (
        <Observations api={api} start={(next, basis, fields = []) => {
          send({basis, link:{observationRef:basis.observationRef, fields}});
          select(next);
        }} />
      ) : tab === "质量决定" ? <DecideQuality api={api} /> : tab === "定义编辑" ? (
        <Editor source={source} api={api} basis={handoff?.basis} />
      ) : tab === "修订与签发" ? (
        <Review
          api={api}
          edit={(r) => {
            set(r);
            select("定义编辑");
          }}
        />
      ) : ["登记数据集", "更新要求", "采用内容"].includes(tab) ? (
        <DatasetAction key={tab} api={api} tab={tab} />
      ) : (
        <IntakeAction key={tab} api={api} tab={tab} handoff={handoff}
          inspect={(scope) => { setProgress(scope); select("接收进度"); }} />
      )}
    </section>
  );
}
