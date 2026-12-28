import { CopyTrail, ExternalCheck } from "./lifetime";
import { IdentityEditor, RelationTrail, Relations, type RelationPage } from "./relations";
import { QualityTrail } from "./quality";
import { DatasetChanges } from "./changes";
import type { ProfileLink } from "./profile";
import { exportLineage, LineageExport } from "./lineage-export";
import { PathInput } from "./controls";
import { levels } from "./terms";
import { ActualSource, CombinationRecords, Productions, type ActualInput, type CombinationUse, type ProductionPage } from "./production";
import { useState } from "react";
import { ArrowRight } from "lucide-react";
import { type Client, type Path, type Result, type TimeBasis, pathName, coverage } from "./api";
import { Empty, Field, Raw, Ref, Tabs, useTask } from "./ui";

type Offered = {
  key: string; members?: number | null; coverage: string; truncated: boolean;
  fields?: Path[]; disclosureDecision?: string; combinations?: string[]; combinationUses?: CombinationUse[];
};
type Proof = {
  deliveryRef: string;
  provided?: Offered[];
  processedOutputs?: Offered[];
  processingInputs?: (ActualInput & {
    inherited: boolean;
    dependencies: { path: Path; reasons: { operation: string }[] }[];
    outputs: { key: string; disclosureDecision: string }[];
  })[];
  searchHits?: {
    rank: number; unit: number; record: number; start?: number; end?: number;
    origins: { position: number; paths: Path[]; submission?: string; content?: string; producer?: string }[];
  }[];
  feedback?: { commitment: string; verified: string[]; missing: string[] };
  supplySelection?:string; release?:string;
  stoppedAt?:string; stopDecision?:string; allowPrepared?:boolean;
  ports?: {role:string;ordinal:number;port:string;members:number}[];
  supplyInputs?: {role:string;ordinal:number;port:string;content:string;mapping?:string;carriers:string[]}[];
  recipient: string;
  purpose: string;
  observation: string;
  file?: { volumeCount:number; confirmed:number[]; missing:number[]; pending:number[]; continuousMembers:number };
  evidence: string | null;
  providedMembers: number | null;
  authorizedMembers: number | null;
  missing: string[];
  pending?: string;
  verification?:string; material?:string; observedAt?:string; outstanding?:string; outcome?:string;
  contents?: Result["contents"] | string[];
  contributions?: { inputRole?:string;inputOrdinal:number; submission: string; membership?: "remove" | "replace"; previousContent?: string; correction?: string; timeBasis?: TimeBasis; ordinal: number; slicePositions?: number[]; logical?: number[]; positions?: number[] }[];
  dependencies?: { path: string[]; reasons: { operation: string }[] }[];
};
type Page = {
  sourceFact?: { submission: string; revision: string; position: number; knownFrom: string; knownUntil?: string; validFrom: string; validUntil?: string } | null;
  items: Proof[];
  matched: number;
  recipients: number;
  inputs: number;
  contributions: number;
  provided: number;
  notSent: number;
  unconfirmed: number;
  cutoff: string;
  nextAfter?: string;
  pendingExternal?: number;
  blockedScope?: object;
  unresolved?: string[];
};
type Order = {
  withdrawalRef: string;
  decisionRef: string;
  effectiveAt: string;
  blockedScope: object;
  unresolved: string[];
};
type Props = { api: Client; initial: string };

