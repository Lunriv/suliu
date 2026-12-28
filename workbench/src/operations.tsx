import { useState } from "react";
import { ArrowRight } from "lucide-react";
import { ApiError, type Client, reasonText } from "./api";
import { type Options, Choice, Text } from "./controls";
import { Box, Facts, Operation, PickOne, Values, clearConfirmation, type Request } from "./forms";
import type { CalculationLink } from "./calculate";
import { ReportTable } from "./records";
import { type WorkspaceProps, ResultLookup } from "./results";
import { Count, Empty, Field, Raw, Ref, Tabs, useTask } from "./ui";
import { Feedback, Notifications, Subscription } from "./feedback";
import { Recompute, inactive, statuses, type Ticket } from "./replay";

const outcomes: Options = { ...statuses, produced: "已生成", reused: "已复用", interrupted: "执行中断" };
const types = { evaluate: "单次计算", maintain: "持续维护" };
const objectives = { handoff_us: "交接耗时（微秒）", response_bytes: "响应大小（字节）" };
const clock = "带时区的时间";

type History = {
  items: {
    runRef: string; runNumber: number; status: string; registeredAt: string; finishedAt: string | null;
    portCount: number; confirmed: number; reused: number; attempts: number;
    usage: { unit: string; reserved: string; actual: string; pending: number }[];
  }[];
  nextBefore: number | null;
};

function RunHistory({ api, task, inspect }: { api: Client; task: Ticket; inspect: (id: string) => void }) {
  const report = useTask<History>();
  const action = ["inspect_work", "listWorkRuns"] as const;
  if (!api.permits(action)) return null;
  const load = (before?: number) =>
    report.run(() => api.call(action, { before, limit: 8 }, task.taskRef));
  const page = report.data;
  return <div className="entry-main">
    <div className="row">
      <button type="button" disabled={report.busy} onClick={() => load()}>
        {page ? "刷新运行历史" : "查看运行历史"}
      </button>
      {page && <small>按整次运行计，已结算用量不含待结算部分。</small>}
    </div>
    {report.status}
    {page?.items.map((item) => <div key={item.runRef} className="input-trail">
      <div className="row">
        <strong>第 {item.runNumber} 次运行 · {statuses[item.status]}</strong>
        {item.runRef === task.runRef ? <Count>正在查看</Count>
          : api.permits(["inspect_work", "inspectRun"]) &&
            <button type="button" onClick={() => inspect(item.runRef)}>核查第 {item.runNumber} 次运行</button>}
      </div>
      <Ref name="运行引用" value={item.runRef} />
      <div className="row start">
        <small>受理 · {item.registeredAt}</small>
        {item.finishedAt && <small>结束 · {item.finishedAt}</small>}
      </div>
      <p>已确认 {item.confirmed} / {item.portCount} 个输出 · 复用 {item.reused} 个 · 执行尝试 {item.attempts} 次</p>
      {!item.usage.length && <small>没有计量依据。</small>}
      {item.usage.map((u) => <p key={u.unit}>
        {units[u.unit] ?? u.unit} · 预留 {u.reserved} · 已结算 {u.actual}
        {u.pending > 0 && " · 待结算 " + u.pending + " 笔"}
      </p>)}
    </div>)}
    {page?.nextBefore != null && <button type="button" onClick={() => load(page.nextBefore!)}>更早的运行</button>}
  </div>;
}

