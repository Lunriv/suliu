import { useState } from "react";
import { type Client, type Descriptor, type Path, coverage } from "./api";
import { Choice, Integer, List, PathInput, Toggle, type Options } from "./controls";
import { Box, Operation, PickOne } from "./forms";
import { ReportTable, Rows } from "./records";
import { type WorkspaceProps, Delivery } from "./results";
import { type Terms, TermsFields, OptionalTerms, newTerms, levels } from "./terms";
import { Count, Raw, Ref, useTask } from "./ui";

const materials: Options = { receipt: "签收", use: "实际使用", outcome: "效果", correction: "更正" };
const status: Options = { active: "生效中", paused: "已暂停", ended: "已终止", expired: "已到期" };

type Contract = { deliveryRef: string; versions: string[]; members: number; level: string };
type Materials = { items: { materialRef: string; position: number; kind: string }[] };
type Impact = { items: { taskRef: string; runRef: string; port: string }[]; truncated: boolean };
type Material = {
  materialRef: string; kind: string; deliveryRef?: string;
  feedback?: { commitment: string; verified: string[]; missing: string[] };
  previous?: string; assessment?: string; impact?: Impact;
};
type Review = Material & { action: string; adoption?: { content: string; selection: string; memberCount: number } };
type MaterialStatus = Material & { status: string; reviewedAt?: string; selectionRef?: string; refreshed?: Impact };
const materialStates: Options = { pending: "待核实", verified: "已核实", rejected: "已拒绝", adopted: "已采用" };

function Effects({ title, data }: { title: string; data: Impact }) {
  return <details>
    <summary>{title} · {data.items.length} 项{data.truncated && " · 仅显示部分"}</summary>
    {data.items.map((item) => <div className="notice" key={item.runRef + ":" + item.port}>
      <strong>{item.port}</strong>
      <Ref name="任务引用" value={item.taskRef} />
      <Ref name="运行引用" value={item.runRef} />
    </div>)}
  </details>;
}

function MaterialReport({ api, verify, data, title }: WorkspaceProps & { data: Review | MaterialStatus; title: string }) {
  return <section className="panel">
    <h2>{materials[data.kind]} · {title}</h2>
    <Ref name="材料引用" value={data.materialRef} />
    {"reviewedAt" in data && data.reviewedAt && <p>复核时间 · {data.reviewedAt}</p>}
    {data.deliveryRef && <Delivery api={api} verify={verify} id={data.deliveryRef} />}
    {data.feedback && <p>已核 · {data.feedback.verified.map((s) => levels[s]).join("、") || "暂无"}　
      缺口 · {data.feedback.missing.map((s) => levels[s]).join("、") || "暂无"}</p>}
    {data.previous && <Ref name="原采用选择" value={data.previous} />}
    {data.assessment && <Ref name="更正评估" value={data.assessment} />}
    {"adoption" in data && data.adoption && <>
      <Ref name="采用内容" value={data.adoption.content} />
      <Ref name="采用选择" value={data.adoption.selection} />
    </>}
    {"selectionRef" in data && data.selectionRef && <Ref name="采用选择" value={data.selectionRef} />}
    {data.impact && <Effects title="受影响的维护任务" data={data.impact} />}
    {"refreshed" in data && data.refreshed && <Effects title="已更新的维护任务" data={data.refreshed} />}
    <Raw title="原决定与影响" data={data} />
  </section>;
}
type Item = { position: number; path: Path };
const blankItem = (): Item => ({ position: 0, path: [""] });