const gaps: Record<string, string> = {
  external_receipt:"对方签收", volumes:"尚未证实的卷", transmission_confirmation:"发送确认",
  transmission_extent:"实际发送范围", output_positions:"输出位置", repeatable_prefix:"可重复的结果顺序",
};
const dependencyNames: Record<string, string> = {
  processing: "参与计算", filter: "筛选", internal_filter: "内部筛选", distinct: "消重",
  projection: "投影", expression: "表达式",
};
const stages: Record<string, string> = {
  not_started: "未开始",
  headers_only: "仅发头",
  body_unknown: "正文中断",
  unconfirmed: "发送未确认",
  in_flight_or_unconfirmed: "在途或确认待核",
};
function Evidence({ row, api }: { row: Proof; api: Client }) {
  const verified = row.feedback?.verified ?? [];
  const unknownMember = row.missing.includes("member_correspondence");
  const otherGaps = row.missing.filter(key => key !== "member_correspondence");
  const complete = row.evidence === "L0" && row.observation === "complete" && !unknownMember;
  return (
    <div className="notice">
      <strong>
        {verified.includes("L1") ? "平台已发 · 对方已签收" : row.evidence === "L0"
          ? row.observation==="partial" || unknownMember ? "平台部分已发 · 对方签收未知" : "平台已发 · 对方签收未知"
          : (stages[row.observation] ?? "发送范围待核")}
      </strong>
      <Ref name="交付引用" value={row.deliveryRef} />
      {row.feedback && <p>回传约定 · {levels[row.feedback.commitment]}　
        已核 · {verified.map((s) => levels[s] ?? s).join("、") || "暂无"}
        {!!row.feedback.missing.length && "　待核 · " + row.feedback.missing.map((s) => levels[s] ?? s).join("、")}</p>}
      {(row.processedOutputs ?? row.provided)?.map((out) => <div key={out.key} className="input-trail">
        <strong>交付输出 · {out.key}</strong>
        <p>{out.members == null ? "总量未提供" : (complete ? "已证实发 " : "获准 ") + out.members + " 项"} · {coverage[out.coverage] ?? out.coverage}
          {out.truncated && " · 已截断"}</p>
        {!!out.fields?.length && <p>提供字段 · {out.fields.map(pathName).join("、")}</p>}
        {out.disclosureDecision && <Ref name="披露决定" value={out.disclosureDecision} />}
        <CombinationRecords refs={out.combinations} uses={out.combinationUses} />
      </div>)}
      {row.processingInputs?.map((input, i) => <div key={i} className="input-trail">
        <ActualSource input={input} />
        {input.inherited && <p>上游影响经此输入传递。</p>}
        <p>作用于 · {input.outputs.map((out) => out.key).join("、")}</p>
        {input.dependencies.map((d, j) => <p key={j}>
          {pathName(d.path)} · {d.reasons.map((r) => dependencyNames[r.operation] ?? r.operation).join(" / ")}
        </p>)}
      </div>)}
      {!!row.searchHits?.length && <details>
        <summary>检索命中来源 · {row.searchHits.length} 项</summary>
        {row.searchHits.map((hit) => <div className="input-trail" key={hit.rank}>
          <strong>名次 {hit.rank} · 单元 {hit.unit} · 记录 {hit.record}</strong>
          {hit.start != null && hit.end != null && <p>字符区间 [{hit.start}, {hit.end})</p>}
          {hit.origins.map((origin, i) => <div key={i}>
            {origin.submission && <Ref name="原提交" value={origin.submission} />}
            {origin.content && <Ref name="原内容版" value={origin.content} />}
            {origin.producer && <Ref name="生产记录" value={origin.producer} />}
            <p>原位置 {origin.position} · {origin.paths.map(pathName).join("、")}</p>
          </div>)}
        </div>)}
      </details>}
      {unknownMember && <p>部分卷已发，所查成员与这些卷的对应关系待核。</p>}
      {row.file && !unknownMember && <p>已证 {row.file.confirmed.length} / {row.file.volumeCount} 卷 · 从头连续 {row.file.continuousMembers} 条
        {!!row.file.missing.length && " · 缺卷号 "+row.file.missing.join("、")}</p>}
      {row.file && !!row.file.pending.length && <p>发送待核卷号 {row.file.pending.join("、")}</p>}
      <p>
        接收端 {row.recipient} · 用途 {row.purpose} ·{" "}
        {row.authorizedMembers == null ? "获准条数待核" : `获准 ${row.authorizedMembers} 条`} ·{" "}
        {row.providedMembers == null ? "实发条数待核" :
          unknownMember ? `已证实发 ${row.providedMembers} 条` : `实发 ${row.providedMembers}`}
      </p>
      {row.supplySelection && <Ref name="交接时供应选择" value={row.supplySelection}/>}
      {row.release && <Ref name="发布清单" value={row.release}/>}
      {row.stopDecision && <><Ref name="停供决定" value={row.stopDecision}/><p>{row.stoppedAt} · {row.allowPrepared?"允许已登记交接按权限完成":"在可中止处停止"}</p></>}
      {row.ports?.map((p,i)=><p key={i}>{p.port} · {p.role} / {p.ordinal} · 获准 {p.members} 条</p>)}
      {row.supplyInputs?.map((p,i)=><div key={i}>
        <Ref name={p.port+" · "+p.role+" / "+p.ordinal+" · 内容版"} value={p.content}/>
        {p.mapping && <Ref name="映射修订" value={p.mapping}/>}
        {p.carriers.map(c=><Ref key={c} name="实际载体" value={c}/>)}
      </div>)}
      {row.contents?.map((c,i) => typeof c === "string" ? <Ref key={i} name="原交接内容版" value={c} /> : <div key={i}>
        <Ref name="原交接内容版" value={c.content} />
        {c.selection && <Ref name="原采用选择" value={c.selection} />}
        <QualityTrail api={api} start={c.selection ? {kind:"selection",ref:c.selection} : {kind:"content",ref:c.content}} />
        {c.timeBasis && <p>有效时点 {c.timeBasis.validAt || "整版"} · 采用时间 {c.timeBasis.adoptedAt}</p>}
      </div>)}
      {row.dependencies?.map((d) => (
        <p key={JSON.stringify(d.path)}>
          {pathName(d.path)} · {d.reasons.map((r) => dependencyNames[r.operation] ?? r.operation).join(" / ")}
        </p>
      ))}
      {row.contributions?.map((part, i) => <div key={i}>
        {part.inputRole && <strong>{part.inputRole} / {part.inputOrdinal}</strong>}
        <Ref name={part.membership === "remove" ? "显式移除依据" : part.membership === "replace" ? "完整替换依据" : "组成 " + (part.ordinal + 1) + " · 提交"} value={part.submission} />
        {part.previousContent && <Ref name="接替前版" value={part.previousContent} />}
        {part.correction && <Ref name="修订提交" value={part.correction} />}
        {part.timeBasis && <Ref name="查询选定版" value={part.timeBasis.content} />}
        {part.membership ? !!part.positions?.length && <p>移除来件位置 {part.positions.join("、")}</p> :
          part.logical && <p>{part.slicePositions && <>查询位置 {part.slicePositions.join("、")} ← </>}版内位置 {part.logical.join("、")} ← 来源位置 {part.positions?.join("、")}</p>}
      </div>)}
      {otherGaps.length > 0 && <p>证据缺口 · {otherGaps.map(key=>gaps[key]??key).join(" / ")}</p>}
      {row.verification && <>
        <Ref name="外部核验决定" value={row.verification}/>
        <p>{row.observedAt} · 依据 {row.material} · {row.outcome==="erased"?"已删除":row.outcome==="isolated"?"已隔离":row.outcome==="notified"?"仅通知":"部分完成"}</p>
        {row.outstanding && <p>未决范围 {row.outstanding}</p>}
      </>}
      {row.pending && (
        <p>{row.pending === "external_disposition" ? "外部处置未证" : "传输范围待核"}</p>
      )}
      <Raw title="依据与缺口" data={row} />
      {api.permits(exportLineage) && api.has("trace") && api.has("verify_delivery") &&
        <LineageExport api={api} deliveryRef={row.deliveryRef} key={row.deliveryRef} />}
    </div>
  );
}
function scopePath(path: Path) {
  if (path.length !== 1 || !path[0].trimStart().startsWith("[")) return path;
  try {
    const parts = JSON.parse(path[0]);
    if (Array.isArray(parts) && parts.every((part) => typeof part === "string")) return parts as Path;
  } catch {
    // 完整路径未填完时，不能把空数组或无效路径解释为撤回整个对象。
  }
  return [];
}