function TaskDetails({ api, verify, task, select, port, inspect }: WorkspaceProps & {
  task: Ticket; select: (ref: string) => void; port?: string; inspect: (id: string) => void;
}) {
  return <section className="panel">
    <div className="row">
      <h2>{types[task.action]} <Count>第 {task.runNumber} 次运行</Count></h2>
      <strong>{statuses[task.status] ?? task.status}</strong>
    </div>
    <Ref name="任务引用" value={task.taskRef} />
    <Ref name="运行引用" value={task.runRef} />
    {port && <small>仅查输出端「{port}」。状态、续做与停止针对整次运行。</small>}
    <p>受理 · {task.acceptedAt}{task.deadline && "　期限 · " + task.deadline}</p>
    {task.requestedAt && <p>停止请求 · {task.requestedAt}{task.stopped === true && " · 已停止"}</p>}
    {task.reason && <p className="warning">{reasonText(task.reason)} · {task.reason}</p>}
    {!!task.remaining?.length && <p>尚未完成 · {task.remaining.join("、")}</p>}
    {task.outputs?.map((item) => <div key={item.port} className="notice">
      <div className="row">
        <strong>{item.port} · {item.available ? "当前可用" : inactive[item.unavailableReason ?? "unavailable"]}
          {item.reused && " · 已复用"}</strong>
        {item.available && item.resultRef &&
          <button type="button" onClick={() => select(item.resultRef!)}>核对结果权限 <ArrowRight /></button>}
      </div>
      {item.resultRef && <Ref name="结果引用" value={item.resultRef} />}
      {item.selectionRef && <Ref name="采用选择" value={item.selectionRef} />}
      <p>有效期至 · {item.expiresAt}</p>
      {task.action === "maintain" && <Recompute api={api} verify={verify} runRef={task.runRef} output={item} />}
    </div>)}
    {!!task.attempts?.length && <details>
      <summary>执行尝试与消耗 · {task.attempts.length} 次</summary>
      {task.attempts.map((item) => <div key={item.attemptRef} className="input-trail">
        <div className="row">
          <strong>{item.port} <Count>{item.outcome ? outcomes[item.outcome] ?? reasonText(item.outcome) : "待定"}</Count></strong>
          <span>{item.reserved == null ? "未计量" : <>
            {item.unit && (units[item.unit] ?? item.unit)} · 预留 {item.reserved} · 实耗 {item.actual ?? "待结算"}
          </>}</span>
        </div>
        <div className="row start"><small>认领 · {item.claimedAt}</small><small>完成 · {item.finishedAt ?? "待定"}</small></div>
        {item.reserved != null && <Ref name="计量工作引用" value={item.attemptRef} />}
      </div>)}
    </details>}
    <Raw title="查证详情" data={task} />
    <RunHistory api={api} task={task} inspect={inspect} />
  </section>;
}

