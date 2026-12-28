import { useLayoutEffect, useState } from "react";
import { type Client, type Path, coverage, pathName } from "./api";
import { type Scalar } from "./calculation";
import { Choice, List, PathInput, Paths, ScalarInput, Text, Toggle, type Options } from "./controls";
import { Box, Facts, Operation, PickOne, type Request } from "./forms";
import { type FindingInput, FindingCalculation } from "./finding";
import { canProfile, FixedQuestion, profile, ProfileComparison, SelectedVersions,
  type FollowUp, type Profile, type ProfileEntry } from "./profile";
import { ReportTable } from "./records";
import { Delivery, type WorkspaceProps } from "./results";
import { Search, SearchSpace, useObservation } from "./search";
import { Count, Empty, Raw, Ref, Tabs } from "./ui";

const methods: Options = {
  describe: "描述统计", frequency: "频次分布", trend: "时间趋势",
  anomaly: "异常候选", contribution: "变化贡献",
};
const statistics = { mean: "均值", median: "中位数", minimum: "最小值", maximum: "最大值", sum: "总和" };
const facts: Options = {
  ...statistics, q1: "下四分位数", q3: "上四分位数", change: "变化量", unknownOrder: "次序未知",
  positive: "正向贡献", negative: "负向贡献", residual: "残差", reference: "基准总量", current: "本期总量",
  referenceCount: "基准条数", currentCount: "本期条数", unassigned: "未分配", comparison: "对照值",
  rows: "记录", observed: "有效观测", missing: "缺席", null: "显式空", unknownTime: "时间未知",
  outsideWindow: "窗口外", observations: "观察条数", evaluations: "求值次数",
  minimumSupport: "最少观测", referenceMissing: "基准缺席",
};
const messages: Options = {
  supported: "支持", refuted: "反驳", inconclusive: "证据不足",
  repeat: "重复观察", not_required: "无独立性要求", awaiting: "等待复验",
  unproven: "独立性待证", isolated: "已核独立", overlap: "观察范围重叠",
  authorized_slice_only: "仅代表已获准的观察范围", incomplete_input: "输入覆盖不全",
  missing_observations: "存在缺失观测", no_causal_inference: "不能据此推断因果",
  no_observations: "没有有效观测", outlier_candidates_only: "仅列异常候选",
  observed_times_only: "仅含实际观测时点", unknown_order: "时间次序不完全确定",
  insufficient_time_points: "观测时点不足", missing_comparison: "比较期缺少观测",
  complete_observations: "完整观察", independent_confirmation: "独立确认", complete_confirmation: "完整复验材料",
  exploratory_only: "仅供探索", no_comparable_history: "缺少可比历史",
  no_testable_direction: "暂无可核实方向", confirmation_already_seen: "复验材料已被使用",
  budget_missing: "缺少预算", budget_exhausted: "可用额度不足", load_high: "当前负载较高",
  candidate_screened: "已筛查候选", new_counterevidence: "出现新反证", claim_rechecked: "已重审原主张",
  equivalent_material: "材料等价", no_new_evidence: "没有新增证据", independent_check_complete: "独立核验完成",
  insufficient_evidence: "证据不足", capacity_available: "有可用运行容量", budget_available: "预算可用",
  new_slice_or_method: "获得新切面或改用新方法", pending: "待核实", active: "当前有效",
  historical: "历史版本", expired: "已到期", review_required: "须复核", withdrawn: "已撤销",
  observed: "已观察", deferred: "已延期", stopped: "已停止",
  coverage: "覆盖", mean_shift: "均值偏移", mean_median_gap: "均值与中位数差异", category_profile: "类别分布",
  composition_change: "构成变化", offsetting_contributions: "组间变化抵消", time_coverage: "时间覆盖", claim_review: "主张重审",
  insufficient_support: "有效观测不足", reference_window: "与基准窗口比较", new_numeric_slice: "新数值切面",
  new_category_slice: "新类别切面", new_time_slice: "新时间切面", single_extreme: "单个极端值影响",
  equal_centers: "中心一致", direction_persists: "排除极端值后方向保持", direction_not_robust: "方向不稳健",
  insufficient_after_exclusion: "排除后样本不足", denominator_change: "分母变化", equal_denominators: "分母一致",
  opposite_group_movements: "分组变化方向相反", totals_reconciled: "合计已核平", window_closure_unproven: "时间窗口完整性待核",
  no_eligible_fields: "当前没有适用字段", eligible_definition: "出现可用的字段定义",
  work_pending: "已有同范围的工作尚未结算", usage_reconciled: "完成用量核对",
  fixed_measurement: "此项观察已固定", different_question: "改用其他问题",
  materialized_slice_required: "需先固定实际内容", retained_result: "改用已保留的结果",
  no_verified_feedback: "暂无核实的回传证据", no_delivery_selected: "未指定实际交付",
  judgment_not_supplied: "未交付全部必要判断", delivery_unconfirmed: "交付范围未确认",
};
const message = (name: string) => Object.hasOwn(messages, name) ? messages[name] : name;

