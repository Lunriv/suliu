import { type Client, coverage } from "./api";
import { Box, Values } from "./forms";
import { canProfile, CompareSelections, type ProfileLink } from "./profile";
import { Counts, QualityTrail, qualityLabels, type Summary } from "./quality";
import { Count, Ref, useTask } from "./ui";

type Version = {
  selection: string; content: string; modelRevision: string; adoptedAt: string;
  oldestReceipt: string | null; newestReceipt: string | null; coverage: string; members: number | null;
  requirement: string; judgment: string | null; quality: Summary | null; verdict: string | null;
};
type Impact = { items: { taskRef: string; runRef: string; port: string }[]; truncated: boolean };
type Changes = {
  dataset: string; scopeKey: string | null; asOf: string; current: Version; previous: Version | null;
  memberDelta: number | null; modelChanged: boolean | null; qualityComparable: boolean;
  impact?: Impact; refreshed?: Impact;
};

function Selection({ api, title, version: v }: { api: Client; title: string; version: Version }) {
  return <section className="notice" aria-label={title}>
    <div className="row">
      <h3>{title}</h3>
      <Count>{v.members == null ? "成员数未知" : v.members + " 项"} · {coverage[v.coverage]}</Count>
    </div>
    <p>采用时间 · {v.adoptedAt}</p>
    <p>最早接收 · {v.oldestReceipt ?? "无可核实时间"}<br />最近接收 · {v.newestReceipt ?? "无可核实时间"}</p>
    <Ref name="采用选择" value={v.selection} />
    <Ref name="内容版" value={v.content} />
    <details>
      <summary>模型与质量依据</summary>
      <Ref name="模型修订" value={v.modelRevision} />
      <Ref name="质量要求修订" value={v.requirement} />
      {v.judgment && <Ref name="质量判断" value={v.judgment} />}
    </details>
    <strong>{v.verdict ? qualityLabels[v.verdict] ?? v.verdict : "未提供质量判断"}</strong>
    {v.quality && <>
      <small>适用用途 · {v.quality.purpose}</small>
      <Counts value={v.quality} />
    </>}
    <QualityTrail api={api} start={{kind:"selection", ref:v.selection}} />
  </section>;
}

function Runs({ title, value }: { title: string; value: Impact }) {
  return <section className="entry-main" aria-label={title}>
    <h3>{title} <Count>{value.items.length} 项{value.truncated && " · 已截断"}</Count></h3>
    {!value.items.length && !value.truncated && <p>本次范围内没有可见记录。</p>}
    {value.items.map((entry, i) => <div key={i} className="input-trail">
      <strong>输出端 · {entry.port}</strong>
      <Ref name="任务引用" value={entry.taskRef} />
      <Ref name="运行引用" value={entry.runRef} />
    </div>)}
  </section>;
}

export function DatasetChanges({ api, dataset, scopeKey, compareProfiles }: ProfileLink & {
  api: Client; dataset?: string; scopeKey?: string;
}) {
  const report = useTask<Changes>();
  const data = report.data;
  return <div className="studio stack">
    <form className="entry-main" onChange={report.clear} onSubmit={(e) => {
      e.preventDefault();
      const f = Values(e.currentTarget);
      report.run(() => api.call("inspect_changes", {
        scopeKey: f.maybe("scopeKey"), selection: f.maybe("selection"), previous: f.maybe("previous"),
      }, f.text("dataset")));
    }}>
      <h2>比较数据集变化</h2>
      <p>比较同一分区的两次采用。留空时查看当前选择与前一次选择。正式供应单独切换。</p>
      <div className="fields">
        <Box name="dataset" title="数据集引用" value={dataset} />
        <Box name="scopeKey" title="数据集分区（按需）" value={scopeKey} optional />
      </div>
      <div className="fields">
        <Box name="selection" title="本次采用选择（可选）" optional />
        <Box name="previous" title="对照采用选择（可选）" optional />
      </div>
      <div><button className="primary" disabled={report.busy}>核查变化</button></div>
    </form>
    {report.status}
    {data && <>
      <section className="entry-main">
        <div className="row">
          <h3>{data.scopeKey ? "分区 · " + data.scopeKey : "数据集整体"}</h3>
          <small>核查时间 · {data.asOf}</small>
        </div>
        <Ref name="数据集" value={data.dataset} />
        {data.previous ? <div className="row start">
          <Count>成员变化 · {data.memberDelta == null ? "待核" : (data.memberDelta > 0 ? "+" : "") + data.memberDelta}</Count>
          {data.modelChanged != null && <Count>{data.modelChanged ? "模型修订变化" : "沿用模型修订"}</Count>}
          <strong>{data.qualityComparable ? "质量口径可比"
            : !data.current.quality || !data.previous.quality ? "缺少质量观测，无法比较" : "质量口径不可直接比较"}</strong>
        </div> : <p>本次未提供对照版本，无法计算变化。</p>}
      </section>
      <div className="comparison">
        <Selection api={api} title="本次选择" version={data.current} />
        {data.previous && <Selection api={api} title="对照选择" version={data.previous} />}
      </div>
      {data.previous && data.modelChanged === false && canProfile(api) &&
        <CompareSelections api={api} dataset={data.dataset} scopeKey={data.scopeKey} current={data.current}
          previous={data.previous} compareProfiles={compareProfiles} />}
      {(data.impact || data.refreshed) && <>
        <p>按输出端核查维护任务。仍依赖对照版时列出最近运行，已更新时列出采用新结果的运行。可在「运行与反馈 → 任务」按引用查证。</p>
        <div className="comparison">
          {data.impact && <Runs title="仍依赖对照版的任务" value={data.impact} />}
          {data.refreshed && <Runs title="已按本次选择更新的任务" value={data.refreshed} />}
        </div>
      </>}
    </>}
  </div>;
}