function Tasks({ api, verify, calculate }: WorkspaceProps & CalculationLink) {
  const inspect = api.permits(["inspect_work", "inspectWork"]);
  const searches: Options = {};
  if (inspect) searches.task = "任务引用";
  if (api.permits(["inspect_work", "inspectRun"])) searches.run = "运行引用";
  if (api.permits(["inspect_work", "findWork"])) searches.key = "原委托键";
  const [result, select] = useState("");
  const [lookup, setLookup] = useState(Object.keys(searches)[0] ?? "");
  const [id, setId] = useState("");
  const [port, setPort] = useState("");
  const [action, setAction] = useState("evaluate");
  const [edit, setEdit] = useState("");
  const [data, setData] = useState<Ticket>();
  const report = useTask<Ticket>((error) => {
    if (error.status !== 409) { setData(undefined); setEdit(""); }
  });
  function clear() { report.clear(); select(""); setEdit(""); setData(undefined); }
  const lookupAction = ["inspect_work", lookup === "run" ? "inspectRun" : "inspectWork"] as const;
  const canSelectPort = lookup !== "key" && api.acceptsQuery(lookupAction, "port");
  const canRefresh = inspect && (!port || api.acceptsQuery(["inspect_work", "inspectWork"], "port"));
  function request({ action, args, path }: Request) {
    if (report.busy) return;
    if (action[0] === "inspect_work") clear();
    select("");
    const byPort = action[0] === "inspect_work" && api.acceptsQuery(action, "port");
    report.run(async () => {
      try {
        return await api.call<Ticket>(action, byPort && port ? { port } : args, path);
      } catch (error) {
        if (byPort && !port && error instanceof ApiError && error.reason === "response_limit")
          throw new Error(error.message + "。请按任务或运行引用，填写一个确切的输出端名后再查。");
        throw error;
      }
    }, (next) => { setData(next); setEdit(""); });
  }
  const mutations: Options = { "": "请选择操作" };
  const open = !data || ["queued", "running", "deferred"].includes(data.status);
  if (open && api.permits(["register_work", "resumeWork"])) mutations.resume = "续做原运行";
  if (open && api.permits(["cancel_work", "cancelWork"])) mutations.cancel = "停止原运行";
  if ((!data || (!open && data.action === "evaluate")) && api.permits(["register_work", "repeatWork"])) mutations.repeat = "独立复算";
  return <div className="stack">
    {Object.keys(searches).length > 0 && <form className="panel" onSubmit={(e) => {
      e.preventDefault();
      request(lookup === "key"
        ? { action: ["inspect_work", "findWork"], args: { action, workKey: id } }
        : { action: lookupAction, path: { id } });
    }}>
      <h2>任务进度</h2>
      <div className="fields">
        <Choice title="查找方式" options={searches} value={lookup} onChange={(v) => { clear(); setId(""); setPort(""); setLookup(v); }} />
        {lookup === "key" && <Choice title="原任务类型" value={action} options={types} onChange={(s) => { clear(); setAction(s); }} />}
        <Text title={searches[lookup]} required value={id} onChange={(s) => { clear(); setId(s); }} />
        {canSelectPort && <Text title="输出端名（可选）" value={port} onChange={(s) => { clear(); setPort(s); }} />}
      </div>
      <div className="row start">
        <button className="primary" disabled={report.busy}>查证进度</button>
        {canRefresh && data && <button type="button" disabled={report.busy}
          onClick={() => request({ action: ["inspect_work", "inspectWork"], path: { id: data.taskRef } })}>查看最近运行</button>}
      </div>
    </form>}
    {report.status}
    {data && <TaskDetails key={data.runRef} api={api} verify={verify} task={data} select={select}
      port={data.outputs && !data.attempts ? port : undefined} inspect={(ref) => {
        setLookup("run");
        setId(ref);
        request({ action: ["inspect_work", "inspectRun"], path: { id: ref } });
      }} />}
    {data && !data.outputs && canRefresh && <small>当前是受理回执。选择“查看最近运行”可查{port ? "指定端的输出引用" : "输出引用和实际消耗"}。</small>}
    {result && <ResultLookup key={result} api={api} verify={verify} initial={result}
      rebind={api.has("evaluate") ? (ref) => calculate({ tab: "编辑计算", result: ref }) : undefined}
      rebindCall={api.permits(["call", "describeCalculation"])
        ? (ref) => calculate({ tab: "调用修订", result: ref }) : undefined} />}
    {Object.keys(mutations).length > 1 && (data || !inspect) && <form className="panel" onSubmit={(e) => {
      e.preventDefault();
      if (!edit || !Object.hasOwn(mutations, edit)) return;
      const f = Values(e.currentTarget);
      const taskRef = data?.taskRef ?? f.text("id");
      const runRef = data?.runRef ?? f.text("run");
      const path = { id: taskRef };
      request(edit === "cancel"
        ? { action: ["cancel_work", "cancelWork"], args: { runRef, basis: f.text("basis") }, path }
        : edit === "resume"
          ? { action: ["register_work", "resumeWork"], args: { runRef }, path }
          : { action: ["register_work", "repeatWork"], args: { expectedRun: runRef, expiresAt: f.text("expires"), deadline: f.maybe("deadline") }, path });
    }}>
      <fieldset className="stack" disabled={report.busy}>
      <Choice title="后续操作" value={edit} options={mutations} onChange={(value) => { report.clear(); setEdit(value); }} />
      {edit && <div className="stack" key={edit}>
        {!data && <div className="fields"><Box name="id" title="任务引用" /><Box name="run" title="运行引用" /></div>}
        {edit === "cancel" && <Box name="basis" title="停止依据" />}
        {edit === "repeat" && <div className="fields">
          <Box name="expires" title="新结果保留至" placeholder={clock} />
          <Box name="deadline" title="执行期限" optional placeholder={clock} />
        </div>}
        <button className={edit === "cancel" ? "danger" : "primary"}>确认{mutations[edit]}</button>
      </div>}
      </fieldset>
    </form>}
    {!report.status && !data && <Empty>查证使用已有任务或运行引用。新任务在清洗与转换中选择后台执行。</Empty>}
  </div>;
}