type Decision = {
  questionRef?: string; claimRef?: string; assessmentRef?: string; verdict?: string;
  independence?: string; independentWindows?: number; observedGroups?: number; missingEvidence?: string[];
};
function Judgment({ data }: { data: Decision }) {
  return <div className="notice">
    <strong>{data.verdict && message(data.verdict)}{data.independence && " · " + message(data.independence)}</strong>
    {data.independentWindows != null && <p>独立确认窗口 {data.independentWindows}
      {data.observedGroups != null && " · 观察组 " + data.observedGroups}</p>}
    {!!data.missingEvidence?.length && <p>待补证据 · {data.missingEvidence.map(message).join("、")}</p>}
    {data.questionRef && <Ref name="问题引用" value={data.questionRef} />}
    {data.claimRef && <Ref name="主张引用" value={data.claimRef} />}
    {data.assessmentRef && <Ref name="判断引用" value={data.assessmentRef} />}
  </div>;
}

type Measurement = Decision & {
  method: string; measure: Path; coverage: string; grain: string; unit?: string;
  limitations: string[]; counts: Record<string, number>; deliveryRef: string;
  result: Record<string, unknown> & {
    meanFraction?: { numerator: string; denominator: string };
    frequencies?: { value: Scalar; count: number }[];
    series?: { time: string; count: number; mean: string }[];
    groups?: { kind: string; value?: Scalar; reference: string; current: string; change: string }[];
    fences?: string[]; outliers?: { record: number; value: string }[];
  };
};

function Measured({ data, api, verify }: WorkspaceProps & { data: Measurement }) {
  const result = data.result;
  const values = Object.fromEntries(Object.entries(result).filter(([key]) => Object.hasOwn(facts, key)));
  const rows: (string | number)[][] = [];
  let headings: string[] = [];
  if (result.frequencies) {
    headings = ["取值", "次数"];
    for (const row of result.frequencies) rows.push([row.value === "" ? "空字符串" : String(row.value), row.count]);
  } else if (result.series) {
    headings = ["时点", "次数", "均值"];
    for (const row of result.series) rows.push([row.time, row.count, row.mean]);
  } else if (result.groups) {
    headings = ["分组", "基准", "本期", "变化量"];
    for (const row of result.groups) rows.push([
      row.kind === "missing" ? "缺席" : row.kind === "null" ? "显式空" : String(row.value),
      row.reference, row.current, row.change,
    ]);
  } else if (result.outliers) {
    headings = ["记录位置", "取值"];
    for (const row of result.outliers) rows.push([row.record, row.value]);
  }
  return <section className="panel">
    <div className="row">
      <h2>{methods[data.method] ?? data.method} <Count>{coverage[data.coverage]}</Count></h2>
      <span>{pathName(data.measure)} · {data.grain}{data.unit && " · " + data.unit}</span>
    </div>
    <Facts values={data.counts} labels={facts} />
    {data.verdict && <Judgment data={data} />}
    <Facts values={values} labels={facts} />
    {result.meanFraction && <p>精确均值 · {result.meanFraction.numerator} / {result.meanFraction.denominator}</p>}
    {result.fences && <p>异常判断边界 · {result.fences.join(" 至 ")}</p>}
    {rows.length > 0 && <ReportTable columns={headings} rows={rows} />}
    <p>{data.limitations.map(message).join(" · ")}</p>
    <Delivery api={api} verify={verify} id={data.deliveryRef} />
    <Raw title="实际输入、方法及证据" data={data} />
  </section>;
}

