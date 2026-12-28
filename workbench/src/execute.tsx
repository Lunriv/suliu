import { useLayoutEffect, useState } from "react";
import { Play } from "lucide-react";
import { type ApiError, type Client, type Path, pathName } from "./api";
import {
  type Adoption, type Choices, type Definition, type Description, type Evaluated, type Evaluation,
  type Horizon, type Output, type Parameter, type Scalar, type Take,
  draftOutput, invocation, requirements, sourceName,
} from "./calculation";
import { type Bindings, BindingsEditor, emptyBindings } from "./bindings";
import { type Pair, Combinations, relationUses } from "./combinations";
import { type Change, type Options, Choice, Integer, Paths, Text, Toggle, typeLabel } from "./controls";
import { type WorkspaceProps, EvaluationResult } from "./results";
import { type Terms, completeTerms, OptionalTerms } from "./terms";
import { Count, Raw, Ref, useTask } from "./ui";
import type { Ticket } from "./replay";

type Editor<T> = { value: T; onChange: Change<T> };
type Virtual = {
  dataset: string; selection: string; content: string; requirement: string; decision: string; adoptedAt: string;
};
type Method = "query" | "evaluate" | "work" | "virtual";
type Job = { action: "evaluate" | "maintain"; workKey?: string; expiresAt: string; deadline?: string; task?: string; run?: string };
const previewAction = ["register_work", "previewMaintenance"] as const;
const reasons = {
  initial: "首次维护", unchanged: "依据未变", changed_inputs: "输入变化", changed_calculation: "计算变化",
  changed_output: "输出要求变化", no_reusable_result: "未找到可复用结果",
};
type Plan = { ports: {
  port: string; dataset: string; scopeKey: string | null; previous: string | null;
  action: "reuse" | "recompute"; reason: keyof typeof reasons; trackedPartitions: number;
  inputs: { role: string; ordinal: number; scopeKey: string | null; dynamic: boolean; paths: Path[] }[];
}[] };

const initialTarget = (): Adoption => ({ dataset: "", previous: null });
const time = "请填写带时区的时间";
const labels: Record<Method, string> = {
  query: "查询并返回", evaluate: "按端求值", work: "后台执行", virtual: "登记虚拟选择",
};

function TargetFields({ value: target, onChange, approve }: Editor<Adoption> & { approve?: boolean }) {
  const edit = (patch: Partial<Adoption>) => onChange({ ...target, ...patch });
  return <div className="fields">
    <Text title="目标数据集" value={target.dataset} required onChange={(dataset) => edit({ dataset })} />
    <Text title="目标分区（按需）" value={target.scopeKey} onChange={(s) => edit({ scopeKey: s || undefined })} />
    <Text title="预期前次采用" placeholder="首次采用留空" value={target.previous} onChange={(s) => edit({ previous: s || null })} />
    <Text title="质量要求修订" required value={target.requirement} onChange={(requirement) => edit({ requirement })} />
    {approve && <Toggle title="本次明确批准" value={target.approval === "inline"}
      onChange={(on) => edit({ approval: on ? "inline" : undefined })} />}
  </div>;
}