export function TraceLookup({ api, kind, initial }: Props & { kind: string }) {
  return <Lookup api={api} tab="血缘追溯" initial={initial} startKind={kind} />;
}

function Lookup({ api, initial, tab, startKind }: Props & { tab: string; startKind?: string }) {
  const verify = tab === "交付查证",
    trace = tab === "血缘追溯",
    stop = tab === "发起撤回";
  const [kind, set] = useState(startKind ?? (trace ? "delivery" : "submission"));
  const [ref, setRef] = useState(verify || trace ? initial : "");
  const history = useTask<Page | RelationPage | ProductionPage>(),
    proof = useTask<Proof>(),
    order = useTask<Order>();
  const [request, save] = useState<object>({});
  const [detail, setDetail] = useState("member");
  const [path, setPath] = useState<Path>([]);
  const [confirmed, confirm] = useState(false);
  const [limit, setLimit] = useState("");
  const mapping = kind === "mapping";
  const supply = kind === "supply_selection" || kind === "release";
  const definition = kind === "calculation" || kind === "computation";
  const production = trace && (detail === "production" || detail === "upstream");
  const back = kind === "delivery" || (production && detail === "upstream");
  const fields = !back && !mapping && !supply && !definition;
  const keys = fields && (path.length > 1 || path[0]) ? scopePath(path) : undefined;
  const incomplete = !!keys && (!keys.length || keys.some((part) => !part));
  function clear() {
    history.clear();
    proof.clear();
    order.clear();
  }
  const page = history.data;
  function fetchPage(start: object, after?: string) {
    history.run(() =>
      trace
        ? api.call("trace", {
            ...start,
            direction: back ? "backward" : "forward",
            granularity: mapping ? "supply" : production ? "production" : detail,
            limit: limit ? Number(limit) : undefined,
            after,
          })
        : api.call("read_withdrawal", { after, limit: limit ? Number(limit) : undefined }, ref),
    );
  }
  function submit(f: FormData) {
    if (verify) {
      proof.run(() => api.call("verify_delivery", {}, ref));
      return;
    }
    if (!trace && !stop) {
      fetchPage({});
      return;
    }
    if (incomplete || (stop && !confirmed)) return;
    const start = {
      target: { kind, ref, binding: f.get("binding") ? Number(f.get("binding")) : null },
      scope: back ? {} : {
        path: keys,
        position: f.get("position") ? Number(f.get("position")) : null,
        subject: f.get("subject") || null,
        purpose: f.get("purpose") || null,
      },
    };
    if (trace) {
      const args = { start, validAt: f.get("validAt") || undefined, knownAt: f.get("knownAt") || undefined };
      save(args);
      fetchPage(args);
    } else
      order.run(() =>
        api.call("withdraw", {
          instruction: {
            ...start,
            action: "stop_use",
            instructionRef: f.get("order"),
            issuedAt: new Date(String(f.get("time"))).toISOString(),
          },
        }),
      );
  }
  return (
    <div className="stack">
      <form
        key={kind}
        className="stack"
        onChange={(e) => {
          clear();
          if (stop && !e.target.matches("[type=checkbox]")) confirm(false);
        }}
        onSubmit={(e) => {
          e.preventDefault();
          submit(new FormData(e.currentTarget));
        }}
      >
        <fieldset className="stack" disabled={order.busy}>
          {(trace || stop) && (
            <Field title="起点">
              <select
                aria-label="起点"
                value={kind}
                onChange={(e) => {
                  set(e.target.value);
                  setRef("");
                  setDetail("member");
                  setPath([]);
                }}
              >
                {trace && <option value="delivery">反查交付</option>}
                {trace && <><option value="supply_selection">供应选择</option><option value="release">发布清单</option><option value="mapping">映射端口交付</option></>}
                {stop && <option value="mapping">映射组合使用</option>}
                <option value="submission">{trace ? "正查提交" : "指定提交"}</option>
                <option value="dataset">数据集</option>
                <option value="content">固定内容版</option>
                <option value="result">确定结果</option>
                <option value="computation">计算定义</option>
                <option value="calculation">计算修订</option>
                <option value="source">{trace ? "正查来源" : "指定来源"}</option>
              </select>
            </Field>
          )}
          <Field
            title={
              verify || kind === "delivery"
                ? "交付引用"
                : trace || stop
                  ? supply ? (kind==="release"?"发布清单引用":"供应选择引用") : mapping ? "映射修订引用" : kind === "source"
                    ? "来源引用"
                    : kind === "result" ? "确定结果引用" : kind === "calculation" ? "计算修订引用"
                    : kind === "computation" ? "计算定义引用"
                    : kind === "dataset" ? "数据集引用" : kind === "content" ? "内容版引用" : "提交引用"
                  : "撤回引用"
            }
          >
            <input required value={ref} onChange={(e) => setRef(e.target.value)} />
          </Field>
          {(trace || stop) && !back && (
            <div className="grid">
              {fields && <div className="studio">
                <PathInput name="path" title="字段路径（可选）" value={path} onChange={(next) => {
                  clear(); confirm(false); setPath(next);
                }} />
                {incomplete && <small>请逐层填写字段键，或粘贴非空的完整路径数组。</small>}
                {keys && keys !== path && !incomplete && <small>实际路径 · {pathName(keys)}</small>}
              </div>}
              {kind === "source" ? (
                <Field title="绑定版本（指定路径时必填）">
                  <input
                    name="binding"
                    key="binding"
                    type="number"
                    min={1}
                    max={Number.MAX_SAFE_INTEGER}
                  />
                </Field>
              ) : !["submission", "content", "result"].includes(kind) ? null : (
                <Field title={kind === "content" ? "版内位置（从 0 开始）" :
                  kind === "result" ? "结果位置（从 0 开始）" : "原提交位置（从 0 开始）"}>
                  <input
                    key="position"
                    name="position"
                    type="number"
                    min={0}
                    max={Number.MAX_SAFE_INTEGER}
                  />
                </Field>
              )}
              {trace && !production && kind === "submission" && <>
                <Field title="来源有效时点">
                  <input name="validAt" placeholder="配合提交位置使用，带时区" />
                </Field>
                <Field title="来源获知截止">
                  <input name="knownAt" placeholder="留空查当前认知" />
                </Field>
              </>}
              <Field title="受影响主体">
                <input name="subject" />
              </Field>
              <Field title="受影响用途">
                <input name="purpose" />
              </Field>
            </div>
          )}
          {!stop && !verify && (
            <div className="grid">
              {trace && !mapping && (
                <Field title="追溯粒度">
                  <select aria-label="追溯粒度" value={detail} onChange={(e) => setDetail(e.target.value)}>
                    <option value="query">查询依据</option>
                    <option value="input">输入范围</option>
                    <option value="member">成员位置</option>
                    {!supply && kind !== "delivery" && <option value="production">正查生产记录</option>}
                    {["result", "content"].includes(kind) && <option value="upstream">反查生产记录</option>}
                  </select>
                </Field>
              )}
              <Field title="每页条数">
                <input
                  type="number"
                  min={1}
                  max={api.root.constraints.maxMembers}
                  placeholder="自动"
                  value={limit}
                  onChange={(e) => setLimit(e.target.value)}
                />
              </Field>
            </div>
          )}
          {stop && (
            <>
              <div className="grid">
                <Field title="指令依据">
                  <input name="order" required />
                </Field>
                <Field title="指令时间（本地）">
                  <input type="datetime-local" name="time" required />
                </Field>
              </div>
              <div className="warning">
                {mapping ? "只阻断指定映射的组合使用，独立读取保持不变。主体或用途留空时不限定该项。"
                  : definition ? "阻断范围内的新调用。主体或用途留空时不限定该项，历史交付仍须清查。"
                  : "治理撤回将阻断所有受影响的使用，包括合法直读授权下的受限部分。只想结束一条供应时，请在数据探索中选择供应退出。留空的范围不限，无法定位的字段或成员会扩大到可确认的上级范围。"}
              </div>
              <label>
                <input type="checkbox" required checked={confirmed} onChange={(e) => confirm(e.target.checked)} />
                已核对指令与作用范围
              </label>
            </>
          )}
          <button
            className={stop ? "danger" : "primary"}
            disabled={order.busy || !!order.data || history.busy || proof.busy || incomplete}
          >
            {stop ? mapping ? "确认禁止组合" : definition ? "确认阻断调用" : "确认停供" : tab}
          </button>
        </fieldset>
      </form>
      {proof.status}
      {history.status}
      {order.status}
      {proof.data && <Evidence api={api} row={proof.data} />}
      {order.data && (
        <div className="notice">
          <strong>{mapping ? "已阻断组合 · 历史准入待清查" : "已阻断 · 历史交付待清查"}</strong>
          <Ref name="撤回引用" value={order.data.withdrawalRef} />
          <Ref name="决定引用" value={order.data.decisionRef} />
          <p>
            {order.data.effectiveAt} · 定位缺口 {order.data.unresolved.join(" / ") || "无"}
          </p>
          <Raw title="实际阻断范围" data={order.data.blockedScope} />
        </div>
      )}
      {page && "mapping" in page && <>
        <Relations page={page}/>
        {page.nextAfter && <button onClick={()=>fetchPage(request,page.nextAfter!)}>下一页</button>}
      </>}
      {page && !("mapping" in page) && "direction" in page && <>
        <Productions page={page} />
        {page.nextAfter && <button onClick={() => fetchPage(request, page.nextAfter)}>下一页</button>}
      </>}
      {page && !("mapping" in page) && !("direction" in page) && (
        <>
          {page.sourceFact === null && <p>该时点未找到已确认的来源事实。</p>}
          {page.sourceFact && <div className="notice">
            <strong>来源修订 {page.sourceFact.revision} · 位置 {page.sourceFact.position}</strong>
            <Ref name="确认提交" value={page.sourceFact.submission} />
            <p>有效期 [{page.sourceFact.validFrom}, {page.sourceFact.validUntil || "无截止"})</p>
            <p>获知期 [{page.sourceFact.knownFrom}, {page.sourceFact.knownUntil || "当前"})</p>
            <small>以下实发清查仍按原提交范围统计。</small>
          </div>}
          <div className="row">
            <h3>
              命中 {page.matched} 笔 · 已发 {page.provided} · 未发 {page.notSent} · 待核{" "}
              {page.unconfirmed}
            </h3>
            <p>接收端 {page.recipients} 个 · 输入 {page.inputs} 项 · 来源贡献 {page.contributions} 条</p>
            <small>截止 {page.cutoff}</small>
          </div>
          {page.pendingExternal != null && (
            <>
              <strong>已阻断 · 外部处置未证 {page.pendingExternal} 笔</strong>
              <Raw
                title="阻断范围与定位缺口"
                data={{ scope: page.blockedScope, unresolved: page.unresolved }}
              />
            </>
          )}
          {page.items.map((item) => (
            <div key={item.deliveryRef}>
              <Evidence api={api} row={item} />
              {page.pendingExternal!=null && item.evidence==="L0" && api.has("verify_disposition") &&
                <ExternalCheck api={api} order={ref} delivery={item.deliveryRef} holder={item.recipient}
                  canErase={!item.file?.pending.length && !item.missing.includes("member_correspondence")}
                  refresh={()=>fetchPage(request)}/>}
            </div>
          ))}
          {page.nextAfter && (
            <button onClick={() => fetchPage(request, page.nextAfter)}>
              下一页
              <ArrowRight />
            </button>
          )}
        </>
      )}
    </div>
  );
}
const exitLabels={active:"供应中",ended:"已切换或到期",candidate:"未选候选",expired:"候选已到期",stopped:"已停供",cancelled:"候选已撤销"};
type ExitRow={
  status:keyof typeof exitLabels; selection?:string; release:string; purpose:string; recipient:string;
  responsible:string; scopeKey:string; stopDecision?:string; stoppedAt?:string;
  provided:number; notSent:number; unconfirmed:number;
  pins:{content:string;port:string;representation?:string;adoption?:string}[];
};
function ExitInventory({api}:{api:Client}) {
  const [kind,setKind]=useState("supply_selection");
  const [ref,setRef]=useState("");
  const task=useTask<{matched:number;items:ExitRow[];nextAfter?:string;cutoff:string}>();
  const load=(after?:string)=>task.run(()=>api.call("trace",{
    start:{target:{kind,ref}},direction:"forward",granularity:"exit",after,limit:8
  }));
  return <div className="stack">
    <p>按选择或清单查同一内容的其他供应和候选。按产品查各次承诺，按治理撤回查同步结束的选择。交接数量按整次选择统计。</p>
    <div className="row">
      <Field title="清查对象"><select value={kind} onChange={e=>{setKind(e.target.value);setRef("");task.clear()}}>
        <option value="supply_selection">供应选择</option><option value="release">发布清单</option>
        <option value="product">数据产品</option><option value="withdrawal">治理撤回</option>
      </select></Field>
      <Field title="清查引用"><input value={ref} onChange={e=>{setRef(e.target.value);task.clear()}}/></Field>
    </div>
    <button disabled={!ref||task.busy} onClick={()=>load()}>查供应与共享引用</button>
    {task.status}
    {task.data && <>
      <p>共 {task.data.matched} 项 · 截止 {task.data.cutoff}。请按供应选择追溯具体交接，停供后仍需核对留存和处置。</p>
      {task.data.items.map(row=><div className="notice" key={row.selection||row.release}>
        <strong>{exitLabels[row.status]} · {row.scopeKey} · 责任方 {row.responsible}</strong>
        <p>接收方 {row.recipient} · 用途 {row.purpose} · 已发 {row.provided} · 未发 {row.notSent} · 在途或待核 {row.unconfirmed}</p>
        <Ref name="发布清单" value={row.release}/>
        {row.selection && <Ref name="供应选择" value={row.selection}/>}
        {row.stopDecision && <Ref name="退出决定" value={row.stopDecision}/>}
        {row.pins.map(p=><div key={p.port}>
          <Ref name={p.port+" · 内容版"} value={p.content}/>
          {p.representation && <Ref name="必要表示" value={p.representation}/>}
          {p.adoption && <Ref name="当前采用" value={p.adoption}/>}
        </div>)}
        <Raw title="范围与依据" data={row}/>
      </div>)}
      {task.data.nextAfter && <button onClick={()=>load(task.data?.nextAfter)}>下一页</button>}
    </>}
  </div>
}