function Analyze({ api, verify }: WorkspaceProps) {
  const source = useObservation(api, "观察对象", true);
  const extra = useObservation(api, "复验材料");
  const [method, setMethod] = useState("describe");
  const [measure, setMeasure] = useState<Path>([""]);
  const [by, setBy] = useState<Path>([""]);
  const [period, setPeriod] = useState<Path>([""]);
  const [baseline, setBaseline] = useState<Scalar>("");
  const [current, setCurrent] = useState<Scalar>("");
  const [window, setWindow] = useState<Path>();
  const [criterion, setCriterion] = useState(false);
  const [identity, setIdentity] = useState<Path>();
  const compare = method === "contribution";
  const group = compare || method === "trend";
  const decision = method === "describe" && criterion;
  const confirmation = decision && source.value.target.kind !== "result" && identity;
  return <Operation<Measurement> api={api} button="计算并查看" watch={[source.value, source.filter, extra.value, measure, method, by, period, window, identity]}
    request={(f) => ({ action: ["analyze", "analyze"], args: {
      inputs: [source.resolve()], method, measure, by: group ? by : undefined,
      filter: confirmation ? undefined : source.filter,
      comparison: compare ? { path: period, reference: baseline, current } : undefined,
      window: window ? { path: window, start: f.text("start"), end: f.text("end") } : undefined,
      criterion: decision ? {
        statistic: f.text("statistic"), direction: f.text("direction"), threshold: f.text("threshold"),
        minimumSupport: f.int("minimumSupport"), independentBy: confirmation || undefined,
      } : undefined,
      confirmation: confirmation ? extra.resolve() : undefined,
    } })}
    result={(data) => <Measured api={api} verify={verify} data={data} />}>
    {source.editor}
    {!confirmation && source.condition}
    <div className="fields">
      <Choice title="分析方法" value={method} options={methods} onChange={setMethod} />
      <PathInput title="观测字段" value={measure} paths={source.paths} onChange={setMeasure} />
      {group && <PathInput title={compare ? "分组字段" : "排序时点"} value={by} paths={source.paths} onChange={setBy} />}
    </div>
    {compare && <>
      <PathInput title="时期字段" paths={source.paths} value={period} onChange={setPeriod} />
      <div className="grid">
        <ScalarInput title="基准期" value={baseline} nullable={false} onChange={setBaseline} />
        <ScalarInput title="本期" value={current} nullable={false} onChange={setCurrent} />
      </div>
    </>}
    <div className="row start">
      <Toggle title="限定时间窗口" value={!!window} onChange={(on) => setWindow(on ? [""] : undefined)} />
      {method === "describe" && <Toggle title="按预定阈值判断" value={criterion} onChange={setCriterion} />}
    </div>
    {window && <div className="fields">
      <PathInput title="时间字段" value={window} paths={source.paths} onChange={setWindow} />
      <Box name="start" title="起始时间（含）" /><Box name="end" title="结束时间（不含）" />
    </div>}
    {decision && <>
      <div className="fields">
        <PickOne title="统计量" name="statistic" options={statistics} />
        <PickOne title="判断方向" name="direction" options={{ above: "高于", below: "低于" }} />
        <Box title="阈值" name="threshold" /><Box title="最少有效观测" name="minimumSupport" min={1} value={1} />
      </div>
      {source.value.target.kind !== "result" &&
        <Toggle title="预留独立复验材料" value={!!identity} onChange={(on) => setIdentity(on ? [""] : undefined)} />}
      {confirmation && <>
        <PathInput title="独立观察单位键" paths={source.paths} value={confirmation} onChange={setIdentity} />
        {extra.editor}
      </>}
    </>}
  </Operation>;
}

