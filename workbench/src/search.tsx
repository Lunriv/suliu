import { useLayoutEffect, useState } from "react";
import { type Client, type Path, type Spec, coverage, pathName } from "./api";
import { newInput, newRole } from "./calculation";
import { TargetEditor, observation } from "./bindings";
import { Choice, PathInput, Toggle, type Options } from "./controls";
import { Box, Facts, Operation, PickOne, Values, type Inputs } from "./forms";
import { Delivery, type WorkspaceProps } from "./results";
import { Count, Empty, Field, Raw, Ref, useTask } from "./ui";

const comparisons: Options = { eq: "等于", lt: "小于", gt: "大于", le: "小于等于", ge: "大于等于", null: "显式空", missing: "缺席" };

export function useObservation(api: Client, title: string, includeResult = false) {
  const [value, setValue] = useState(() => newInput(newRole()));
  const [paths, setPaths] = useState<Path[]>([]);
  const [spec, setSpec] = useState<Spec>();
  const filters = spec?.operations.find((op) => op.operation === "query")?.fields?.filters ?? [];
  const [filter, setFilter] = useState("");
  const editor = <TargetEditor title={title} api={api} value={value} observationOnly={includeResult ? "include_result" : true}
    onChange={setValue} onDescribe={setPaths}
    onInspect={(spec) => {
      setSpec(spec);
      setFilter("");
    }} />;
  const options: Options = { "": "不附加条件" };
  filters.forEach((f, i) => {
    const arg = f.value == null ? "" : " " + JSON.stringify(f.value);
    options[i] = pathName(f.path) + " " + (comparisons[f.op] ?? f.op) + arg;
  });
  const condition = filters.length > 0 && <Choice title="获准的筛选条件" value={filter} options={options} onChange={setFilter} />;
  return {
    editor, paths, spec, condition, filter: filter === "" ? undefined : filters[Number(filter)],
    resolve: () => observation(value), value,
  };
}

const metricNames = { cosine: "余弦相似度", inner_product: "内积", l2: "欧氏距离" };
const searches: Options = { full_text: "文本检索", vector: "向量检索", hybrid: "混合检索" };
const mediaKinds: Options = { "": "不定位媒体", image: "图片", audio: "音频", video: "视频" };
const labels: Options = { rows: "获准记录", withText: "含文本", withVector: "含向量", units: "检索单元", candidates: "全部候选", returned: "本页返回" };
type Media = { kind: string; asset: string; unit: string; box?: number[]; start?: number; end?: number };
type Hit = { unit: number; rank: number; score: number; textRank?: number; vectorRank?: number; text?: string;
  location: { record: number; start?: number; end?: number; media?: Media } };
type Hits = {
  deliveryRef: string; build: string; nextAfter?: string; space?: string; coverage: string; truncated: boolean;
  ranking: { method: string; metric?: string; order: string }; counts: Record<string, number>; result: Hit[];
  resolvedInputs: object[]; affectedUnits?: number[];
};

function Match({ hit }: { hit: Hit }) {
  const { location } = hit;
  const media = location.media;
  return <div className="hit">
    <div className="row">
      <strong>第 {hit.rank} 名 · 记录 {location.record}</strong>
      <span>得分 {hit.score}</span>
    </div>
    {hit.text != null && <p className="excerpt">{hit.text || "空字符串"}</p>}
    <small>单元 {hit.unit}{location.start != null && " · 字符区间 [" + location.start + ", " + location.end + ")"}
      {hit.textRank != null && " · 文本排名 " + hit.textRank}{hit.vectorRank != null && " · 向量排名 " + hit.vectorRank}</small>
    {media && <>
      <Ref name={mediaKinds[media.kind] + "原件"} value={media.asset} />
      <p>{media.box ? "像素区域 · " + media.box.join("，") : "毫秒区间 · [" + media.start + ", " + media.end + ")"}</p>
    </>}
  </div>;
}