function TakeEditor({ api, output, value: take, onChange, method, independent }: Editor<Take | null> & {
  api: Client; output: Output; method: Method; independent: boolean;
}) {
  const { key, inputs } = output;
  const edit = (patch: Partial<Take>) => take && onChange({ ...take, ...patch });
  const modes: Options = { inline: method === "work" ? "后台保留" : "直接返回" };
  if (method === "evaluate" && api.permits(["retain", "evaluate"])) modes.reference = "保留确定结果";
  if (["evaluate", "work"].includes(method) && api.has("adopt")) modes.adopt = "采用到数据集";
  return <div className="take" role="group" aria-label={"取用 " + key}>
    <div className="row">
      <Toggle title={key} value={!!take} onChange={(v) => onChange(v ? { key, mode: "inline" } : null)} />
      {take && Object.keys(modes).length > 1 && <Choice title="取用方式" value={take.mode} options={modes}
        onChange={(mode) => onChange({ key, mode, adopt: mode === "adopt" ? initialTarget() : undefined })} />}
    </div>
    {!!inputs.length && <p>所需角色 · {inputs.map((s) => sourceName(s.source)).join("、")}</p>}
    {take && <>
      {take.mode === "adopt" && take.adopt && <TargetFields approve={api.has("approve_quality")}
        value={take.adopt} onChange={(adopt) => edit({ adopt })} />}
      {take.mode === "reference" && !take.reuse && <Text title="保留至" required placeholder={time}
        value={take.expiresAt} onChange={(expiresAt) => edit({ expiresAt })} />}
      {method !== "work" && method !== "virtual" && <details>
        <summary>{take.mode === "inline" ? "领取范围与复用" : "指定复用依据"}</summary>
        <div className="entry-main">
          {take.mode === "inline" && <>
            <Integer title="本端返回上限" value={take.limit} onChange={(limit) => edit({ limit })} />
            <Paths title="返回字段" value={take.fields ?? []} onChange={(fields) => edit({ fields })} />
          </>}
          {!independent && <Text title="指定复用的结果引用" placeholder="留空按本次要求求值" value={take.reuse}
            onChange={(s) => edit({ reuse: s || undefined, expiresAt: s ? undefined : take.expiresAt })} />}
        </div>
      </details>}
    </>}
  </div>;
}

function Argument({ parameter, value, onChange }: Editor<Scalar | undefined> & { parameter: Parameter }) {
  const { spec, key } = parameter;
  const type = spec.value.type;
  const choices: Options = { value: "填写值" };
  if (spec.required === false) choices.absent = "缺席";
  if (spec.nullable) choices.null = "显式空";
  const mode = value === undefined && spec.required === false ? "absent" : value === null ? "null" : "value";
  const title = key + " · " + typeLabel(spec.value);
  return <div className="fields">
    {Object.keys(choices).length > 1 && <Choice title={key + " · 状态"} value={mode} options={choices}
      onChange={(v) => onChange(v === "null" ? null : v === "absent" ? undefined : type === "boolean" ? true : "")} />}
    {mode === "value" && (type === "boolean"
      ? <Choice title={title} value={value == null ? "" : String(value)}
        options={{ true: "真", false: "假" }} onChange={(s) => onChange(s === "true")} />
      : type === "enum"
        ? <Choice title={title} value={String(value ?? "")} options={Object.fromEntries((spec.value.values ?? []).map((s) => [s, s]))}
          onChange={onChange} />
        : <Text title={title} value={String(value ?? "")} onChange={onChange}
          placeholder={type === "instant" ? time : type === "text" ? "可填空字符串" : "按原精度填写"} />)}
    {type === "text" && mode === "value" && (value === "" || value === undefined) &&
      <Toggle title="明确传空字符串" value={value === ""} onChange={(v) => onChange(v ? "" : undefined)} />}
  </div>;
}

function Consistency({ value, onChange }: Editor<Horizon>) {
  return <details>
    <summary>输入一致性与时间条件</summary>
    <div className="fields">
      <Choice title="一致性要求" value={value.mode} options={{
        snapshot: "一致快照", latest: "各自最新", common: "共同截止", bounded: "限制陈旧范围",
      }} onChange={(mode) => onChange({ mode })} />
      {value.mode === "common" && <>
        <Text title="区间起点" required placeholder={time} value={value.since} onChange={(since) => onChange({ ...value, since })} />
        <Text title="区间终点" required placeholder={time} value={value.until} onChange={(until) => onChange({ ...value, until })} />
        <Text title="共同获知截止" required placeholder={time} value={value.knownAt} onChange={(knownAt) => onChange({ ...value, knownAt })} />
      </>}
      {value.mode === "bounded" && <>
        <Integer title="最长陈旧秒数" required value={value.maxAgeSeconds} onChange={(maxAgeSeconds) => onChange({ ...value, maxAgeSeconds })} />
        <Integer title="最大偏差秒数" required value={value.maxSkewSeconds} onChange={(maxSkewSeconds) => onChange({ ...value, maxSkewSeconds })} />
      </>}
    </div>
  </details>;
}