function Recheck({ api, verify }: WorkspaceProps) {
  const source = useObservation(api, "复核材料");
  const [more, setMore] = useState(false);
  return <Operation<Measurement> api={api} once button="复核主张" watch={source.value}
    request={(f) => ({ action: ["analyze", "assessClaim"], path: { id: f.text("claim") },
      args: { previous: f.text("previous"), inputs: more ? [source.resolve()] : undefined } })}
    result={(data) => <Measured data={data} api={api} verify={verify} />}>
    <div className="fields"><Box name="claim" title="主张引用" /><Box name="previous" title="前次判断引用" /></div>
    <Toggle title="使用预留的复验材料" value={more} onChange={setMore} />
    {more ? source.editor : <p>只复核原材料，不增加独立观察次数。</p>}
  </Operation>;
}

type Claim = {
  claimRef: string; assessmentRef: string; required: boolean; judgment?: Decision; calculationInput?: FindingInput;
};
type Finding = {
  deliveryRef?: string; findingRef: string; revision: number; issuedAt: string; validUntil?: string;
  decision?: string; currentRevision?: number; status?: string; claims?: Claim[];
};
const stages = { delivered: "实际交付", received: "签收", used: "使用", outcome: "效果回传" };
type FindingValue = {
  findingRef: string; revision: number; currentRevision: number; status: string; adopted: boolean;
  deliveryRef?: string; limitations: string[];
} & Record<keyof typeof stages, "verified" | "unknown">;
const inspectValue = ["analyze", "inspectFindingValue"] as const;