export function Feedback({ api, verify }: WorkspaceProps) {
  const options: Options = {};
  if (api.permits(["review_feedback", "bindFeedback"])) options.bind = "补登记回传约定";
  if (api.permits(["submit_feedback", "attachMaterials"])) options.stage = "登记材料";
  if (api.permits(["review_feedback", "inspectMaterial"])) options.inspect = "查证材料";
  if (api.permits(["review_feedback", "reviewMaterial"])) Object.assign(options, {
    verify: "核实材料", reject: "拒绝材料", adopt: "采用更正",
  });
  const [mode, setMode] = useState(Object.keys(options)[0]);
  const [terms, setTerms] = useState(newTerms);
  const [items, setItems] = useState<Item[]>([blankItem()]);
  const selector = <Choice title="反馈操作" options={options} value={mode} onChange={(next) => {
    setMode(next); setTerms(newTerms());
  }} />;
  if (mode === "bind") return <Operation<Contract> key={mode} api={api} once button="确认补登记" watch={terms}
    request={(f) => ({ action: ["review_feedback", "bindFeedback"], path: { id: f.text("id") }, args: { terms } })}
    result={(data) => <section className="panel">
      <h2>{levels[data.level]} <Count>{data.members} 项</Count></h2>
      <Delivery api={api} verify={verify} id={data.deliveryRef} />
      {data.versions.map((v) => <Ref name="实发版本" key={v} value={v} />)}
    </section>}>
    {selector}
    <small>仅补登记原交付已有的外部约定。新交付请在领取前填写。</small>
    <Box name="id" title="原交付引用" />
    <TermsFields value={terms} onChange={setTerms} />
  </Operation>;
  if (mode === "stage") return <Operation<Materials> key={mode} api={api} once button="登记已接收材料" watch={items}
    request={(f) => ({ action: ["submit_feedback", "attachMaterials"], path: { id: f.text("id") }, args: { items } })}
    result={(data) => <section className="panel">
      <h2>已登记 · 待核实</h2>
      {data.items.map((item) => <Ref key={item.materialRef} name={materials[item.kind] + " · 位置 " + item.position} value={item.materialRef} />)}
    </section>}>
    {selector}
    <Box name="id" title="材料提交引用" />
    <List title="材料位置" min={1} value={items} onChange={setItems} create={blankItem}>
      {(item, change) => <div className="fields">
        <Integer title="成员位置（从 0 开始）" required value={item.position} onChange={(n) => change({ ...item, position: n ?? 0 })} />
        <PathInput title="材料路径" value={item.path} onChange={(path) => change({ ...item, path })} />
      </div>}
    </List>
  </Operation>;
  if (mode === "inspect") return <Operation<MaterialStatus> key={mode} api={api} button="查证材料状态"
    request={(f) => ({ action: ["review_feedback", "inspectMaterial"], path: { id: f.text("id") } })}
    result={(data) => <MaterialReport api={api} verify={verify} data={data} title={materialStates[data.status] ?? data.status} />}>
    {selector}
    <Box name="id" title="材料引用" />
  </Operation>;
  return <Operation<Review> key={mode} api={api} once button={"确认" + options[mode]} danger={mode === "reject"}
    request={(f) => ({ action: ["review_feedback", "reviewMaterial"], path: { id: f.text("id") }, args: {
      action: mode, basis: f.text("basis"),
      candidate: mode === "adopt" ? {
        requirement: f.text("requirement"), modelRevision: f.text("model"), expectedSelection: f.text("previous"),
        correction: f.text("correction"), scopeKey: f.maybe("scopeKey"), basis: f.text("adoptBasis"),
        approval: f.checked("approval") ? "inline" : undefined,
      } : undefined,
    } })}
    result={(data) => <MaterialReport api={api} verify={verify} data={data} title={options[data.action] + "已完成"} />}>
    {selector}
    <div className="fields">
      <Box name="id" title="材料引用" />
      <Box name="basis" title="复核依据" />
    </div>
    {mode === "adopt" && <>
      <div className="fields">
        <Box name="correction" title="更正提交引用" />
        <Box name="previous" title="预期采用选择" />
        <Box name="requirement" title="采用要求修订" />
        <Box name="model" title="解释模型修订" />
        <Box name="scopeKey" title="适用分区" optional />
        <Box name="adoptBasis" title="采用依据" />
      </div>
      {api.has("approve_quality") && <label><input type="checkbox" name="approval" />本次一并批准质量</label>}
      <label><input type="checkbox" required />确认采用已核实的更正</label>
    </>}
  </Operation>;
}

type Cursor = {
  partition: string; firstChange: number; nextRead: number; nextReceipt: number; nextUse: number;
  receiptGaps: number[]; useGaps: number[]; nextGap?: number;
};
type Progress = {
  subscriptionRef: string; generation: number; baselineRef: string; status: string; partitions: Cursor[];
};
type Batch = {
  subscriptionRef: string; generation: number; partition: string; position: number; nextPosition: number;
  change: string; selection: string; deliveryRef: string; baselineRef: string; recipient: string; encoding: Record<string, string>;
  output: { port: string; descriptor: Descriptor; result: Record<string, unknown>[]; coverage: string };
};

function gaps(positions: number[]) {
  const spans = [];
  for (let i = 0; i < positions.length; i++) {
    const start = positions[i];
    while (positions[i + 1] === positions[i] + 1) i++;
    spans.push(start === positions[i] ? String(start) : `${start} 至 ${positions[i]}`);
  }
  return spans.join("、") || "本页无";
}

