import { useId, useState } from "react";
import { ArrowRight, Download } from "lucide-react";
import { type Client, type Path, type Spec, coverage, pathName, reasonText, understands } from "./api";
import { type Evaluated, type Included, sourceName } from "./calculation";
import { DescriptorInfo, targetLabels } from "./bindings";
import { Integer, Paths, Text, Toggle, type Options } from "./controls";
import { Count, Empty, Raw, Ref, useTask } from "./ui";
import { Cell, Rows } from "./records";
import { Metrics } from "./evidence";
import { type Terms, completeTerms, OptionalTerms } from "./terms";
import { Box, Operation, Values as readForm } from "./forms";

export type WorkspaceProps = { api: Client; verify: (ref: string) => void };
export function Delivery({ api, verify, id, name = "交付引用" }: WorkspaceProps & { id: string; name?: string }) {
  return <div className="row">
    <Ref name={name} value={id} />
    {api.permits("verify_delivery") && <button type="button" onClick={() => verify(id)}>查证交付 <ArrowRight /></button>}
  </div>;
}
const shapes: Options = { scalar: "标量", record: "记录", collection: "集合" };
const modes: Options = { inline: "直接返回", reference: "仅给引用", adopt: "采用到数据集" };
const changes: Options = {
  snapshot: "按快照", append: "追加", keyed: "按键更新", multiset: "按重数变化",
  replace_range: "整段替换", replace_value: "整体替换",
};
function OutputEvidence({ item }: { item: Included }) {
  return <>
    {item.evidence && <Metrics data={item.evidence} />}
    {!!item.resolvedInputs?.length && <details>
      <summary>本次实际输入 · {item.resolvedInputs.length}</summary>
      {item.resolvedInputs.map((input, i) => <div className="input-trail" key={i}>
        <strong>{sourceName(input.source)} · {input.domain}</strong>
        {input.target.kind === "finding" ? <>
          <Ref name={"正式发现 · 第 " + input.target.revision + " 版"} value={input.target.ref} />
          <Ref name="主张引用" value={input.target.claimRef} />
        </> : <>
          <Ref name={targetLabels[input.target.kind] ?? input.target.kind} value={input.target.ref} />
          {input.target.dataset && <Ref name="所属数据集" value={input.target.dataset} />}
        </>}
        {!!input.paths.length && <p>可见路径 · {input.paths.map(pathName).join("、")}</p>}
      </div>)}
    </details>}
    <Raw title="实际结构、变化与计算依据" data={{
      descriptor: item.descriptor, changes: item.changes, evidence: item.evidence, resolvedInputs: item.resolvedInputs,
    }} />
  </>;
}

function Values({ item, encoding }: { item: Included; encoding: Evaluated["encoding"] }) {
  if (!item.rows) return null;
  const fields = Object.entries(item.descriptor.fields);
  if (item.shape === "collection") {
    return item.rows.length
      ? <Rows descriptor={item.descriptor} rows={item.rows} encoding={encoding} />
      : <Empty>{item.truncated ? "本次未返回成员" : "本端已完成，返回 0 条"}</Empty>;
  }
  if (!["scalar", "record"].includes(item.shape) || item.rows.length !== 1 ||
    (item.shape === "scalar" && fields.length !== 1)) {
    return <p className="warning">当前无法按此形态展示正文，请核对实际结构。</p>;
  }
  const row = item.rows[0];
  return <dl className={item.shape === "scalar" ? "values scalar" : "values"}>
    {fields.map(([key, field]) => <div key={key}>
      <dt>{key}</dt>
      <dd data-output={key}><Cell v={field.value} x={Object.hasOwn(row, key) ? row[key] : undefined} encoding={encoding} /></dd>
    </div>)}
  </dl>;
}
export function OutputPanel({ item, encoding, locate, id }: {
  item: Included; encoding?: Evaluated["encoding"]; locate?: (ref: string) => void; id?: string;
}) {
  return <section className="panel result-port" data-port={item.key} id={id} tabIndex={-1}>
    <div className="row">
      <h2>{item.key} <Count>{shapes[item.shape] ?? item.shape}</Count></h2>
      <strong>{modes[item.mode] ?? item.mode} · {item.members == null ? "总量未提供" : item.members + " 项"}</strong>
    </div>
    <DescriptorInfo descriptor={item.descriptor} actualCoverage={item.coverage} />
    <p>变化 · {changes[item.changes.form] ?? item.changes.form}
      {item.changes.appendOnly && " · 仅追加"}
      {item.changes.key?.length ? " · " + item.changes.key.map(pathName).join("、") : ""}
      {item.changes.parentKey?.length ? " · 父键 " + item.changes.parentKey.map(pathName).join("、") : ""}
      {item.reused && " · 复用已存结果"}</p>
    {item.truncated && <p className="warning">本端返回范围已截断</p>}
    {encoding && <Values item={item} encoding={encoding} />}
    {item.resultRef && <div className="row">
      <Ref name="结果引用" value={item.resultRef} />
      {locate && <button type="button" onClick={() => locate(item.resultRef!)}>核对结果权限</button>}
    </div>}
    {item.expiresAt && <p>可用期限 · {item.expiresAt}</p>}
    {item.content && <Ref name="确定内容版" value={item.content} />}
    {item.selection && <Ref name="采用选择" value={item.selection} />}
    {item.adoptedAt && <p>采用时间 · {item.adoptedAt}</p>}
    {item.decision && <Ref name="采用决定" value={item.decision} />}
    {item.judgment && <Ref name="质量判断" value={item.judgment} />}
    {item.approval && <Ref name="质量批准" value={item.approval} />}
    <OutputEvidence item={item} />
  </section>;
}