const blank = (): Claim => ({ claimRef: "", assessmentRef: "", required: true });
function Findings({ api, verify }: WorkspaceProps) {
  const choices: Options = {};
  if (api.permits(["analyze", "describeFinding"])) choices.read = "查阅发现";
  if (api.permits(inspectValue)) choices.value = "核查使用与效果";
  if (api.has("analyze") && api.permits(["adopt_finding", "createFinding"])) choices.create = "采纳发现";
  if (api.permits(["adopt_finding", "reviseFinding"])) {
    if (api.has("analyze")) choices.revise = "修订发现";
    choices.withdraw = "撤销发现";
  }
  const [mode, setMode] = useState(Object.keys(choices)[0]);
  const [tracking, setTracking] = useState<Pick<Finding, "findingRef" | "revision" | "deliveryRef">>();
  const [claims, setClaims] = useState<Claim[]>([blank()]);
  const read = mode === "read";
  const withdraw = mode === "withdraw";
  const selector = <Choice title="发现操作" options={choices} value={mode}
    onChange={(next) => { setTracking(undefined); setMode(next); }} />;
  if (mode === "value") return <Operation<FindingValue> key={mode} api={api} button={choices.value}
    request={(f) => ({ action: inspectValue, path: { id: f.text("ref"), rev: f.text("rev") },
      args: { deliveryRef: f.maybe("delivery") } })}
    result={(data) => <section className="panel">
      <h2>第 {data.revision} 版 <Count>{message(data.status)}</Count></h2>
      <p>本版决定 · {data.adopted ? "采纳" : "撤销"}　当前为第 {data.currentRevision} 版</p>
      <Ref name="发现引用" value={data.findingRef} />
      {data.deliveryRef && <Delivery api={api} verify={verify} id={data.deliveryRef} name="核查的交付引用" />}
      <dl className="facts verification">
        {(Object.keys(stages) as (keyof typeof stages)[]).map((key) => <div key={key}>
          <dt>{stages[key]}</dt><dd>{data[key] === "verified" ? "已核实" : "未知"}</dd>
        </div>)}
      </dl>
      {data.outcome === "verified" && <p>已核实效果材料，无法据此判断效果是否为正。</p>}
      <small>{data.limitations.map(message).join(" · ")}</small>
    </section>}>
    {selector}
    <div className="fields">
      <Box name="ref" title="发现引用" value={tracking?.findingRef} />
      <Box name="rev" title="核查版号" min={1} value={tracking?.revision} />
    </div>
    <Box name="delivery" title="实际交付引用（可选）" optional value={tracking?.deliveryRef} />
    <small>留空只查本版采纳与当前状态。指定交付时，签收、使用与效果分别核实，仅限这一笔。</small>
  </Operation>;
  return <Operation<Finding> api={api} key={mode} once={!read} danger={withdraw} button={choices[mode]} watch={claims}
    request={(f): Request => {
      const id = f.text("ref");
      if (read) return { action: ["analyze", "describeFinding"], path: { id, rev: f.text("rev") } };
      const basis = f.text("basis");
      const args = withdraw ? { basis, decision: "withdraw" }
        : { basis, decision: "adopt", claims, validUntil: f.maybe("until") };
      if (mode === "create") return { action: ["adopt_finding", "createFinding"], args };
      return { action: ["adopt_finding", "reviseFinding"], path: { id }, args: { ...args, previous: f.int("rev") } };
    }}
    result={(data) => <section className="panel">
      <h2>第 {data.revision} 版 <Count>{data.status ? message(data.status) : data.decision === "adopt" ? "已采纳" : "已撤销"}</Count></h2>
      <Ref name="发现引用" value={data.findingRef} />
      <p>签发于 {data.issuedAt}{data.validUntil && " · 有效期至 " + data.validUntil}</p>
      {data.deliveryRef && <Delivery api={api} verify={verify} id={data.deliveryRef} name="查阅发现的交付引用" />}
      {choices.value && <div><button type="button" onClick={() => {
        const { findingRef, revision, deliveryRef } = data;
        setTracking({ findingRef, revision, deliveryRef });
        setMode("value");
      }}>
        核查本版后续证据
      </button></div>}
      {data.claims?.map((c) => <div key={c.claimRef}>
        <strong>{c.required ? "必要主张" : "补充主张"}</strong>
        <Judgment data={{ ...c, ...c.judgment }} />
        {read && data.status === "active" && c.calculationInput &&
          <FindingCalculation api={api} verify={verify} input={c.calculationInput} />}
      </div>)}
      <Raw title="采纳依据" data={data} />
    </section>}>
    {selector}
    {mode !== "create" && <div className="fields">
      <Box name="ref" title="发现引用" /><Box name="rev" title={read ? "查阅版号" : "预期前版"} min={1} />
    </div>}
    {!withdraw && !read && <>
      <List title="主张" min={1} value={claims} onChange={setClaims} create={blank}>
        {(c, change) => <div className="fields">
          <Text title="主张引用" value={c.claimRef} required onChange={(claimRef) => change({ ...c, claimRef })} />
          <Text title="判断引用" value={c.assessmentRef} required onChange={(assessmentRef) => change({ ...c, assessmentRef })} />
          <Toggle title="必要主张" value={c.required} onChange={(required) => change({ ...c, required })} />
        </div>}
      </List>
      <Box name="until" title="有效期至（可选）" optional placeholder="带时区的时间" />
    </>}
    {!read && <Box name="basis" title="决定依据" />}
    {withdraw && <label><input type="checkbox" required />确认撤销此发现</label>}
  </Operation>;
}

function ExplorationLimits() {
  return <div className="fields">
    <Box name="support" title="最少有效观测" min={1} value={2} />
    <Box name="max" title="最多候选" min={1} value={3} />
  </div>;
}