type Balance = {
  budgetRef: string; kind: string; unit: string; subject?: string; startsAt: string; endsAt: string;
  revision: number; ceiling: string; settled: string; pending: string; available: string; maxConcurrency?: number;
};
const units: Options = { evaluations: "求值次数", observations: "观察条数" };
type Usage = {
  workRef: string; requestRef: string; kind: "evaluation" | "exploration"; reservedAt: string;
  units: { unit: string; reserved: string; actual: string | null; settledAt: string | null; basis: string | null }[];
};

function UsageCard({ api, initial }: { api: Client; initial: Usage }) {
  const [data, setData] = useState<Usage>();
  const [hidden, setHidden] = useState(false);
  const submit = useTask<Usage>((error) => { if (error.status !== 409) setHidden(true); });
  if (hidden) return submit.status;
  const entry = data ?? initial;
  const pending = entry.units.filter((item) => item.actual == null);
  return <section className="panel">
    <h2>{entry.kind === "evaluation" ? "任务用量" : "探索用量"} <Count>待结算 {pending.length} 项</Count></h2>
    <Ref name="计量工作引用" value={entry.workRef} />
    <Ref name="原请求排查号" value={entry.requestRef} />
    <p>预留时间 · {entry.reservedAt}</p>
    <ReportTable columns={["单位", "预留", "实耗", "结算时间", "依据"]}
      rows={entry.units.map((item) => [
        units[item.unit] ?? item.unit, item.reserved, item.actual ?? "待结算", item.settledAt ?? "—", item.basis ?? "—",
      ])} />
    {pending.length > 0 && api.permits(["manage_budget", "settleUsage"]) &&
      <form key={JSON.stringify(pending.map((item) => item.unit))} onChange={(e) => {
        clearConfirmation(e); submit.clear();
      }} onSubmit={(e) => {
        e.preventDefault();
        const f = Values(e.currentTarget);
        submit.run(async () => {
          const actual = Object.fromEntries(pending.flatMap(({ unit }) => {
            const amount = f.text("used-" + unit);
            return amount ? [[unit, amount]] : [];
          }));
          if (!Object.keys(actual).length) throw new Error("请填写至少一项已核实的实际用量");
          return api.call(["manage_budget", "settleUsage"], { actual, basis: f.text("basis") }, { id: entry.workRef });
        }, setData);
      }}>
        <fieldset className="stack" disabled={submit.busy}>
          <small>只填写已核实的实耗。留空的单位继续保留预留量。</small>
          <div className="fields">
            {pending.map(({ unit }) => <Box key={unit} name={"used-" + unit} title={(units[unit] ?? unit) + "实耗"} optional />)}
            <Box name="basis" title="结算依据" />
          </div>
          <label><input type="checkbox" required />已核对预留范围和实耗依据</label>
          <div><button className="primary">确认结算</button></div>
        </fieldset>
      </form>}
    {submit.status}
  </section>;
}