export function Search({ api, verify }: WorkspaceProps) {
  const source = useObservation(api, "检索对象");
  const [kind, setKind] = useState("full_text");
  const [text, setText] = useState<Path>([""]);
  const [media, setMedia] = useState("");
  const [columns, setColumns] = useState<Record<string, Path>>({});
  const [split, setSplit] = useState(false);
  const [change, setChange] = useState(false);
  const [area, setArea] = useState("text");
  const [build, setBuild] = useState("");
  const task = useTask<Hits>();
  useLayoutEffect(() => {
    task.clear();
    setBuild("");
  }, [source.value, text, kind, media, columns, split, change, area, source.filter]);
  const lexical = kind !== "vector";
  const semantic = kind !== "full_text";
  const correction = !change ? "" : media && (area === "media" || !lexical) ? media : "text";
  const mediaPaths: Options = !media ? {} : media === "image"
    ? { asset: "原件引用", left: "左边界", top: "上边界", right: "右边界", bottom: "下边界" }
    : { asset: "原件引用", startMs: "起始毫秒", endMs: "结束毫秒" };
  function submit(f: Inputs, prior?: Hits) {
    if (task.busy || (prior && !prior.nextAfter)) return;
    task.run(async () => {
      const vector = semantic ? { space: f.text("space"), values: f.text("values").trim().split(/[\s,，]+/) } : undefined;
      if (vector && !vector.values.every((v) => /^-?[0-9]+(\.[0-9]+)?$/.test(v)))
        throw new Error("查询向量请使用十进制数字，以空格或逗号分开");
      const location = media ? {
        kind: media, ...Object.fromEntries(Object.keys(mediaPaths).map((k) => [k, columns[k] ?? [""]])),
      } : undefined;
      return api.call(["search", "query"], {
        kind: "search", inputs: [source.resolve()], filter: source.filter, limit: f.int("limit"),
        query: lexical ? f.text("query") : undefined, text: lexical ? text : undefined,
        match: lexical ? f.text("match") : undefined, vector, media: location,
        chunks: !semantic && split ? { size: f.int("size"), overlap: f.int("overlap") } : undefined,
        expectedBuild: prior?.build ?? f.maybe("build"), after: prior?.nextAfter,
        change: !correction ? undefined : correction === "image" ? {
          kind: correction, record: f.int("record"), box: ["left", "top", "right", "bottom"].map((k) => f.int(k)),
        } : {
          kind: correction === "text" ? undefined : correction, record: f.int("record"),
          start: f.int("start"), end: f.int("end"), replacementLength: f.int("length"),
        },
      });
    });
  }
  const data = task.data;
  return <form className="stack" onChange={(e) => {
    if (e.target instanceof HTMLInputElement && e.target.name === "limit") return;
    task.clear();
    if (!(e.target instanceof HTMLInputElement && e.target.name === "build")) setBuild("");
  }} onSubmit={(e) => {
    e.preventDefault();
    const next = (e.nativeEvent as SubmitEvent).submitter?.getAttribute("name") === "next";
    if (!next || data?.nextAfter) submit(Values(e.currentTarget), next ? data : undefined);
  }}>
    <section className="panel">
      <fieldset className="stack" disabled={task.busy}>
        {source.editor}
        {source.condition}
        <div className="fields">
          <Choice title="检索方式" value={kind} options={searches} onChange={(s) => { setChange(false); setKind(s); }} />
          {lexical && <>
            <PathInput title="文本路径" paths={source.paths} value={text} onChange={setText} />
            <PickOne title="匹配方式" name="match" options={{ substring: "连续片段", terms: "全部词项", phrase: "短语" }} />
          </>}
          <Box name="limit" title="最多返回" min={1} value={10} />
        </div>
        {lexical && <Box name="query" title="检索内容" />}
        {semantic && <>
          <Box name="space" title="向量空间引用" />
          <Field title="查询向量"><textarea name="values" required rows={3} placeholder="填入同一空间的数值，以逗号或空格分开" /></Field>
        </>}
        <details>
          <summary>原件定位、切分与版本</summary>
          <div className="entry-main">
            <div className="fields">
              <Choice title="媒体标注" value={media} options={mediaKinds}
                onChange={(s) => { setColumns({}); setChange(false); setArea(s ? "media" : "text"); setMedia(s); }} />
              <Field title="预期检索版本">
                <input name="build" value={build} onChange={(e) => setBuild(e.target.value)} />
              </Field>
              {!semantic && <Toggle title="切分长文本" value={split} onChange={setSplit} />}
              {(lexical || !!media) && <Toggle title="查看更正影响" value={change} onChange={setChange} />}
            </div>
            <div className="fields">
              {Object.entries(mediaPaths).map(([key, title]) => <PathInput key={key} title={title + "路径"} value={columns[key] ?? [""]}
                paths={source.paths} onChange={(p) => setColumns({ ...columns, [key]: p })} />)}
              {!semantic && split && <><Box title="每段字符数" min={1} name="size" /><Box title="重叠字符数" min={0} name="overlap" value={0} /></>}
            </div>
            {correction && <>
              <small>按获准记录的位置核对影响，位置从 0 开始。区间含起点、不含终点，原件保持不变。</small>
              <div className="fields" key={correction}>
                {media && lexical && <Choice title="更正范围" value={area} onChange={setArea}
                  options={{ text: "文本片段", media: mediaKinds[media] + "原件" }} />}
                <Box title="获准记录位置" min={0} name="record" />
                {correction === "image" ? <>
                  <Box title="更正左边界（像素）" min={0} name="left" />
                  <Box title="更正上边界（像素）" min={0} name="top" />
                  <Box title="更正右边界（像素）" min={1} name="right" />
                  <Box title="更正下边界（像素）" min={1} name="bottom" />
                </> : <>
                  <Box title={correction === "text" ? "起点（含）" : "起点（毫秒）"} min={0} name="start" />
                  <Box title={correction === "text" ? "终点（不含）" : "终点（毫秒）"} min={0} name="end" />
                  <Box title={correction === "text" ? "替换后字符数" : "替换后时长（毫秒）"} min={0} name="length" />
                </>}
              </div>
            </>}
          </div>
        </details>
        <div className="row start"><button className="primary">检索并返回</button></div>
      </fieldset>
      {task.status}
    </section>
    {data && <section className="panel">
      <div className="row">
        <h2>{searches[data.ranking.method]} <Count>{data.result.length} 个命中</Count></h2>
        <span>{coverage[data.coverage]} · {data.ranking.order === "asc" ? "分值升序" : "分值降序"}
          {data.truncated && " · 候选未全部返回"}</span>
      </div>
      <Facts values={data.counts} labels={labels} />
      <Ref name="检索版本" value={data.build} />
      {data.space && <Ref name="向量空间" value={data.space} />}
      {data.affectedUnits && <p>受影响单元 · {data.affectedUnits.join("、") || "无"}</p>}
      {data.result.length ? data.result.map((hit) => <Match hit={hit} key={hit.unit} />) : <Empty>本次可见范围内没有候选。</Empty>}
      <Raw title="实际输入与排名依据" data={{ resolvedInputs: data.resolvedInputs, ranking: data.ranking }} />
      <Delivery api={api} verify={verify} id={data.deliveryRef} />
      {data.nextAfter && <div className="row">
        <small>续页会重新核权，并产生新的交付记录。</small>
        <button name="next" type="submit">下一页</button>
      </div>}
    </section>}
  </form>;
}