function Profiles({ api, verify, follow, entry, reset }: WorkspaceProps & {
  follow: (next: FollowUp) => void; entry?: ProfileEntry; reset: () => void;
}) {
  const source = useObservation(api, "画像对象", true);
  const prior = useObservation(api, "对照切面");
  const [paths, setPaths] = useState<Path[]>([]);
  const [compare, setCompare] = useState(false);
  useLayoutEffect(() => {
    setPaths((previous) => previous.length ? [] : previous);
    setCompare(false);
  }, [source.value.target.kind, source.value.target.ref]);
  const retained = source.value.target.kind === "result";
  const reference = compare && !retained;
  const rules = entry ? { paths: [...entry.defaults, ...entry.explicitPaths], explicitPaths: entry.explicitPaths }
    : source.spec?.operations.find((op) => op.operation === "profile")?.constraints;
  const selected = paths.length ? paths : entry?.defaults;
  const unavailable = (source.spec && !api.permits(profile, source.spec)) ||
    (reference && prior.spec && !api.permits(profile, prior.spec));
  return <Operation<Profile> api={api} button="生成画像" watch={[source.value, prior.value, paths]}
    disabled={unavailable || selected?.length === 0}
    request={(f) => ({ action: profile, args: {
      inputs: [entry?.current ?? source.resolve()], paths: selected,
      reference: entry?.reference ?? (reference ? prior.resolve() : undefined),
      minimumSupport: f.int("support"), maxCandidates: f.int("max"),
    } })}
    result={(data) => <section className="panel">
      <h2>数据画像 · {message(data.state)} {data.current && <Count>{data.questions.length} 个待核问题</Count>}</h2>
      {data.state !== "observed" && <p>{message(data.reason)}。{message(data.reopen)}后可重试。</p>}
      <Facts values={data.cost} labels={facts} />
      {data.explorationRef && <Ref name="探索引用" value={data.explorationRef} />}
      {!!data.workRefs.length && <details>
        <summary>本次新增计量 · {data.workRefs.length} 项</summary>
        {data.workRefs.map((id) => <Ref name="计量工作" key={id} value={id} />)}
      </details>}
      {!!data.limitations.length && <p>{data.limitations.map(message).join(" · ")}</p>}
      {data.deliveryRef && <Delivery api={api} verify={verify} id={data.deliveryRef} />}
      <ProfileComparison data={data} follow={follow} />
      <Raw title="画像依据与统计原文" data={data} />
    </section>}>
    {entry ? <SelectedVersions data={entry} reset={reset} /> : source.editor}
    <Paths title="画像字段" paths={rules?.paths} value={paths} onChange={setPaths} />
    <small>{entry ? "留空时仅使用两端共同开放的默认字段。" : "留空时由平台选取适用字段。"}文本和数组长度须明确指定。
      {!!rules?.explicitPaths?.length && "可测长度 · " + rules.explicitPaths.map(pathName).join("、")}</small>
    {selected?.length === 0 && <p>当前仅有长度字段，请先选择画像字段。</p>}
    {!entry && (retained ? <p>确定结果只支持本次画像。</p> :
      <Toggle title="与另一切面对照" value={compare} onChange={setCompare} />)}
    {reference && prior.editor}
    {unavailable && <p className="warning">输入说明未开放画像，请核对对象与当前范围。</p>}
    <ExplorationLimits />
    <small>画像与主动探索共用预算。问题需要另行核实。</small>
  </Operation>;
}