function Budgets({ api }: { api: Client }) {
  const [mode, setMode] = useState("inspect");
  const [kind, setKind] = useState("evaluation");
  const create = mode === "create", inspect = mode === "inspect";
  const options: Options = {};
  if (api.permits(["manage_budget", "inspectBudget"])) options.inspect = "查看余额";
  if (api.permits(["manage_budget", "setBudget"])) options.create = "设定预算";
  if (api.permits(["manage_budget", "adjustBudget"])) options.adjust = "调整预算";
  if (api.permits(["manage_budget", "inspectUsage"])) options.usage = "查计量工作";
  if (api.permits(["manage_budget", "findUsage"])) options.find = "按请求查用量";
  const selector = <Choice title="预算操作" value={mode} onChange={setMode} options={options} />;
  if (mode === "usage" || mode === "find") return <Operation<Usage | { items: Usage[] }> key={mode} api={api}
    button="查证用量" request={(f) => mode === "usage"
      ? { action: ["manage_budget", "inspectUsage"], path: { id: f.text("id") } }
      : { action: ["manage_budget", "findUsage"], args: { requestRef: f.text("id") } }}
    result={(result) => {
      const items = "items" in result ? result.items : [result];
      return items.length ? items.map((item) => <UsageCard key={item.workRef} api={api} initial={item} />)
        : <Empty>未查到对应的用量记录。</Empty>;
    }}>
    {selector}
    <Box name="id" title={mode === "usage" ? "计量工作引用" : "原请求排查号"} />
  </Operation>;
  return <Operation<Balance> key={mode} api={api} button={options[mode]} once={!inspect}
    request={(f) => {
      const path = { id: f.text("id") };
      if (inspect) return { action: ["manage_budget", "inspectBudget"], path };
      const limits = { ceiling: f.text("ceiling"), maxConcurrency: f.int("maxConcurrency"), basis: f.text("basis") };
      return create ? { action: ["manage_budget", "setBudget"], args: {
        ...limits, kind, unit: f.text("unit"), subject: f.maybe("subject"),
        startsAt: f.text("startsAt"), endsAt: f.text("endsAt"),
      } } : { action: ["manage_budget", "adjustBudget"], path, args: { ...limits, expectedRevision: f.int("previous") } };
    }}
    result={(data) => <section className="panel">
      <h2>{data.kind === "evaluation" ? "任务额度" : "探索额度"} · {units[data.unit] ?? data.unit} <Count>第 {data.revision} 版</Count></h2>
      <Ref name="预算引用" value={data.budgetRef} />
      <p>{data.startsAt} 至 {data.endsAt}</p>
      <Facts values={{ ceiling: data.ceiling, settled: data.settled, pending: data.pending, available: data.available, max: data.maxConcurrency }}
        labels={{ ceiling: "上限", settled: "已结算", pending: "待结算", available: "可用", max: "并发上限" }} />
    </section>}>
    {selector}
    <div className="fields">
      {!create && <Box name="id" title="预算引用" />}
      {create && <>
        <Choice title="预算类型" value={kind} onChange={setKind} options={{ evaluation: "计算任务", exploration: "主动探索" }} />
        <PickOne title="单位" name="unit" options={kind === "evaluation" ? { evaluations: "求值次数" } : units} />
        <Box name="subject" title="限定责任主体" optional />
        <Box name="startsAt" title="起始时间" placeholder={clock} />
        <Box name="endsAt" title="结束时间" placeholder={clock} />
      </>}
      {mode === "adjust" && <Box name="previous" title="预期前版" min={1} />}
      {!inspect && <>
        <Box name="ceiling" title="额度上限" />
        <Box name="maxConcurrency" title="并发上限" min={1} optional={!create || kind !== "exploration"} />
        <Box name="basis" title="预算依据" />
      </>}
    </div>
  </Operation>;
}

type Metrics = { samples: number; members: number; totalBytes: number; p95HandoffUs: number; p95ResponseBytes: number };
type Comparison = {
  changeRef: string; objective: keyof typeof objectives; status: string; finding: string; after?: string;
  ceiling: number; exitResponsible: string; limitations: string[];
  baseline: Metrics; candidate: Metrics; observation?: Metrics;
};
const findings: Options = { unchanged: "未观察到变化", improved: "改善", regressed: "退化", above_limit: "超过上限" };
const reviews: Options = { reviewed: "已评审", observing: "观察中", closed: "已结案", exit_required: "待退出", exited: "已退出" };
const metrics: Record<keyof Metrics, string> = {
  samples: "样本", members: "成员", totalBytes: "总字节",
  p95HandoffUs: "耗时 95 分位（微秒）", p95ResponseBytes: "响应 95 分位（字节）",
};

