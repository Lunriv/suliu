import { useState } from "react";
import { type Client, type SupplyTarget } from "./api";
import { type Change, Choice, Integer, List, Text, Toggle } from "./controls";
import { Count, Raw, Ref, useTask } from "./ui";

type Pin = {
  port?: string;
  content: string;
  virtual: boolean;
  representation?: string;
  retainUntil?: string;
};
type Prepared = {
  manifest: { release: string; items: Pin[] };
  missing: Record<string, string[]>;
};
type Selected = {
  selection: string; effectiveAt: string; effectiveUntil?: string;
  number: number; decision: string; approval: string; manifest: Prepared["manifest"];
};
type Quality = { content: string; approval: string };
const labels = { dataset: "数据集", asset: "组合资产", product: "数据产品" };
const gaps: Record<string, string> = {
  approval_required: "质量批准", quality_failed: "质量未通过",
  independent_copy_required: "独立保存", rule_inapplicable: "适用规则",
};
const blank = (): Pin => ({ content: "", virtual: false });

function Component({ value, onChange, named }: { value: Pin; onChange: Change<Pin>; named: boolean }) {
  const edit = (patch: Partial<Pin>) => onChange({ ...value, ...patch });
  return <div className="entry-main">
    <div className="fields">
      {named && <Text title="组成端口" required value={value.port} onChange={(port) => edit({ port })} />}
      <Text title={value.virtual ? "虚拟内容版" : "确定内容版"} value={value.content} required
        onChange={(content) => edit({ content })} />
      <Toggle title="按虚拟规则供应" value={value.virtual}
        onChange={(virtual) => edit({ virtual, representation: undefined, retainUntil: undefined })} />
    </div>
    {value.virtual ? <small>以指定规则在读取时取值，本组成不固定物理副本。</small> :
      <details>
        <summary>副本与保留期限</summary>
        <div className="fields">
          <Text title="指定副本引用" value={value.representation} onChange={(s) => edit({ representation: s || undefined })} />
          <Text title="副本保留至" value={value.retainUntil} required={!!value.representation}
            placeholder="带时区的时间" onChange={(s) => edit({ retainUntil: s || undefined })} />
        </div>
      </details>}
  </div>;
}