function Position({ api, data }: { api: Client; data: Progress }) {
  const query = useTask<Progress>();
  const page = query.data ?? data;
  const inspect = api.permits(["subscribe", "inspectSubscription"]);
  function load(partition?: string, gapFrom?: number) {
    query.run(() => api.call<Progress>(["subscribe", "inspectSubscription"],
      { generation: data.generation, partition, gapFrom }, { id: data.subscriptionRef }));
  }
  return <section className="panel">
    <h2>{status[page.status] ?? page.status} <Count>第 {page.generation} 代</Count></h2>
    <Ref name="订阅引用" value={data.subscriptionRef} />
    <Ref name="本代基准" value={data.baselineRef} />
    {query.status || (page.partitions.length ? <>
      <p>签收和使用进度分别显示从零起首个未核实的位置。未约定回传时，无需补交材料。</p>
      <ReportTable columns={["分区", "起始变更", "下次读取", "签收进度", "使用进度", "签收缺口", "使用缺口"]}
        rows={page.partitions.map((p) => [
          p.partition, p.firstChange, p.nextRead, p.nextReceipt, p.nextUse,
          gaps(p.receiptGaps), gaps(p.useGaps),
        ])} />
      {page.partitions.map((p) => p.nextGap != null && <p key={p.partition}>
        {p.partition} 还有未列出的缺口。
        {inspect && <button type="button" onClick={() => load(p.partition, p.nextGap)}>
          从位置 {p.nextGap} 继续查看
        </button>}
      </p>)}
    </> : <p>本次只返回订阅状态。</p>)}
    {inspect && !query.busy && (query.data || query.status || !page.partitions.length) &&
      <button type="button" onClick={() => load()}>重查本代进度</button>}
  </section>;
}

export function SubscribeForm({ api, plan }: { api: Client; plan: { inputs: object[]; projection: object[] } }) {
  const [rebase, setRebase] = useState(false);
  const [terms, setTerms] = useState<Terms>();
  return <details className="studio">
    <summary>按本次端口订阅或重建基准</summary>
    <Operation<Progress> api={api} button={rebase ? "确认重建基准" : "按此组合订阅"} once watch={[plan, terms]}
      request={(f) => rebase
        ? { action: ["subscribe", "changeSubscription"], path: { id: f.text("id") }, args: {
          action: "rebase", generation: f.int("generation"), plan, basis: f.text("basis"),
        } }
        : { action: ["subscribe", "subscribe"], args: {
          mode: "replace", plan, endsAt: f.text("end"), terms,
        } }}
      result={(data) => <Position api={api} data={data} />}>
      <p>每个端口独立推进，先领基准，再逐次领取完整替换。</p>
      {api.permits(["subscribe", "changeSubscription"]) && <Toggle title="重建已有订阅基准" value={rebase} onChange={setRebase} />}
      {rebase ? <div className="fields">
        <Box name="id" title="订阅引用" /><Box name="generation" title="原代次" min={1} /><Box name="basis" title="重建依据" />
      </div> : <>
        <Box name="end" title="订阅截止时间" placeholder="带时区的时间" />
        <OptionalTerms title="约定回传" value={terms} onChange={setTerms} />
      </>}
    </Operation>
  </details>;
}

