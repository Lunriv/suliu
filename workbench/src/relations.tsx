import { Fragment, useState } from "react";
import type { Client } from "./api";
import { Choice } from "./controls";
import { Box, Operation, PickOne, Values, type Inputs } from "./forms";
import { Field, Raw, Ref, useTask } from "./ui";

type Endpoint = { domain: string; role: string; grain: string; identity: string; revision: string };
export type RelationPage = {
  mapping: string;
  bindings: Endpoint[];
  direction: string;
  scopeKey: string | null;
  purposes: string[];
  validFrom: string;
  validUntil: string | null;
  retirements: { decision: string; effective: boolean; action: string; appliesTo: string; effectiveAt: string }[];
  items: {
    decision: string; admitted: boolean; direction: string | null; mappingStatus: string;
    purpose: string; subject: string; validAt: string; decidedAt: string; scopeKey: string | null;
    identityDecision: string | null; identityReplaced: boolean; requirements: string[];
    inputs: { role: string; domain: string; grant: string; closedAt: string | null }[];
  }[];
  admitted: number;
  matched: number;
  nextAfter: string | null;
  withdrawalRef?: string;
};
type Identity = {
  status: string;
  record: { decision: string; previous: string | null; basis: string; validFrom: string; validUntil: string | null; knownAt: string } | null;
};

const labels: Record<string,string> = {
  occurrence:"一次出现", source_object:"来源对象", entity:"现实实体",
  same:"已确认同一实体", different:"已确认不同实体", pending:"待核", released:"关系已解除", unknown:"证据不足",
  resolved:"映射适用", conflict:"映射冲突", ambiguous:"映射有歧义",
  forward:"正向", reverse:"反向", both:"双向", direction:"方向不适用",
  identity_link:"实体确认", source_identity:"来源身份", cardinality_check:"实际基数核验",
  grain_alignment:"粒度对齐", conversion_check:"转换核验", contribution_rule:"贡献规则",
  field_correspondence:"字段对应", join_operator:"关联计算能力",
  validity:"不在有效期", purpose:"用途不符", scope:"范围不符", endpoint:"端点不符", grain:"粒度不符",
  binding:"新增绑定", adoption:"新增采用", all:"新增绑定与采用",
};
const label = (key:string) => labels[key] ?? key;
const period = (start:string,end:string|null) => `[${start}, ${end || "无截止"})`;

export function Relations({page}: {page:RelationPage}) {
  const [a,b] = page.bindings;
  return <>
    <div className="notice">
      <strong>{a.domain} · {a.role} {page.direction==="both" ? "↔" : "→"} {b.domain} · {b.role}（{label(page.direction)}）</strong>
      <Ref name="映射修订" value={page.mapping} />
      {page.bindings.map(e=><Ref key={e.role} name={e.role+" · "+e.grain+" · "+label(e.identity)} value={e.revision} />)}
      <p>适用范围 {page.scopeKey ?? "未限定"} · 用途 {page.purposes.join("、")}</p>
      <p>有效期 {period(page.validFrom,page.validUntil)}</p>
      {page.retirements.map(r=><p key={r.decision}>
        {r.effective?"已":"计划"}{r.action==="retire"?"退役":"停止"+label(r.appliesTo)} · {r.effectiveAt}
      </p>)}
      {page.withdrawalRef && <Raw title="组合禁令与清查范围" data={page}/>}
    </div>
    <h3>历史准入 {page.admitted} 笔 · 未决 {page.matched-page.admitted} 笔</h3>
    <small>这里只显示当时的准入判断。实际关联请前往「清洗与转换」，再次使用时会重新核准。交付情况请查「血缘追溯」。</small>
    {page.items.map(item=><div className="notice" key={item.decision}>
      <strong>{item.admitted?"当时准入":"当时未决"} · {label(item.mappingStatus)} · {item.direction?label(item.direction):"方向未定"}</strong>
      <p>{item.subject} · {item.purpose} · 范围 {item.scopeKey ?? "未限定"} · 有效时点 {item.validAt}</p>
      <p>尚缺 {item.requirements.map(label).join("、")}</p>
      {item.identityDecision && <Ref name={item.identityReplaced?"原身份决定已被接替":"原身份决定"} value={item.identityDecision}/>}
      {item.inputs.map(e=><Ref key={e.role} name={e.domain+" · "+e.role+(e.closedAt?" 原许可已关闭":" 原许可")} value={e.grant}/>)}
      <Raw title="两端输入与原准入依据" data={item}/>
    </div>)}
  </>;
}

function IdentityFields() {
  return <>
    {["left", "right"].map((side, i) => <div key={side} className="grid">
      <Box name={side + "Domain"} title={i ? "右端域" : "左端域"} />
      <Box name={side + "Submission"} title="原始提交引用" />
      <Box name={side + "Position"} title="原提交位置（从 0 开始）" min={0} />
    </div>)}
    <Box name="scopeKey" title="身份范围" />
  </>;
}