export function Govern({ api, initial, compareProfiles }: Props & ProfileLink) {
  const choices = Object.entries({
    verify_delivery: "交付查证",
    trace: "血缘追溯",
    withdraw: "发起撤回",
    read_withdrawal: "撤回清查",
  })
    .filter(([op]) => api.has(op))
    .map(([, text]) => text);
  if (api.has("trace")) choices.push("质量核查", "关系核查","退出清查","副本处置");
  if (api.permits("inspect_changes")) choices.push("变化核查");
  if (api.permits(["resolve_identity", "resolveIdentity"])) choices.push("身份认定");
  const [tab, select] = useState(choices[0]);
  return tab ? (
    <section className="panel">
      <Tabs choices={choices} active={tab} select={select} />
      {tab === "身份认定" ? <IdentityEditor api={api} />
        : tab === "副本处置" ? <CopyTrail api={api} />
        : tab === "退出清查" ? <ExitInventory api={api} />
        : tab === "关系核查" ? <RelationTrail api={api} />
        : tab === "质量核查" ? <QualityTrail api={api} />
        : tab === "变化核查" ? <DatasetChanges api={api} compareProfiles={compareProfiles} />
        : <Lookup key={tab} {...{ api, initial, tab }} />}
    </section>
  ) : (
    <Empty>当前范围没有开放查证或治理操作。</Empty>
  );
}