function WorkOptions({ value, onChange, api }: Editor<Job> & { api: Client }) {
  const edit = (patch: Partial<Job>) => onChange({ ...value, ...patch });
  return <div className="entry-main">
    <div className="fields">
      {api.has("adopt") && <Choice title="任务类型" value={value.action} options={{ evaluate: "单次计算", maintain: "持续维护" }}
        onChange={(action) => edit({ action, task: undefined, run: undefined })} />}
      {!value.task && <Text title="委托键（用于查回原任务）" value={value.workKey} onChange={(s) => edit({ workKey: s || undefined })} />}
      <Text title="任务结果保留至" value={value.expiresAt} required placeholder={time} onChange={(expiresAt) => edit({ expiresAt })} />
      <Text title="完成期限（可选）" value={value.deadline} placeholder={time} onChange={(s) => edit({ deadline: s || undefined })} />
    </div>
    {value.action === "maintain" && <>
      <p>每个输出需有独立的采用目标。继续维护时填写原任务与预期运行。</p>
      {api.permits(["register_work", "repeatWork"]) && <div className="fields">
        <Text title="原任务引用" value={value.task} onChange={(s) => edit({ task: s || undefined, run: undefined })} />
        {value.task && <Text title="预期运行引用" required value={value.run} onChange={(run) => edit({ run })} />}
      </div>}
    </>}
  </div>;
}

function MaintenancePlan({ ports }: Plan) {
  const changed = ports.filter((p) => p.action === "recompute").length;
  return <section className="entry-main">
    <h3>维护预览 <Count>重算 {changed} · 复用 {ports.length - changed}</Count></h3>
    <small>预览不提交任务或预留额度。实际执行时会重新核对输入、采用选择和权限。</small>
    {ports.map((p) => <div className="notice" key={p.port}>
      <div className="row">
        <strong>{p.port}{p.scopeKey && " · 分区 " + p.scopeKey}</strong>
        <Count>{p.action === "reuse" ? "复用" : "重算"} · {reasons[p.reason]}</Count>
      </div>
      <Ref name="目标数据集" value={p.dataset} />
      {p.previous && <Ref name="预期前次采用" value={p.previous} />}
      <p>跟踪当前选择的分区 · {p.trackedPartitions}</p>
      {p.inputs.map((s, i) => <div key={i} className="input-trail">
        <strong>{sourceName(s)} · {s.dynamic ? "随当前选择" : "按指定输入"}{s.scopeKey && " · " + s.scopeKey}</strong>
        {!!s.paths.length && <p>可见依赖 · {s.paths.map(pathName).join("、")}</p>}
      </div>)}
    </div>)}
  </section>;
}