type Exploration = {
  state: string; reason: string; reopen: string; cost: Record<string, number>;
  explorationRef?: string; workRef?: string; deliveryRef?: string; limitations: string[];
  result: (Record<string, unknown> & { path: Path; kind: string; reason: string; alternative?: string; check?: string })[];
  validation?: Decision;
};
function ExplorationPanel({ api, verify, question, reset }: WorkspaceProps & { question?: FollowUp; reset: () => void }) {
  const source = useObservation(api, "探索对象");
  const prior = useObservation(api, "对照切面");
  const held = useObservation(api, "留出材料");
  const [paths, setPaths] = useState<Path[]>([]);
  const [check, setCheck] = useState(false);
  const [reference, setReference] = useState(false);
  const [confirm, setConfirm] = useState(false);
  return <Operation<Exploration> api={api} button={check ? "按主张重审" : "开始探索"} watch={[source.value, prior.value, held.value, paths]}
    request={(f) => ({ action: "explore", args: { inputs: [question?.current ?? source.resolve()],
      ...(check ? { claimRef: f.text("claim") } : {
        paths: question ? [question.path] : paths.length ? paths : undefined,
        reference: question?.reference ?? (reference ? prior.resolve() : undefined),
        confirmation: confirm ? held.resolve() : undefined, minimumSupport: f.int("support"), maxCandidates: f.int("max"),
      }),
    } })}
    result={(data) => <section className="panel">
      <h2>{message(data.state)} <Count>{data.result.length} 个候选</Count></h2>
      <p>{message(data.reason)} · 再次探索条件为{message(data.reopen)}</p>
      <Facts values={data.cost} labels={facts} />
      {data.explorationRef && <Ref name="探索引用" value={data.explorationRef} />}
      {data.workRef && <Ref name="计量工作" value={data.workRef} />}
      {data.result.map((r, i) => <div className="notice" key={i}>
        <strong>{pathName(r.path)} · {message(r.kind)}</strong>
        <p>{message(r.reason)}{r.alternative && " · 其他可能解释为" + message(r.alternative)}
          {r.check && " · " + message(r.check)}</p>
        <Facts values={Object.fromEntries(Object.entries(r).filter(([key]) => Object.hasOwn(facts, key)))} labels={facts} />
      </div>)}
      {data.validation && <Judgment data={data.validation} />}
      {!!data.limitations?.length && <p>{data.limitations.map(message).join(" · ")}</p>}
      {data.deliveryRef && <Delivery api={api} verify={verify} id={data.deliveryRef} />}
      <Raw title="探索依据与当前缺口" data={data} />
    </section>}>
    {question ? <FixedQuestion data={question} reset={reset} /> : <>
      {source.editor}
      <Toggle title="重审已有主张" value={check} onChange={setCheck} />
    </>}
    {check ? <Box name="claim" title="主张引用" /> : <>
      {!question && <Paths title="探索字段" paths={source.paths} value={paths} onChange={setPaths} />}
      <ExplorationLimits />
      {!question && <Toggle title="与另一切面对照" value={reference} onChange={setReference} />}
      {reference && prior.editor}
      <Toggle title="指定独立核验材料" value={confirm} onChange={setConfirm} />
      {confirm && held.editor}
    </>}
    <small>本次会消耗获准的观测和求值额度。候选仍需核验。</small>
  </Operation>;
}

function choices(api: Client) {
  return [
    ...(api.permits(["search", "query"], api.root, "search") ? ["检索"] : []),
    ...(api.permits(["analyze", "analyze"]) ? ["统计分析"] : []),
    ...(canProfile(api) ? ["数据画像"] : []),
    ...(api.permits(["analyze", "assessClaim"]) ? ["判断复核"] : []),
    ...(api.has("analyze") && api.permits("explore") ? ["主动探索"] : []),
    ...(api.has("adopt_finding") || api.permits(["analyze", "describeFinding"]) || api.permits(inspectValue) ? ["正式发现"] : []),
    ...(api.permits("register_search_space") ? ["向量空间"] : []),
  ];
}

export const canAnalyze = (api: Client) => choices(api).length > 0;
export function Analysis({ initial, ...props }: WorkspaceProps & { initial?: ProfileEntry }) {
  const tabs = choices(props.api);
  const [tab, setTab] = useState(initial ? "数据画像" : tabs[0]);
  const [entry, setEntry] = useState<FollowUp | ProfileEntry | undefined>(initial);
  const reset = () => setEntry(undefined);
  const question = entry && "profileRef" in entry ? entry : undefined;
  if (!tabs.length) return <Empty>当前范围没有可用操作。</Empty>;
  return <div className="stack studio">
    {tabs.length > 1 && <Tabs choices={tabs} active={tab} select={(name) => {
      if (name !== tab) reset();
      setTab(name);
    }} />}
    {tab === "检索" && <Search {...props} />}
    {tab === "向量空间" && <SearchSpace api={props.api} />}
    {tab === "统计分析" && <Analyze {...props} />}
    {tab === "数据画像" && <Profiles {...props} entry={entry && "defaults" in entry ? entry : undefined}
      key={entry ? "fixed" : "manual"} reset={reset} follow={(next) => { setEntry(next); setTab("主动探索"); }} />}
    {tab === "判断复核" && <Recheck {...props} />}
    {tab === "正式发现" && <Findings {...props} />}
    {tab === "主动探索" && <ExplorationPanel {...props} key={question?.profileRef} question={question} reset={reset} />}
  </div>;
}
