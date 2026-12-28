import { useMemo, useState } from "react";
import { type Client, type Path, coverage, pathName } from "./api";
import { clearConfirmation, Values } from "./forms";
import { inspectObservation, type Observation } from "./observations";
import { Count, Field, Raw, Ref, SaveFile, useTask } from "./ui";

export const exportLineage = ["export_lineage", "exportLineage"] as const;
const bind = ["bind_delivery_destination", "bindDeliveryDestination"] as const;
const scopeNote = "指定去向只声明本次输出对应的外部对象和版本，无法证明已写入、签收、使用或产生效果。";

type Asset = { namespace: string; name: string };
type Dependency = Asset & {
  field: string;
  transformations: { type: "DIRECT" | "INDIRECT"; subtype: string }[];
};
type Columns = {
  fields: Record<string, { inputFields: Dependency[] }>;
  dataset?: Dependency[];
};
type Correspondence = Asset & {
  kind: "submission" | "content" | "delivery";
  ref: string;
  observationRef?: string;
  source?: string;
  bindingRevision?: number;
  datasetVersion?: string;
  fields: { field: string; path: Path }[];
};
type Export = {
  deliveryRef: string;
  coverage: "complete" | "partial";
  events: [unknown, { outputs: (Asset & { facets: { columnLineage?: Columns; version?: { datasetVersion: string } } })[] }];
  correspondence: Correspondence[];
};

const labels = { submission: "来源提交", content: "内容版", delivery: "交付" };
const subtypes: Record<string, string> = { IDENTITY: "原值", TRANSFORMATION: "转换", FILTER: "筛选", GROUP_BY: "分组" };

function Dependencies({ inputs }: { inputs: Dependency[] }) {
  return inputs.map((input, i) => <p key={i}>
    {input.transformations.map((t) => (t.type === "DIRECT" ? "直接" : "间接") + " · " + (subtypes[t.subtype] ?? t.subtype)).join("、")}
    {"　"}<code>{input.field}</code> · {input.namespace} / {input.name}
  </p>);
}

type PreviewProps = { report: Export; destination: boolean };
function Preview({ report: data, destination }: PreviewProps) {
  const bytes = useMemo(() => new Blob([JSON.stringify(data.events)], { type: "application/json" }), [data.events]);
  return <section className="entry-main">
    <div className="row">
      <h3>OpenLineage{destination && " · 指定去向"} <Count>{data.coverage === "complete" ? "关系完整" : "部分关系"}</Count></h3>
      <SaveFile bytes={bytes} name={(destination ? "openlineage-destination-" : "openlineage-") + data.deliveryRef + ".json"}
        label={destination ? "下载去向血缘事件" : "下载血缘事件"} />
    </div>
    <small>仅保存开始和完成事件。文件含对象标识与字段依赖，请核对接收方权限后再分享。</small>
    {destination && <p>{scopeNote}</p>}
    {data.events[1].outputs.map((output, i) => {
      const columns = output.facets.columnLineage;
      return <div key={i}>
        <strong>输出 · {output.namespace} / {output.name}</strong>
        {output.facets.version && <p>外部数据版本 · {output.facets.version.datasetVersion}</p>}
        {columns && Object.entries(columns.fields).map(([field, relation]) => <div className="input-trail" key={field}>
          <strong>输出字段 <code>{field}</code></strong>
          <Dependencies inputs={relation.inputFields} />
        </div>)}
        {!!columns?.dataset?.length && <div className="input-trail">
          <strong>影响输出范围的间接依赖</strong>
          <Dependencies inputs={columns.dataset} />
        </div>}
      </div>;
    })}
    <details>
      <summary>对象与字段对应 · 仅在此处核对</summary>
      {data.correspondence.map((asset, i) => <div className="input-trail" key={i}>
        <strong>{asset.observationRef ? "外部对象" : "平台标识"} · {asset.namespace} / {asset.name}</strong>
        <Ref name={labels[asset.kind]} value={asset.ref} />
        {asset.observationRef && <Ref name="结构观察" value={asset.observationRef} />}
        {asset.source && <Ref name="来源" value={asset.source} />}
        {asset.bindingRevision != null && <p>来源绑定 · 第 {asset.bindingRevision} 版</p>}
        {asset.datasetVersion && <p>外部数据版本 · {asset.datasetVersion}</p>}
        {asset.fields.map((item, j) => <p key={j}>{asset.kind === "delivery" && asset.observationRef
          ? <>{pathName(item.path)} → <code>{item.field}</code></>
          : <><code>{item.field}</code> → {pathName(item.path)}</>}</p>)}
      </div>)}
    </details>
    <Raw title="核对事件原文" data={data.events} />
  </section>;
}