type ExecuteProps = WorkspaceProps & {
  source: Definition | Description;
  draftInputs?: Bindings;
  resultInput?: string;
  choices: Choices;
  setChoices: Change<Choices>;
  locate?: (ref: string) => void;
  denied?: (e: ApiError) => void;
};
export function Execute({ api, verify, source, draftInputs, locate, denied, choices, setChoices, resultInput }: ExecuteProps) {
  const managed = "revision" in source;
  const action = managed ? "call" : "evaluate";
  const options: Partial<Record<Method, string>> = {};
  if (api.permits([action, "query"], api.root, "calculation")) options.query = labels.query;
  if (api.permits([action, "evaluate"])) options.evaluate = labels.evaluate;
  if (api.permits(["register_work", "registerWork"])) options.work = labels.work;
  if (managed && api.permits(["register_virtual", "changeDataset"])) options.virtual = labels.virtual;
  const [method, setMethod] = useState(Object.keys(options)[0] as Method);
  const [params, setParams] = useState<Record<string, Scalar | undefined>>({});
  const [wires, setWires] = useState(emptyBindings);
  const [pairs, setPairs] = useState<Pair[]>([]);
  const [policy, setPolicy] = useState<Horizon>({ mode: "snapshot" });
  const [independent, setIndependent] = useState(false);
  const [target, setTarget] = useState<Adoption>(initialTarget);
  const [job, setJob] = useState<Job>({ action: "evaluate", expiresAt: "" });
  const [feedback, setFeedback] = useState<Terms>();
  const [confirmed, confirm] = useState(false);
  const task = useTask<Evaluated | Ticket | Virtual>(denied);
  const preview = useTask<Plan>(denied);
  const items: Output[] = managed ? source.outputs : source.outputs.map((o) => draftOutput(source, o));
  const takes = choices.filter((t): t is Take => !!t);
  const requested = items.filter((_, i) => !!choices[i]);
  const needs = requirements(requested);
  const adoption = takes.some((t) => t.mode === "adopt");
  const committing = adoption || method === "virtual";
  const offerTerms = takes.some((t) => t.mode === "inline") &&
    (method === "query" ? api.canSetTerms([action, "query"], api.root, "calculation")
      : method === "evaluate" && api.canSetTerms([action, "evaluate"]));
  const bindings = draftInputs ?? wires;
  useLayoutEffect(() => {
    task.clear();
    preview.clear();
    confirm(false);
    if (!offerTerms) setFeedback(undefined);
  }, [source, choices, params, bindings, method, policy, independent, target, job, pairs, feedback, offerTerms]);

  function changeMethod(next: Method) {
    setMethod(next);
    setFeedback(undefined);
    setIndependent(false);
    setChoices(choices.map((t) => t && { key: t.key, mode: "inline" }));
  }
  function build(): Evaluation {
    if (method === "work" && job.action === "maintain" && takes.some((t) => t.mode !== "adopt"))
      throw new Error("持续维护需要每个输出分别采用到一个目标");
    if (takes.some((t) => t.mode === "adopt" && !(t.adopt?.dataset && t.adopt.requirement)))
      throw new Error("每个采用端都要填写目标数据集和质量要求修订");
    const request = invocation(needs, bindings.inputs, params, takes, policy, independent);
    const args = { ...request, combinations: relationUses(pairs, request.inputs, api.domain) };
    return managed ? { revision: source.revision, ...args } : { definition: source, ...args };
  }
  function workRequest(evaluation: Evaluation) {
    const { task: taskRef, run, action, workKey, expiresAt, deadline } = job;
    return {
      action, evaluation, expiresAt, deadline, taskRef,
      expectedRun: taskRef ? run : undefined, workKey: taskRef ? undefined : workKey,
    };
  }
  function run() {
    preview.clear();
    task.run(async () => {
      const evaluation = build();
      switch (method) {
        case "query": return api.call([action, "query"], { kind: "calculation", evaluation, feedback });
        case "evaluate": return api.call([action, "evaluate"], { evaluation, feedback });
        case "work": {
          const request = workRequest(evaluation);
          if (!request.taskRef) return api.call(["register_work", "registerWork"], request);
          const { expectedRun, expiresAt, deadline } = request;
          return api.call(["register_work", "repeatWork"], { evaluation, expectedRun, expiresAt, deadline }, request.taskRef);
        }
        case "virtual": {
          if (takes.length !== 1) throw new Error("登记虚拟选择时请只选一个输出");
          const { dataset, previous, scopeKey, requirement } = target;
          return api.call(["register_virtual", "changeDataset"], {
            kind: "dataset", action: "register_virtual", previous, scopeKey, requirement, evaluation,
          }, { id: dataset });
        }
      }
    });
  }
  const result = task.data;
  const unsafe = !takes.length || !completeTerms(feedback) || (committing && !confirmed) ||
    (method === "virtual" && takes.length !== 1) || !!(result && committing);
  return !Object.keys(options).length ? null : <>
    <section className="panel">
      <div className="row">
        <h2>本次取用 <Count>{takes.length} / {items.length}</Count></h2>
        <Choice title="执行方式" value={method} options={options as Record<Method, string>} onChange={changeMethod} />
      </div>
      {items.map((o, i) => <TakeEditor key={i} output={o} api={api} method={method}
        value={choices[i]} independent={independent}
        onChange={(next) => setChoices(choices.map((value, j) => i === j ? next : value))} />)}
    </section>
    {managed && <BindingsEditor key={JSON.stringify(needs.inputs.map((s) => s.source))} api={api}
      slots={needs.inputs} value={wires} onChange={setWires} resultInput={resultInput} />}
    <form className="panel" onSubmit={(e) => { e.preventDefault(); if (!unsafe && !task.busy && !preview.busy) run(); }}>
      {needs.parameters.length > 0 && <h2>本次参数</h2>}
      {needs.parameters.map((p) => <Argument key={p.key} parameter={p}
        value={Object.hasOwn(params, p.key) ? params[p.key] : undefined}
        onChange={(v) => setParams({ ...params, [p.key]: v })} />)}
      <Consistency value={policy} onChange={setPolicy} />
      <Combinations value={pairs} onChange={setPairs} inputs={bindings.inputs} hints={bindings.hints}
        slots={needs.inputs} domain={api.domain} />
      {method === "work" && <WorkOptions value={job} onChange={setJob} api={api} />}
      {method === "virtual" && <>
        <p>选定一个输出，读取时再按输入选择求值。固定内容版不会跟随数据集换版。</p>
        <TargetFields value={target} onChange={setTarget} />
      </>}
      {(method === "query" || method === "evaluate") && <>
        <Toggle title={takes.length > 1 ? "独立复算（允许各端分别完成）" : "独立复算"} value={independent} onChange={(v) => {
          setIndependent(v);
          if (v) setChoices(choices.map((take) => take && { ...take, reuse: undefined }));
        }} />
        <small>直接返回会交付正文。仅有预览时，改选保留或采用将发起一次新求值。</small>
      </>}
      {offerTerms && <OptionalTerms value={feedback} onChange={setFeedback} />}
      {method === "work" && job.action === "maintain" && api.has("inspect_work") && api.permits(previewAction) && <>
        <div><button type="button" disabled={!takes.length || task.busy || preview.busy || !!result}
          onClick={(e) => {
            if (!e.currentTarget.form?.reportValidity()) return;
            preview.run(async () => api.call(previewAction, workRequest(build())));
          }}>预览维护范围</button></div>
        {preview.status}
        {preview.data && <MaintenancePlan {...preview.data} />}
      </>}
      {committing && <Toggle title={adoption ? "确认按指定前版采用所选结果" : "确认更新虚拟选择"} value={confirmed} onChange={confirm} />}
      {method === "work" && <small>后台运行会按预算计量。进度只提供定位，领取需另外核权。</small>}
      <div className="row">
        <button className="primary" disabled={unsafe || task.busy || preview.busy}><Play />
          {method === "query" ? "运行临时查询" : method === "evaluate" ? "执行求值" :
            method === "work" ? job.task ? "继续维护" : "提交后台任务" : "确认登记虚拟选择"}
        </button>
      </div>
      {task.status}
      {!!needs.inputs.length && <details>
        <summary>本次输入与字段要求</summary>
        {needs.inputs.map((s, i) => <p key={i}>{sourceName(s.source)} · {s.paths.map(pathName).join("、") || "按计算关系核定"}</p>)}
      </details>}
    </form>
    {result && ("taskRef" in result ? <div className="notice">
      <strong>任务已受理 · 第 {result.runNumber} 次运行</strong>
      <Ref name="任务引用" value={result.taskRef} /><Ref name="运行引用" value={result.runRef} />
      <Raw title="受理回执" data={result} />
    </div> : "dataset" in result ? <div className="notice">
      <strong>虚拟选择已登记</strong>
      <p>生效于 {result.adoptedAt}。本次只登记读取规则，实际内容在读取时确定。</p>
      <Ref name="数据集" value={result.dataset} /><Ref name="虚拟选择" value={result.selection} />
      <Ref name="虚拟内容版" value={result.content} />
      <Ref name="要求修订" value={result.requirement} />
      <Ref name="登记决定" value={result.decision} />
    </div> : <EvaluationResult api={api} verify={verify} result={result} locate={locate} />)}
  </>;
}