function Samples({ name, title }: { name: string; title: string }) {
  return <Field title={title}><textarea rows={4} name={name} required placeholder="每行一个交付引用" /></Field>;
}
function Changes({ api }: { api: Client }) {
  const [mode, setMode] = useState("inspect");
  const options: Options = {};
  if (api.permits(["review_change", "inspectChange"])) options.inspect = "查看评审";
  if (api.permits(["review_change", "createChange"])) options.create = "比较两组交付";
  if (api.permits(["review_change", "reviewChange"])) Object.assign(options, { adopt: "记录采用", exit: "记录退出", observe: "补充观察" });
  return <Operation<Comparison> key={mode} api={api} button={options[mode]} once={mode !== "inspect"}
    request={(f) => {
      const path = { id: f.text("id") };
      const basis = f.text("basis");
      if (mode === "inspect") return { action: ["review_change", "inspectChange"], path };
      if (mode === "create") return { action: ["review_change", "createChange"], args: {
        objective: f.text("objective"), ceiling: f.int("ceiling"), observationMs: f.int("observationMs"), basis,
        baseline: f.lines("baseline"), candidate: f.lines("candidate"), limitations: f.lines("limitations"),
      } };
      return { action: ["review_change", "reviewChange"], path, args: {
        action: mode, basis, selection: f.maybe("selection"), observations: f.lines("observations"),
      } };
    }}
    result={(data) => <section className="panel">
      <h2>{reviews[data.status] ?? data.status} <Count>{findings[data.after ?? data.finding] ?? data.finding}</Count></h2>
      <Ref name="评审引用" value={data.changeRef} />
      <p>{objectives[data.objective]} · 上限 {data.ceiling}　退出责任方 · {data.exitResponsible}</p>
      <div className="scroll">
        <table className="comparison">
          <thead><tr><th>指标</th><th>基线</th><th>候选</th>{data.observation && <th>观察</th>}</tr></thead>
          <tbody>{(Object.keys(metrics) as (keyof Metrics)[]).map((key) => <tr key={key}>
            <td>{metrics[key]}</td><td>{data.baseline[key]}</td><td>{data.candidate[key]}</td>
            {data.observation && <td>{data.observation[key]}</td>}
          </tr>)}</tbody>
        </table>
      </div>
      <p>比较限制 · {data.limitations.join("、")}</p>
      <Raw title="评审依据与原决定" data={data} />
    </section>}>
    <Choice title="改进评审" value={mode} options={options} onChange={setMode} />
    {mode !== "create" && <Box name="id" title="评审引用" />}
    {mode === "create" && <>
      <div className="fields">
        <PickOne name="objective" title="比较指标" options={objectives} />
        <Box name="ceiling" title="指标上限" min={1} />
        <Box name="observationMs" title="观察期（毫秒）" min={1} />
      </div>
      <div className="grid">
        <Samples name="baseline" title="基线实发" /><Samples name="candidate" title="候选实发" />
      </div>
      <Field title="比较限制"><textarea required name="limitations" placeholder="每行一项" rows={2} /></Field>
    </>}
    {mode === "observe" && <Samples name="observations" title="观察期实发" />}
    {(mode === "adopt" || mode === "exit") && <Box name="selection" title="实际供应选择" />}
    {mode !== "inspect" && <Box name="basis" title="评审依据" />}
  </Operation>;
}

function tabs(api: Client) {
  return [
    ...(["inspect_work", "cancel_work", "register_work"].some(api.has) ? ["任务"] : []),
    ...(api.has("manage_budget") ? ["预算"] : []),
    ...(["submit_feedback", "review_feedback"].some(api.has) ? ["回传与更正"] : []),
    ...(api.has("subscribe") || api.permits(["review_feedback", "acknowledgeSubscription"]) ? ["连续供应"] : []),
    ...(api.has("subscribe") ? ["变化通知"] : []),
    ...(api.has("review_change") ? ["改进评审"] : []),
  ];
}
export const canOperate = (api: Client) => tabs(api).length > 0;
export function Operations(props: WorkspaceProps & CalculationLink) {
  const { api } = props;
  const choices = tabs(api);
  const [tab, setTab] = useState(choices[0]);
  return <div className="stack studio">
    <Tabs active={tab} choices={choices} select={setTab} />
    {tab === "任务" && <Tasks {...props} />}
    {tab === "预算" && <Budgets api={api} />}
    {tab === "回传与更正" && <Feedback {...props} />}
    {tab === "连续供应" && <Subscription {...props} />}
    {tab === "变化通知" && <Notifications api={api} />}
    {tab === "改进评审" && <Changes api={api} />}
  </div>;
}
