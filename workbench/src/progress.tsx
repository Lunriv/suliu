import { type Client, coverage } from "./api";
import { Box } from "./forms";
import { Count, Field, Pager, Ref, useTask, type Page } from "./ui";

const modes = { cursor: "来源游标", manifest: "清单分段", snapshot: "快照分段" };
const states = { confirmed: "已连续确认", waiting: "等待前段", incomplete: "尚未核实完整", conflict: "位置冲突" };
type Interval = { start: number | string; end: number | string };
export type SourceScope = { source: string; bindingRevision: number; generation: string; partition: string };
type Progress = SourceScope & Page<Interval & {
  submission: string; receivedAt: string;
  coverage: string; state: keyof typeof states;
}> & {
  mode: keyof typeof modes | null; confirmedThrough: number | string; resumeCursor: string[] | null;
  gaps: Interval[]; gapsTruncated: boolean;
};

export function sourceScope(form: FormData): SourceScope {
  return {
    source: String(form.get("ref")), bindingRevision: Number(form.get("version")),
    generation: String(form.get("generation")), partition: String(form.get("partition")),
  };
}

export function segmentFrom(form: FormData) {
  const mode = form.get("segmentMode");
  if (!mode) return;
  return {
    mode, generation: form.get("generation"), partition: form.get("partition"),
    start: form.get("start"), end: form.get("end"),
    before: form.get("before") ? JSON.parse(String(form.get("before"))) : undefined,
    after: form.get("after") ? JSON.parse(String(form.get("after"))) : undefined,
  };
}

function Partition({ initial }: { initial?: SourceScope }) {
  return <div className="grid">
    <Box name="generation" title="来源代次" value={initial?.generation} />
    <Box name="partition" title="来源分区" value={initial?.partition} />
  </div>;
}

export function BatchScope({ mode, select }: { mode: string; select?: (mode: string) => void }) {
  return <>
    {select && <Field title="提交方式">
      <select name="segmentMode" aria-label="提交方式" value={mode} onChange={(e) => select(e.target.value)}>
        <option value="">普通批次</option>
        {Object.entries(modes).map(([key, title]) => <option key={key} value={key}>{title}</option>)}
      </select>
    </Field>}
    <div className="grid">
      <Field title="预期成员数">
        <input name="count" inputMode="numeric" pattern="0|[1-9][0-9]*" />
      </Field>
      <Field title={mode ? "可信送达编号" : "可信送达编号（可选）"}>
        <input name="key" required={!!mode} />
      </Field>
    </div>
    {mode && <div className="notice">
      <strong>分段接收</strong>
      <small>来源须支持可信送达编号。位置从 0 开始，结束位置不含在本段中。预期成员数留空时，覆盖待核，连续进度不会前移。请勿填写连接地址或凭据。</small>
      <Partition />
      <div className="grid">
        <Field title="起始位置"><input required name="start" inputMode="numeric" pattern="0|[1-9][0-9]*" /></Field>
        <Field title="结束位置（不含）"><input required name="end" inputMode="numeric" pattern="[1-9][0-9]*" /></Field>
      </div>
      {mode === "cursor" && <>
        <small>按原顺序填写游标字符串数组。首段留空前一游标，其余段必须填写。</small>
        <div className="grid">
          <Box name="before" title="前一游标" optional placeholder="首段留空" />
          <Box name="after" title="本段结束游标" placeholder='["…"]' />
        </div>
      </>}
      <small>同时提交变化声明时，请使用相同的来源代次。</small>
    </div>}
  </>;
}

export function SourceProgress({ api, initial }: { api: Client; initial?: SourceScope }) {
  const task = useTask<Progress>();
  const page = task.data;
  function load({ source, bindingRevision, generation, partition }: SourceScope, cursor?: string) {
    task.run(() => api.call("inspect_source_progress", { bindingRevision, generation, partition, cursor, limit: 8 }, source));
  }
  return <div className="studio stack">
    <form className="stack" onChange={task.clear} onSubmit={(e) => {
      e.preventDefault();
      load(sourceScope(new FormData(e.currentTarget)));
    }}>
      <h2>核对连续接收</h2>
      <div className="grid">
        <Box name="ref" title="来源引用" value={initial?.source} />
        <Box name="version" title="绑定版本" value={initial?.bindingRevision} min={1} />
      </div>
      <Partition initial={initial} />
      <div className="row">
        <small>仅检查这个来源分区的接收进度，采用和正式供应需另外核对。</small>
        <button className="primary" disabled={task.busy}>查接收进度</button>
      </div>
    </form>
    {task.status}
    {page && <>
      <div className="notice">
        <div className="row">
          <h3>下一连续位置 · {page.confirmedThrough}</h3>
          {page.mode && <Count>{modes[page.mode]}</Count>}
        </div>
        <p>代次 {page.generation} · 分区 {page.partition} · 绑定版本 {page.bindingRevision}</p>
        {page.resumeCursor && <p>续接游标 <code>{JSON.stringify(page.resumeCursor)}</code></p>}
        {page.gaps.length
          ? <p>缺段 · {page.gaps.map((g) => "[" + g.start + ", " + g.end + ")").join("、")}
            {page.gapsTruncated && " · 仅列出最早的缺段"}</p>
          : <p>{page.mode ? "当前已知范围内未报告缺段。" : "此范围还没有分段记录。"}</p>}
      </div>
      {page.items.map((part) => <div key={part.submission} className="segment-row">
        <div className="row">
          <strong>[{part.start}, {part.end}) · {states[part.state]}</strong>
          <small>{coverage[part.coverage]} · {part.receivedAt}</small>
        </div>
        <Ref name="提交引用" value={part.submission} />
      </div>)}
      <Pager name="分段" page={page} load={(cursor) => load(page, cursor)} />
    </>}
  </div>;
}