export function EvaluationResult({ result, locate, ...props }: WorkspaceProps & {
  result: Evaluated; locate?: (ref: string) => void;
}) {
  const list = useId();
  return <div className="stack">
    <section className="panel">
      <h2>执行结果 <Count>{result.outputs.length} 个已完成端</Count></h2>
      {result.outputs.length > 1 && <div className="row start">
        {result.outputs.map((item, i) => <button key={item.key} type="button"
          aria-controls={list + i} aria-label={"查看输出 " + item.key} onClick={() => {
            const port = document.getElementById(list + i);
            port?.focus({ preventScroll: true });
            port?.scrollIntoView({ block: "start" });
          }}>{item.key} · {modes[item.mode] ?? item.mode}</button>)}
      </div>}
      {result.revision && <Ref name="计算修订" value={result.revision} />}
      {result.deliveryRef
        ? <Delivery {...props} id={result.deliveryRef} />
        : <p>本次没有正文交付引用。</p>}
      {result.failures.map((failure) => <p className="warning" role="alert" key={failure.key}>
        {failure.key} · {reasonText(failure.reason)} · {failure.reason}
      </p>)}
      <Raw title="实际值编码" data={result.encoding} />
    </section>
    {result.outputs.map((item, i) => <OutputPanel id={list + i} key={item.key} item={item} encoding={result.encoding} locate={locate} />)}
  </div>;
}

type ResultDescription = Included & { state: "available" | "expired" | "closed" };
const states = { available: "可用", expired: "已到期", closed: "已停用" };
type Lookup = { spec: Spec; description?: ResultDescription };
type AdoptionReceipt = {
  dataset: string; content: string; selection: string; adoptedAt: string; memberCount: number;
  coverage: string; decision: string; judgment?: string; approval?: string;
};

type AdoptionDecision = {
  dataset: string; requirement: string; output: string; selection: string; content: string; decision: string;
  adoptedAt: string; requestRef: string; previous?: string; revision?: string; resultRef?: string; scopeKey?: string;
};

export function AdoptionLookup({ api }: { api: Client }) {
  return <Operation<AdoptionDecision> api={api} button="查原采用决定"
    request={(f) => ({
      action: ["adopt", "inspectAdoption"], path: { id: f.text("dataset") },
      args: {
        requirement: f.text("requirement"), previous: f.maybe("previous"), scopeKey: f.maybe("scopeKey"),
        output: f.maybe("output"), revision: f.maybe("revision"), resultRef: f.maybe("resultRef"),
        requestRef: f.maybe("requestRef"),
      },
    })}
    result={(item) => <section className="panel">
      <h2>原采用记录 · {item.output}</h2>
      <p>{item.adoptedAt}{item.scopeKey && " · 分区 " + item.scopeKey}</p>
      <Ref name="数据集" value={item.dataset} />
      <Ref name="质量要求修订" value={item.requirement} />
      {item.previous && <Ref name="前次采用" value={item.previous} />}
      {item.revision && <Ref name="计算修订" value={item.revision} />}
      {item.resultRef && <Ref name="所用结果" value={item.resultRef} />}
      <Ref name="采用选择" value={item.selection} />
      <Ref name="确定内容版" value={item.content} />
      <Ref name="采用决定" value={item.decision} />
      <Ref name="排查号" value={item.requestRef} />
    </section>}>
    <h2>核对计算产物的采用</h2>
    <small>按原身份、用途和目标核查已提交的决定。首次采用留空前版，指定分区时沿用原分区。</small>
    <div className="fields">
      <Box name="dataset" title="目标数据集" />
      <Box name="requirement" title="质量要求修订" />
      <Box name="previous" title="预期前次采用" optional />
      <Box name="scopeKey" title="目标分区（按需）" optional />
    </div>
    <details>
      <summary>按原请求进一步核对</summary>
      <div className="fields">
        <Box name="requestRef" title="原请求排查号" optional />
        <Box name="output" title="输出名称" optional />
        <Box name="revision" title="计算修订" optional />
        <Box name="resultRef" title="所用结果引用" optional />
      </div>
    </details>
  </Operation>;
}