export function SearchSpace({ api }: { api: Client }) {
  const source = useObservation(api, "空间来源");
  const [vectorPath, setVectorPath] = useState<Path>([""]);
  const [spacePath, setSpacePath] = useState<Path>([""]);
  return <Operation<{ space: string; revision: string }> api={api} once button="登记向量空间" watch={[source.value, vectorPath, spacePath]}
    request={(f) => ({ action: "register_search_space", args: {
      inputs: [source.resolve()], space: {
        key: f.text("key"), model: f.text("model"), version: f.text("version"),
        contentEncoder: f.text("contentEncoder"), queryEncoder: f.text("queryEncoder"),
        preprocessing: f.text("preprocessing"), compatibilityBasis: f.text("compatibilityBasis"),
        dimensions: f.int("dimensions"), metric: f.text("metric"), normalization: f.text("normalization"),
        vectorPath, spacePath,
      },
    } })}
    result={(data) => <div className="notice">
      <Ref name="向量空间" value={data.space} /><Ref name="来源模型修订" value={data.revision} />
    </div>}>
    {source.editor}
    <div className="fields">
      <Box title="空间标记" name="key" />
      <Box title="编码模型" name="model" />
      <Box title="模型版本" name="version" />
      <Box title="向量维数" name="dimensions" min={1} />
      <Box title="内容编码规则" name="contentEncoder" />
      <Box title="查询编码规则" name="queryEncoder" />
      <Box title="预处理规则" name="preprocessing" />
      <Box title="兼容依据" name="compatibilityBasis" />
      <PickOne title="距离或相似度" name="metric" options={metricNames} />
      <PickOne title="归一化" name="normalization" options={{ none: "不归一化", unit: "单位长度" }} />
      <PathInput title="向量路径" paths={source.paths} value={vectorPath} onChange={setVectorPath} />
      <PathInput title="空间标记路径" paths={source.paths} value={spacePath} onChange={setSpacePath} />
    </div>
  </Operation>;
}
