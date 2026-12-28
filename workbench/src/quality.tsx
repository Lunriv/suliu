import { useState } from "react";
import type { Client } from "./api";
import { Field, Ref, useTask } from "./ui";

export const qualityLabels: Record<string, string> = {
  passed: "达到当时要求", quality_failed: "未达到阈值", rule_inapplicable: "用途或有效期不适用",
  insufficient_evidence: "证据不足", control_count_mismatch: "数量不符", empty_not_allowed: "不允许空集",
  no_applicable_members: "无适用成员", not_required: "未设置质量要求",
};

export type Summary = {
  purpose: string;
  observation: {
    total: number | null; passed: number; failed: number; unknown: number;
    unchecked: number; excluded: number; undetermined: number;
  };
  rates: { checked: number; decidable: number; lower: number; upper: number } | null;
  inherited: number | null; rechecked: number | null; evidenceUntil: string | null;
};

const percent = new Intl.NumberFormat("zh-CN", {style:"percent", maximumFractionDigits: 4});
export function Counts({value}: {value: Summary}) {
  const {observation: o, rates, inherited, rechecked, evidenceUntil} = value;
  return <div className="quality-counts">
    <dl>{Object.entries({"适用总数":o.total, "通过":o.passed, "失败":o.failed,
      "未判":o.unknown, "未检":o.unchecked}).map(([key,n]) =>
        <div key={key}><dt>{key}</dt><dd>{n ?? "未知"}</dd></div>)}</dl>
    <p>按出现次数计 · 沿用 {inherited ?? "待核"} · 重核 {rechecked ?? "待核"} · 已排除 {o.excluded} · 资格待定 {o.undetermined}</p>
    {rates && <p>检查覆盖 {percent.format(rates.checked)} · 可判覆盖 {percent.format(rates.decidable)} ·
      总体通过率范围 {percent.format(rates.lower)} 至 {percent.format(rates.upper)}</p>}
    {evidenceUntil && <p>证据有效期至 {evidenceUntil}</p>}
  </div>;
}

type Item = {
  judgment: string; kind: "assessment"|"approval"; stage: "publication"|"adoption"; purpose: string;
  assessedAt: string; decision: string; requirement: string; ruleDecision: string; grant: string;
  actor: string; subject: string; selection?: string; adoptedAt?: string; assessment?: string;
  approval?: string; prior?: string; evidence?: string; verdict?: string; quality?: Summary;
  minimumPercent?: number; expected?: number; acceptLowerBound?: boolean; allowEmpty?: boolean; requireApproval?: boolean;
};
type Page = {
  content: string; dataset: string; scopeKey?: string; modelRevision: string;
  visibility: "summary"|"references"; submissions: string[]; sourcesTruncated: boolean;
  items: Item[]; nextAfter?: string;
};
const starts = {judgment:"判断或批准", selection:"采用选择", content:"内容版"};
type Kind = keyof typeof starts;
type Anchor = {kind: Kind; ref: string; purpose?: string; after?: string};