export function ResultLookup({ api, verify, initial = "", rebind, rebindCall }: WorkspaceProps & {
  initial?: string;
  rebind?: (ref: string) => void;
  rebindCall?: (ref: string) => void;
}) {
  const [ref, setRef] = useState(initial);
  const [fields, setFields] = useState<Path[]>([]);
  const [limit, setLimit] = useState<number>();
  const [basis, setBasis] = useState("");
  const [confirm, setConfirm] = useState(false);
  const [adoptConfirmed, setAdoptConfirmed] = useState(false);
  const [feedback, setFeedback] = useState<Terms>();
  const lookup = useTask<Lookup>();
  const take = useTask<Evaluated>(() => lookup.clear());
  const adopt = useTask<AdoptionReceipt>((error) => {
    if (error.status !== 409) { lookup.clear(); take.clear(); }
  });
  const close = useTask<{ resultRef: string; state: "closed" }>(() => lookup.clear());
  function reset() {
    lookup.clear(); take.clear(); close.clear(); adopt.clear(); setAdoptConfirmed(false);
    setFields([]); setLimit(undefined); setConfirm(false); setBasis("");
    setFeedback(undefined);
  }
  function inspect() {
    reset();
    lookup.run(async () => {
      const spec = await api.call<Spec>("capabilities", { resultRef: ref });
      const description = api.permits(["verify_result", "readResult"], spec)
        ? await api.call<ResultDescription>(["verify_result", "readResult"], {}, { ref }, spec)
        : undefined;
      return { spec, description };
    });
  }
  const data = lookup.data;
  const spec = data?.spec;
  const description = data?.description;
  const available = !!spec && (!description || description.state === "available") && !close.data;
  const takeAction = available ? api.branch("take_result", "result", spec) : undefined;
  const canTake = !!takeAction;
  const canQuery = available && api.permits(["query", "query"], spec, "result");
  const takeTerms = !!takeAction && api.canSetTerms(takeAction, spec, "result");
  const queryTerms = canQuery && api.canSetTerms(["query", "query"], spec, "result");
  const canBind = (action: "evaluate" | "call") => available
    && (api.permits([action, "evaluate"], spec) || api.permits([action, "query"], spec, "calculation"));
  const canEvaluate = !!rebind && canBind("evaluate");
  const canCall = !!rebindCall && canBind("call");
  const projection = spec?.operations.find((op) => op.operation === (canTake ? "take_result" : "query"))?.fields?.project;
  const canAdopt = available && api.permits(["adopt", "adoptDataset"], spec);
  const canClose = available && api.permits(["manage_result", "closeResult"], spec);
  const canUse = canTake || canQuery || canEvaluate || canCall || canAdopt;
  const busy = close.busy || take.busy || adopt.busy;
  return <div className="stack">
    <section className="panel">
      <h2>确定结果</h2>
      <form className="row start lookup" onSubmit={(e) => { e.preventDefault(); inspect(); }}>
        <Text title="结果引用" value={ref} required onChange={(s) => { reset(); setRef(s.trim()); }} />
        <button className="primary" disabled={lookup.busy || busy || !ref}>查看可用操作</button>
      </form>
      {lookup.status}
      {description && <strong>当前状态 · {available && !canUse
        ? "可查证，当前不可取用" : states[close.data?.state ?? description.state]}</strong>}
      {!description && available && spec?.descriptor && <DescriptorInfo descriptor={spec.descriptor} />}
      {spec && !close.data && !spec.operations.every(understands) &&
        <small>部分操作的条件或输出格式暂不支持，仍可使用其他已开放的操作。</small>}
      {spec && !close.data && <Raw title="当前引用的操作与条件" data={spec} />}
    </section>
    {description && !close.data && <OutputPanel item={description} />}
    {spec && (canUse || canClose) && <section className="panel">
      {(canTake || canQuery) && <>
        <Paths title="领取字段" value={fields} paths={projection}
          onChange={(v) => { take.clear(); setFields(v); }} />
        <Integer title="领取上限（可选）" value={limit} onChange={(v) => { take.clear(); setLimit(v); }} />
        {(takeTerms || queryTerms) && <OptionalTerms value={feedback}
          onChange={(next) => { take.clear(); setFeedback(next); }} />}
      </>}
      <div className="row start">
        {takeAction && <button type="button" className="primary" disabled={busy || !completeTerms(feedback) || (!!feedback && !takeTerms)}
          onClick={() => take.run(() => api.call(takeAction, { kind: "result", resultRef: ref, fields, limit, feedback }, undefined, spec))}>
          <Download />领取原结果
        </button>}
        {canQuery && <button type="button" disabled={busy || !completeTerms(feedback) || (!!feedback && !queryTerms)}
          onClick={() => take.run(() => api.call(["query", "query"], { kind: "result", resultRef: ref, fields, limit, feedback }, undefined, spec))}>
          查询原结果
        </button>}
        {canEvaluate && <button type="button" disabled={busy} onClick={() => rebind(ref)}>作为新计算输入</button>}
        {canCall && <button type="button" disabled={busy} onClick={() => rebindCall(ref)}>作为修订调用输入</button>}
      </div>
      {canAdopt && <details>
        <summary>将原结果采用到数据集</summary>
        <form onChange={(e) => {
          adopt.clear();
          const element: EventTarget = e.target;
          if (!(element instanceof HTMLInputElement && element.name === "confirmAdoption")) setAdoptConfirmed(false);
        }} onSubmit={(e) => {
          e.preventDefault();
          if (!adoptConfirmed || busy || adopt.data) return;
          const f = readForm(e.currentTarget);
          take.clear();
          adopt.run(() => api.call(["adopt", "adoptDataset"], { candidate: {
            resultRef: ref, modelRevision: f.text("model"), requirement: f.text("requirement"),
            expectedSelection: f.text("previous") || null, scopeKey: f.maybe("scopeKey"),
            basis: f.text("basis"), approval: f.checked("approval") ? "inline" : undefined,
          } }, { id: f.text("dataset") }, spec));
        }}>
          <fieldset className="stack" disabled={busy}>
            <p>采用原引用所指的完整结果。上面的领取字段和条数不影响采用。</p>
            <div className="fields">
              <Box name="dataset" title="目标数据集" />
              <Box name="model" title="目标模型修订" />
              <Box name="requirement" title="质量要求修订" />
              <Box name="previous" title="预期前次采用" optional placeholder="首次采用留空" />
              <Box name="scopeKey" title="目标分区（按需）" optional />
              <Box name="basis" title="采用依据" />
            </div>
            {api.has("approve_quality") && <label className="check">
              <input type="checkbox" name="approval" />按本次依据一并批准质量
            </label>}
            <label className="check">
              <input type="checkbox" name="confirmAdoption" checked={adoptConfirmed}
                onChange={(e) => setAdoptConfirmed(e.target.checked)} />确认按原结果和指定前版采用
            </label>
            <div><button className="primary" disabled={!adoptConfirmed || !!adopt.data}>采用原结果</button></div>
          </fieldset>
        </form>
      </details>}
      {canClose && <details>
        <summary>停用结果</summary>
        <div className="entry-main">
          <Text title="停用依据" value={basis} onChange={(v) => { setBasis(v); setConfirm(false); }} />
          <Toggle title="确认停止该引用的后续使用" value={confirm} onChange={setConfirm} />
          <div className="row start">
            <button className="danger" type="button" disabled={!confirm || !basis.trim() || busy}
              onClick={() => {
                take.clear();
                close.run(() => api.call(["manage_result", "closeResult"], { basis }, { ref }, spec));
              }}>确认停用</button>
          </div>
        </div>
      </details>}
    </section>}
    {spec && !description && !canUse && !canClose && !close.data && <p>当前无可执行的结果操作。</p>}
    {take.status}{close.status}{adopt.status}
    {adopt.data && <section className="panel">
      <h2>已采用原结果 <Count>{adopt.data.memberCount} 项</Count></h2>
      <p>{coverage[adopt.data.coverage]} · 生效于 {adopt.data.adoptedAt}</p>
      <Ref name="目标数据集" value={adopt.data.dataset} />
      <Ref name="确定内容版" value={adopt.data.content} />
      <Ref name="采用选择" value={adopt.data.selection} />
      <Ref name="采用决定" value={adopt.data.decision} />
      {adopt.data.judgment && <Ref name="质量判断" value={adopt.data.judgment} />}
      {adopt.data.approval && <Ref name="质量批准" value={adopt.data.approval} />}
      <Raw title="采用依据与质量" data={adopt.data} />
    </section>}
    {close.data && <div className="notice"><Ref name="已停用结果" value={close.data.resultRef} /></div>}
    {take.data && <EvaluationResult api={api} verify={verify} result={take.data} />}
  </div>;
}