export function Subscription({ api, verify }: WorkspaceProps) {
  const options: Options = {};
  const snapshot = api.branch("subscribe", "subscription");
  if (api.permits(["subscribe", "inspectSubscription"])) options.inspect = "查询进度";
  if (snapshot) options.snapshot = "领取基准快照";
  if (api.permits(["subscribe", "pullSubscription"])) options.pull = "领取分区变化";
  if (api.permits(["review_feedback", "acknowledgeSubscription"])) options.receipt = "核实回执";
  if (api.permits(["subscribe", "changeSubscription"])) Object.assign(options, { pause: "暂停", resume: "恢复", end: "终止" });
  const [mode, setMode] = useState(Object.keys(options)[0]);
  return <Operation<Progress | Batch> key={mode} api={api} button={options[mode]} once={mode !== "inspect"} danger={mode === "end"}
    request={(f) => {
      const path = { id: f.text("id") };
      const generation = f.int("generation");
      const basis = f.text("basis");
      switch (mode) {
        case "inspect": return { action: ["subscribe", "inspectSubscription"], path, args: {
          generation, partition: f.maybe("partition"),
        } };
        case "snapshot": {
          if (!snapshot) throw new Error("当前范围未开放基准快照");
          return { action: snapshot, args: {
            kind: "subscription", subscriptionRef: f.text("id"), baselineRef: f.text("baseline"),
            generation, partition: f.text("partition"),
          } };
        }
        case "pull": return { action: ["subscribe", "pullSubscription"], path, args: {
          generation, partition: f.text("partition"), position: f.int("position"),
        } };
        case "receipt": return { action: ["review_feedback", "acknowledgeSubscription"], path, args: {
          materialRef: f.text("material"), basis,
        } };
        default: return { action: ["subscribe", "changeSubscription"], path, args: { generation, action: mode, basis } };
      }
    }}
    result={(data) => "deliveryRef" in data ? <section className="panel">
      <h2>{data.change === "snapshot" ? "基准快照" : "完整替换"} <Count>{data.partition} · 位置 {data.position}</Count></h2>
      <p>接收方 {data.recipient} · 第 {data.generation} 代 · 下个位置 {data.nextPosition} · {coverage[data.output.coverage]} · {data.output.result.length} 项</p>
      <Rows descriptor={data.output.descriptor} rows={data.output.result} encoding={data.encoding} />
      <Ref name="本代基准" value={data.baselineRef} />
      <Ref name="原供应选择" value={data.selection} />
      <Delivery api={api} verify={verify} id={data.deliveryRef} />
    </section> : <Position api={api} data={data} />}>
    {api.permits(["subscribe", "subscribe"]) && <p>新建订阅和重建基准请在数据探索的正式供应中选择端口。</p>}
    <div className="fields">
      <Choice title="订阅操作" value={mode} options={options} onChange={setMode} />
      <Box name="id" title="订阅引用" />
      {mode !== "receipt" && <Box name="generation" title="代次" min={1} optional={mode === "inspect"} placeholder="留空查看最新代" />}
      {["pull", "snapshot", "inspect"].includes(mode) && <Box name="partition" title="分区" optional={mode === "inspect"}
        placeholder={mode === "inspect" ? "留空查看所有分区" : undefined} />}
      {mode === "snapshot" && <Box name="baseline" title="本代基准引用" />}
      {mode === "pull" && <Box name="position" title="变化位置" min={1} />}
      {mode === "receipt" && <Box name="material" title="已接收材料引用" />}
      {!["inspect", "pull", "snapshot"].includes(mode) && <Box name="basis" title="处理依据" />}
    </div>
    {mode === "end" && <label><input type="checkbox" required />确认终止该订阅</label>}
  </Operation>;
}

type Alert = {
  eventId: string; occurredAt: string; eventType: string;
  target: { kind: string; ref: string }; acknowledgedAt?: string;
};
export function Notifications({ api }: { api: Client }) {
  const [mode, setMode] = useState("inspect");
  const options: Options = {};
  if (api.permits(["subscribe", "inspectNotification"])) options.inspect = "查看最近通知";
  if (api.permits(["subscribe", "acknowledgeNotification"])) options.confirm = "确认收到通知";
  return <Operation<Alert> key={mode} api={api} button={options[mode]} once={mode === "confirm"}
    request={(f) => {
      const kind = f.text("kind"), ref = f.text("ref");
      return mode === "inspect" ? { action: ["subscribe", "inspectNotification"], args: { kind, target: ref } }
        : { action: ["subscribe", "acknowledgeNotification"], path: { id: f.text("event") },
          args: { target: { kind, ref }, basis: f.text("basis") } };
    }}
    result={(event) => <section className="panel">
      <h2>供应选择变化</h2>
      <Ref name="通知编号" value={event.eventId} />
      <Ref name="供应目标" value={event.target.ref} />
      <p>发生于 {event.occurredAt}　{event.acknowledgedAt ? "确认于 " + event.acknowledgedAt : "尚未确认"}</p>
    </section>}>
    <p>确认通知只记录提示已送达，数据领取和签收另行核实。</p>
    <div className="fields">
      <Choice title="通知操作" value={mode} onChange={setMode} options={options} />
      <PickOne name="kind" title="供应类型" options={{ dataset: "数据集", product: "产品", asset: "资产" }} />
      <Box name="ref" title="供应目标引用" />
      {mode === "confirm" && <>
        <Box name="event" title="通知编号" />
        <Box name="basis" title="确认依据" />
      </>}
    </div>
  </Operation>;
}
