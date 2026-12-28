import { useEffect, useState } from "react";
import { Download, Play } from "lucide-react";
import type { ApiError, Client, DownloadedVolume, ResumeBasis, Spec } from "./api";
import { Choice, Integer, Text } from "./controls";
import { type Terms, completeTerms, OptionalTerms } from "./terms";
import { Ref, useTask } from "./ui";

const policy = (spec: Spec) => spec.operations.find((o) => o.operation === "query")?.constraints;
function canDownload(api: Client, spec: Spec) {
  return api.permits(["query", "downloadFile"], spec) && policy(spec)?.fileFormat === "application/json";
}

function SaveVolume({ data, verify }: { data: DownloadedVolume; verify?: (id: string) => void }) {
  const [url, setUrl] = useState("");
  useEffect(() => {
    const link = URL.createObjectURL(data.bytes);
    setUrl(link);
    return () => URL.revokeObjectURL(link);
  }, [data.bytes]);
  const { volume: part, digest, deliveryRef } = data;
  return <div className="notice entry-main">
    <div className="row">
      <strong>卷号 {part.number} · 共 {part.volumeCount} 卷</strong>
      {url && <a href={url} download={deliveryRef + "-" + part.number + ".json"} className="inline">
        <Download />保存本卷
      </a>}
    </div>
    <p>整批 {part.members} 条 · 本卷从位置 {part.start} 起，共 {part.length} 条</p>
    <Ref name="交付引用" value={deliveryRef} />
    {data.verified ? <small>本卷原始字节已与平台摘要核对。</small> :
      <p className="warning">此页面无法校验摘要，使用前请核对本卷原始字节。</p>}
    <details>
      <summary>文件摘要</summary>
      <Ref name="本卷摘要" value={digest} />
      <Ref name="分卷前整份摘要" value={part.documentSha256} />
    </details>
    {verify && <div><button type="button" onClick={() => verify(deliveryRef)}>查证交付</button></div>}
  </div>;
}

type Props = {
  api: Client; spec: Spec; query: object; verify: (ref: string) => void; denied?: (e: ApiError) => void;
};

export function Receive({ ready, busy, run, clear, ...props }: Props & {
  ready: boolean; busy: boolean; run: (body: object) => void; clear: () => void;
}) {
  const { api, query, spec } = props;
  const file = canDownload(api, spec);
  const inline = api.permits(["query", "query"], spec);
  const [format, setFormat] = useState(inline ? "inline" : "file");
  const [feedback, setFeedback] = useState<Terms>();
  if (!inline && !file) return <small>没有可用的领取方式。</small>;
  const runButton = <button type="button" className="primary" disabled={!ready || busy || !completeTerms(feedback)}
    onClick={() => run({ ...query, feedback })}>
    <Play />运行查询
  </button>;
  const offer = inline && format === "inline" && api.canSetTerms(["query", "query"], spec);
  if (!file && !offer) return runButton;
  return <div className="stack studio receive">
    {offer && <OptionalTerms value={feedback} onChange={(next) => { clear(); setFeedback(next); }} />}
    <div className="row lookup">
      {inline && file && <Choice title="接收方式" value={format} options={{ inline: "页面显示", file: "文件领取" }}
        onChange={(next) => { clear(); setFormat(next); setFeedback(undefined); }} />}
      {inline && format === "inline" && runButton}
    </div>
    {format === "file" && (ready ? <FileExchange key={JSON.stringify(query)} {...props} /> : <small>请先配齐查询字段。</small>)}
  </div>;
}

function FileExchange({ api, spec, query, verify, denied }: Props) {
  const constraints = policy(spec);
  const inspect = api.permits(["verify_delivery", "verifyDelivery"], spec);
  const resumable = inspect && constraints?.resume === "confirmed_volumes" && constraints.resumeView === "resume";
  const [members, setMembers] = useState<number>();
  const [delivery, setDelivery] = useState("");
  const [part, setPart] = useState<number>();
  const [feedback, setFeedback] = useState<Terms>();
  const receive = useTask<DownloadedVolume>(denied);
  const basis = useTask<ResumeBasis>((e) => { receive.clear(); denied?.(e); });
  const current = basis.data;
  function reset(id: string) {
    basis.clear();
    receive.clear();
    setPart(undefined);
    setDelivery(id);
  }
  function take(resume?: ResumeBasis & { number: number }) {
    basis.clear();
    const body = resume ? query : { ...query, feedback };
    receive.run(() => api.volume(body, spec, { volumeMembers: members, resume }), (data) => {
      setDelivery(data.deliveryRef);
      setPart(undefined);
    });
  }
  const busy = receive.busy || basis.busy;
  const valid = members == null || (Number.isSafeInteger(members) && members > 0);
  const ready = current && current.confirmed.length > 0 && part != null && Number.isSafeInteger(part) && part >= 0;
  return <div className="studio">
    <div className="entry-main">
      {api.canSetTerms(["query", "downloadFile"], spec) && <OptionalTerms title="首卷交付前约定回传"
        value={feedback} onChange={(next) => { receive.clear(); setFeedback(next); }} />}
      <div className="row lookup">
        {resumable && constraints?.volumeUnit === "members" &&
          <Integer title="每卷条数（留空为单卷）" min={1} value={members}
            onChange={(next) => { reset(""); setMembers(next); }} />}
        <button type="button" className="primary" disabled={busy || !valid || !completeTerms(feedback)} onClick={() => take()}>
          <Download />新建交付并领取首卷
        </button>
      </div>
      {resumable && <details>
        <summary>续领或重传原卷</summary>
        <div className="entry-main">
          <small>沿用原查询、分卷要求和回传约定。卷号从零开始，每次续领前先核对已证卷。</small>
          <div className="row lookup">
            <Text title="原交付引用" value={delivery} onChange={reset} />
            <button type="button" disabled={busy || !delivery} onClick={() => {
              setPart(undefined);
              basis.run(() => api.call(["verify_delivery", "verifyDelivery"], { view: "resume" }, { id: delivery }, spec));
            }}>查证原卷</button>
          </div>
          {basis.status}
          {current && <>
            <p>已证卷号 · {current.confirmed.join("、") || "无"}</p>
            <div className="row lookup">
              <Integer title="领取卷号" value={part} onChange={setPart} />
              <button type="button" disabled={!ready || !valid || busy}
                onClick={() => { if (ready) take({ ...current, number: part }); }}>按原交付领取</button>
            </div>
          </>}
        </div>
      </details>}
      {receive.status}
      {receive.data && <SaveVolume data={receive.data} verify={inspect ? verify : undefined} />}
    </div>
  </div>;
}