function pair(f: Inputs) {
  const end = (side: string) => ({
    domain: f.text(side + "Domain"), submission: f.text(side + "Submission"), position: f.int(side + "Position"),
  });
  return { left: end("left"), right: end("right"), scopeKey: f.text("scopeKey") };
}

function IdentityReport({ result }: { result: Identity }) {
  const record = result.record;
  return <div className="notice">
    <strong>{label(result.status)}</strong>
    {record && <>
      <Ref name="身份决定" value={record.decision} />
      {record.previous && <Ref name="前次决定" value={record.previous} />}
      <p>依据 {record.basis} · 获知时间 {record.knownAt}</p>
      <p>有效期 {period(record.validFrom, record.validUntil)}</p>
    </>}
  </div>;
}

const decisions = { propose: "提请核实", confirm: "确认关系", release: "解除关系" };
export function IdentityEditor({ api }: { api: Client }) {
  const [mode, setMode] = useState<keyof typeof decisions>("propose");
  return <Operation<Identity> api={api} once button={decisions[mode]} danger={mode === "release"}
    request={(f) => ({
      action: ["resolve_identity", "resolveIdentity"],
      args: { pair: pair(f), decision: {
        action: mode, basis: f.text("basis"), previous: f.maybe("previous") ?? null,
        validFrom: f.text("validFrom"), validUntil: f.maybe("validUntil"),
        relation: mode === "release" ? undefined : f.text("relation"),
      } },
    })}
    result={(result) => <IdentityReport result={result} />}>
    <Choice title="身份操作" value={mode} options={decisions} onChange={setMode} />
    <IdentityFields />
    <div className="grid">
      <Box name="validFrom" title="有效起点" placeholder="带时区" />
      <Box name="validUntil" title="有效截止" placeholder="留空为无截止" optional />
      <Box name="previous" title="前次身份决定" placeholder="首次留空" optional={mode !== "release"} />
      {mode !== "release" && <PickOne name="relation" title="身份结论" options={{ same: "同一实体", different: "不同实体" }} />}
      <Box name="basis" title="身份依据" />
    </div>
    <small>两端以原提交和位置定位。组合使用仍须另行获得许可。</small>
    {mode !== "propose" && <label><input type="checkbox" required />已核对身份决定和有效范围</label>}
  </Operation>;
}

export function RelationTrail({api}: {api:Client}) {
  const [identity, setIdentity] = useState(false);
  const history = useTask<RelationPage>(), link = useTask<Identity>();
  const clear = () => { history.clear(); link.clear(); };
  const [request,save] = useState<object>({});
  function fetchPage(start:object,after?:string) {
    history.run(()=>api.call("trace",{...start,after}));
  }
  function submit(form:HTMLFormElement) {
    const f = new FormData(form);
    if (identity) {
      link.run(()=>api.call("trace",{granularity:"identity",direction:"backward",validAt:f.get("validAt"),knownAt:f.get("knownAt")||undefined,
        start:pair(Values(form))}));
      return;
    }
    const args={granularity:"relation",direction:"forward",start:{target:{kind:"mapping",ref:f.get("mapping")}},
      grant:f.get("grant")||undefined,identityDecision:f.get("identityDecision")||undefined};
    save(args);
    fetchPage(args);
  }
  const result=link.data, page=history.data;
  return <div className="stack">
    <form className="stack" onChange={clear} onSubmit={e=>{e.preventDefault();submit(e.currentTarget);}}>
      <Field title="核查对象">
        <select value={identity?"identity":"mapping"} onChange={e=>setIdentity(e.target.value==="identity")}>
          <option value="mapping">映射与组合准入</option><option value="identity">实体关系</option>
        </select>
      </Field>
      {identity ? <Fragment key="identity">
        <IdentityFields />
        <div className="grid">
          <Field title="有效时点"><input name="validAt" required placeholder="带时区"/></Field>
          <Field title="获知截止"><input name="knownAt" placeholder="留空查当前认知"/></Field>
        </div>
      </Fragment> : <Fragment key="mapping">
        <Field title="映射修订引用"><input name="mapping" required/></Field>
        <div className="grid">
          <Field title="限定原组合许可"><input name="grant" placeholder="可选"/></Field>
          <Field title="限定原身份决定"><input name="identityDecision" placeholder="可选"/></Field>
        </div>
      </Fragment>}
      <button disabled={link.busy||history.busy}>{identity?"核查实体关系":"核查组合依据"}</button>
    </form>
    {link.status}{history.status}
    {result && <IdentityReport result={result} />}
    {page && <Relations page={page}/>}
    {page?.nextAfter && <button onClick={()=>fetchPage(request,page.nextAfter!)}>下一页</button>}
  </div>;
}