export function QualityTrail({api, start}: {api: Client; start?: Anchor}) {
  const task = useTask<Page>();
  const [path,setPath] = useState<Anchor[]>([]);
  const current = path[path.length-1];
  const page = task.data;
  if (!api.has("trace")) return null;
  function open(steps: Anchor[]) {
    setPath(steps);
    const {kind,ref,purpose,after} = steps[steps.length-1];
    task.run(() => api.call("trace", {start:{target:{kind,ref},scope:{purpose}},direction:"backward",
      granularity:"quality", limit:6, after}));
  }
  const link = (title: string, ref?: string) => ref && <button type="button" disabled={task.busy}
    onClick={()=>open([...path,{kind:"judgment",ref}])}>{title}</button>;
  return <div className="stack quality-trail">
    {start ? <button type="button" disabled={task.busy} onClick={()=>open([start])}>
      {start.kind==="content" ? "核查版本质量" : start.kind==="selection" ? "核查采用依据" : "追溯质量依据"}
    </button> : <form className="stack" onChange={()=>{setPath([]); task.clear();}} onSubmit={e=>{
      e.preventDefault();
      const f = new FormData(e.currentTarget);
      open([{kind:f.get("kind") as Kind, ref:String(f.get("ref")).trim(),purpose:String(f.get("purpose")).trim() || undefined}]);
    }}>
      <div className="grid">
        <Field title="核查起点"><select name="kind">{Object.entries(starts).map(([k,v])=>
          <option value={k} key={k}>{v}</option>)}</select></Field>
        <Field title="历史用途 · 留空查全部获准用途"><input name="purpose" /></Field>
      </div>
      <Field title="起点引用"><input name="ref" required /></Field>
      <button className="primary" disabled={task.busy}>核查质量依据</button>
    </form>}
    {path.length>1 && <button type="button" onClick={()=>open(path.slice(0,-1))}>返回上一步</button>}
    {task.status}
    {page && current && <>
      <div>
        <h3>历史依据 · {starts[current.kind]}{page.scopeKey && " · 分区 "+page.scopeKey}</h3>
        <small>按当时要求查证，不代表当前仍可使用。</small>
        <Ref name="内容版" value={page.content} />
        <details><summary>查看内容来源</summary>
          <Ref name="数据集" value={page.dataset} /><Ref name="模型修订" value={page.modelRevision} />
          {page.submissions.map(s=><Ref key={s} name="组成提交" value={s} />)}
          {page.sourcesTruncated && <p>仅展示部分组成提交。</p>}
        </details>
      </div>
      {page.visibility==="references" && <p className="muted">当前仅可核查关系，未获准查看质量统计和判定结果。</p>}
      {!page.items.length && <p>该范围没有匹配的质量判断。</p>}
      {page.items.map(item=><div className="notice" key={item.judgment}>
        <div className="row">
          <strong>{item.stage==="publication" ? "发布" : "采用"}阶段 · {item.kind==="approval" ? "正式批准" : item.selection ? "实际采用" : "独立判断"} · 用途 {item.purpose}</strong>
          {item.verdict && item.kind==="assessment" && <strong>{qualityLabels[item.verdict]}</strong>}
        </div>
        <small>{item.assessedAt} · 主体 {item.subject}{item.actor!==item.subject && " · 经办 "+item.actor}</small>
        {item.quality && <>
          <Counts value={item.quality} />
          <p>最低要求 {item.minimumPercent}% · {item.acceptLowerBound ? "接受已证下界" : "须完整判定"} ·
            {item.allowEmpty ? "允许空集" : "不接受空集"}{item.expected!=null && " · 控制数 "+item.expected}</p>
          {item.requireApproval && item.verdict==="passed" && <p>{item.approval ? "本次采用已核对批准" : "规则另需批准，判断本身不代表放行"}</p>}
        </>}
        <Ref name={item.kind==="approval" ? "批准引用" : "判断引用"} value={item.judgment} />
        {item.selection && <Ref name="采用选择" value={item.selection} />}
        <details><summary>查看规则与授权依据</summary>
          <Ref name="要求版本" value={item.requirement} /><Ref name="规则签发" value={item.ruleDecision} />
          <Ref name="授权决定" value={item.decision} /><Ref name="当时许可" value={item.grant} />
          {item.adoptedAt && <p>实际采用时间 · {item.adoptedAt}</p>}
        </details>
        <div className="quality-links">
          {link("查看实际批准",item.approval)}
          {link("查看批准所据判断",item.assessment)}
          {item.prior!==item.evidence && link("查看沿用的前次判断",item.prior)}
          {item.evidence!==item.judgment && link("查看原始观察",item.evidence)}
          {current.kind!=="content" && <button type="button" onClick={()=>open([...path,{kind:"content",ref:page.content}])}>比较本版各次判断</button>}
        </div>
      </div>)}
      {page.nextAfter && <button type="button" onClick={()=>open([...path,{...current,after:page.nextAfter}])}>下一页判断</button>}
    </>}
  </div>;
}

export function DecideQuality({api}: {api: Client}) {
  const task=useTask<Summary & {judgment:string; verdict:string; approvalRequired:boolean; evidence:string}>();
  const [approve,setApprove]=useState(!api.has("assess_quality"));
  const result=task.data;
  return <div className="stack">
    <form className="stack" onChange={task.clear} onSubmit={e=>{
      e.preventDefault();
      const f=new FormData(e.currentTarget);
      const action=approve?"approve_quality":"assess_quality";
      task.run(()=>api.call(action,{judgment:{action,content:f.get("content"),requirement:f.get("requirement"),
        stage:f.get("stage"),...(approve?{prior:f.get("prior"),basis:f.get("basis")}:{})}}));
    }}>
      <div className="grid">
        <Field title="操作"><select value={approve?"approve":"assess"} onChange={e=>setApprove(e.target.value==="approve")}>
          {api.has("assess_quality") && <option value="assess">独立重核</option>}
          {api.has("approve_quality") && <option value="approve">正式批准</option>}
        </select></Field>
        <Field title="适用阶段"><select name="stage"><option value="adoption">采用</option><option value="publication">发布</option></select></Field>
      </div>
      <Field title="固定内容版引用"><input required name="content" /></Field>
      <Field title="当前要求引用"><input required name="requirement" /></Field>
      {approve && <><Field title="已通过的判断引用"><input required name="prior" /></Field>
        <Field title="批准依据"><input required name="basis" /></Field></>}
      <small>按当前登录用途记录正式决定。此操作不会切换内容版或开始供应。</small>
      <button className="primary" disabled={task.busy}>{approve?"确认批准":"提交重核"}</button>
    </form>
    {task.status}
    {result && <div className="notice">
      <strong>用途 {result.purpose} · {approve?"已批准":qualityLabels[result.verdict]}{result.approvalRequired && " · 仍需批准"}</strong>
      <Counts value={result} />
      <Ref name={approve?"批准引用":"判断引用"} value={result.judgment} />
      <Ref name="观察依据" value={result.evidence} />
      <QualityTrail api={api} start={{kind:"judgment",ref:result.judgment}} />
    </div>}
  </div>;
}