export function Publication({ api }: { api: Client }) {
  const candidate = useTask<Prepared>();
  const selected = useTask<Selected>();
  const [ref, setRef] = useState("");
  const [prev, setPrev] = useState("");
  const [recipient, setRecipient] = useState("");
  const [key, setKey] = useState("");
  const [until, setUntil] = useState("");
  const [approval, setApproval] = useState("");
  const [target, setTarget] = useState<SupplyTarget>({ kind: "dataset", ref: "" });
  const [version, setVersion] = useState<number>();
  const [pins, setPins] = useState<Pin[]>([blank()]);
  const [reviews, setReviews] = useState<Quality[]>([]);
  const named = target.kind !== "dataset";
  const ready = target.ref && key && recipient && pins.every((p) => p.content && (!p.representation || p.retainUntil)) &&
    (!named || (version && version > 0 && pins.every((p) => p.port) && new Set(pins.map((p) => p.port)).size === pins.length));
  const valid = !!(key && recipient && ref && approval);
  const mayPrepare = api.permits(["prepare_release", "prepareRelease"]);
  const maySelect = api.permits(["select_release", "selectRelease"]);
  const mayVerify = api.permits(["verify_release", "verifyRelease"]);
  const missing = Object.values(candidate.data?.missing ?? {}).flat();

  function reset() {
    candidate.clear();
    selected.clear();
    setRef("");
    setReviews([]);
  }
  function prepare() {
    reset();
    candidate.run(() => api.call(["prepare_release", "prepareRelease"], {
      candidate: {
        target: named ? { ...target, version } : target,
        supply: { key, recipient, validUntil: until || undefined }, expectedSelection: prev || null, items: pins,
      },
    }), (data) => setRef(data.manifest.release));
  }
  function select() {
    selected.run(async () => {
      if (reviews.some((r) => !r.content || !r.approval) || new Set(reviews.map((r) => r.content)).size !== reviews.length)
        throw new Error("每条质量批准均需对应一个不同的内容版");
      return api.call(["select_release", "selectRelease"], {
        expectedSelection: prev || null, approval, quality: Object.fromEntries(reviews.map((r) => [r.content, r.approval])),
      }, { id: ref });
    });
  }
  return <section className="panel stack studio">
    <h2>发布与核查</h2>
    <fieldset className="stack" disabled={candidate.busy || selected.busy}>
      <div className="fields">
        <Text title="服务范围键" value={key} required onChange={(v) => { reset(); setKey(v); }} />
        <Text title="接收方" value={recipient} required onChange={(v) => { reset(); setRecipient(v); }} />
        <Text title="预期前次供应选择" value={prev} placeholder="首次供应留空" onChange={(v) => { reset(); setPrev(v); }} />
      </div>
      {mayPrepare && <>
        <div className="fields">
          <Choice title="供应对象" value={target.kind} options={labels}
            onChange={(kind) => { reset(); setTarget({ kind, ref: "" }); setVersion(undefined); setPins([blank()]); }} />
          <Text title={labels[target.kind] + "引用"} value={target.ref} required
            onChange={(v) => { reset(); setTarget({ ...target, ref: v }); }} />
          {named && <Integer title="对象版号" min={1} required value={version} onChange={(v) => { reset(); setVersion(v); }} />}
          <Text title="供应有效至（可选）" value={until} placeholder="带时区的时间" onChange={(v) => { reset(); setUntil(v); }} />
        </div>
        {named ?
          <List title="供应组成" value={pins} min={1} onChange={(v) => { reset(); setPins(v); }} create={blank}>
            {(pin, change) => <Component value={pin} onChange={change} named />}
          </List> :
          <Component value={pins[0]} named={false} onChange={(v) => { reset(); setPins([v]); }} />}
        <div><button disabled={!ready || !!candidate.data} onClick={prepare}>准备发布候选</button></div>
        {candidate.status}
        {candidate.data && <div className="notice">
          <Ref name="候选清单" value={candidate.data.manifest.release} />
          {candidate.data.manifest.items.map((pin, i) => <p key={i}>
            {pin.port || "数据集"} · {pin.virtual ? "虚拟规则" : "固定内容"} · {pin.content}
          </p>)}
          <p>{missing.length ? "待补条件 · " + missing.map((v) => gaps[v] ?? v).join("、") : "准备时无缺项，供应以正式选择为准。"}</p>
          <Raw data={candidate.data} title="候选依据" />
        </div>}
      </>}
      {(maySelect || mayVerify) && <>
        <div className="fields">
          <Text title="发布清单引用" value={ref} required onChange={(v) => { reset(); setRef(v); }} />
          <Text title="核准依据" value={approval} required onChange={(v) => { selected.clear(); setApproval(v); }} />
        </div>
        {maySelect && <details>
          <summary>按内容版补充质量批准</summary>
          <List title="质量批准" value={reviews} onChange={(v) => { selected.clear(); setReviews(v); }}
            create={() => ({
              content: candidate.data?.manifest.items.find((item) => !reviews.some((r) => r.content === item.content))?.content ?? "",
              approval: "",
            })}>
            {(row, change) => <div className="fields">
              <Text title="对应内容版" value={row.content} onChange={(content) => change({ ...row, content })} />
              <Text title="质量批准引用" value={row.approval} onChange={(v) => change({ ...row, approval: v })} />
            </div>}
          </List>
        </details>}
        <div className="row start">
          {maySelect && <button className="primary" disabled={!valid || !!selected.data} onClick={select}>确认供应选择</button>}
          {mayVerify && <button disabled={!valid} onClick={() => selected.run(() => api.call(["verify_release", "verifyRelease"], {
            scopeKey: key, recipient, expectedSelection: prev || "first", approval,
          }, { id: ref }))}>核查原选择</button>}
        </div>
      </>}
    </fieldset>
    {selected.status}
    {selected.data && <div className="notice">
      <h3>第 {selected.data.number} 次选择 <Count>{selected.data.manifest.items.length} 项</Count></h3>
      <Ref name="已记录供应选择" value={selected.data.selection} />
      <p>生效于 {selected.data.effectiveAt}{selected.data.effectiveUntil && " · 截至 " + selected.data.effectiveUntil}</p>
      <Raw title="选择依据" data={selected.data} />
    </div>}
  </section>;
}