type Receipt = { deliveryRef: string; observationRef: string; datasetVersion: string };

function Destination({ api, data }: { api: Client; data: Export }) {
  const read = useTask<Observation>();
  const save = useTask<Receipt>(read.clear);
  const [chosen, select] = useState<string[]>([]);
  const outputs = data.correspondence.filter((item) => item.kind === "delivery").flatMap((item) => item.fields);
  const observation = read.data?.observation;
  const paths = new Map(observation?.fields.map((f) => [JSON.stringify(f.path), f.path]));
  const used = new Set(chosen);
  if (save.data) return <div className="input-trail">
    <strong>已登记指定去向 · {save.data.datasetVersion}</strong>
    <Ref name="目的结构观察" value={save.data.observationRef} />
    <p>{scopeNote}</p>
    <small>点击上方「查看指定去向」可核对并下载对应事件。</small>
  </div>;
  return <details>
    <summary>登记指定去向</summary>
    <form className="entry-main" onChange={(e) => { clearConfirmation(e); save.clear(); }} onSubmit={(event) => {
      event.preventDefault();
      const form = Values(event.currentTarget);
      if (!read.data) {
        read.run(() => api.call(inspectObservation, {}, form.text("observation").trim()), () => select([]));
        return;
      }
      const { observationRef } = read.data;
      save.run(() => api.call(bind, {
        deliveryRef: data.deliveryRef, observationRef, datasetVersion: form.text("version"),
        fieldMappings: outputs.map(({ path }, i) => ({ path, externalPath: paths.get(chosen[i]) })),
      }));
    }}>
      <fieldset className="stack" disabled={read.busy || save.busy}>
        <div className="fields">
          <Field title="目的结构观察引用">
            <input name="observation" required onChange={read.clear} />
          </Field>
        </div>
        {!observation ? <div><button>读取目的结构</button></div> : <>
          <div>
            <strong>{observation.namespace} / {observation.objectKey}</strong>
            <p>{observation.kind} · {observation.nativeId && observation.nativeId + " · "}{coverage[observation.coverage]}</p>
            <small>观察时间 · {observation.observedAt}</small>
          </div>
          <Field title="外部数据版本">
            <input name="version" required pattern=".*\S.*" title="请填写外部对象的实际版本标识" />
          </Field>
          <p>为每个交付字段选择一个不同的目的字段。更换对应时，可先清空原选择。</p>
          <div className="fields">
            {outputs.map(({path}, i) => <Field key={JSON.stringify(path)} title={"交付字段 · " + pathName(path)}>
              <select required aria-label={"交付字段 · " + pathName(path)} value={chosen[i] ?? ""} onChange={(event) => {
                const next = chosen.slice();
                next[i] = event.target.value;
                select(next);
              }}>
                <option value="">请选择目的字段</option>
                {[...paths].map(([key, field]) =>
                  <option key={key} value={key} disabled={used.has(key) && chosen[i] !== key}>{pathName(field)}</option>)}
              </select>
            </Field>)}
          </div>
          {paths.size < outputs.length && <p className="warning">目的字段不足，请核对结构观察引用。</p>}
          <small>{scopeNote}</small>
          <label className="check">
            <input type="checkbox" required />我已核对去向、版本与字段对应，确认登记后不能覆盖
          </label>
          <div><button className="primary" disabled={!outputs.every((_, i) => paths.has(chosen[i]))}>确认登记去向</button></div>
        </>}
      </fieldset>
      {read.status}
      {save.status}
    </form>
  </details>;
}

export function LineageExport({ api, deliveryRef }: { api: Client; deliveryRef: string }) {
  const task = useTask<PreviewProps>();
  const destination = task.data?.destination;
  const available = api.has("manage_source_metadata") && api.acceptsBody(exportLineage, "output");
  function show(external: boolean) {
    if (destination === external) return task.clear();
    task.run(async () => ({
      destination: external,
      report: await api.call<Export>(exportLineage, external ? { deliveryRef, output: "destination" } : { deliveryRef }),
    }));
  }
  return <div className="studio entry-main">
    <div className="row start">
      <button type="button" disabled={task.busy} onClick={() => show(false)}>
        {destination === false ? "关闭导出预览" : "查看导出血缘"}
      </button>
      {available && <button type="button" disabled={task.busy} onClick={() => show(true)}>
        {destination ? "关闭去向预览" : "查看指定去向"}
      </button>}
    </div>
    {task.status}
    {task.data && <Preview {...task.data} />}
    {task.data && !destination && available && api.permits(bind) && api.permits(inspectObservation) &&
      <Destination api={api} data={task.data.report} />}
  </div>;
}
