import { useState } from "react";
import { ArrowDown, Plus, Trash2 } from "lucide-react";
import { type Mask, type Path, maskName } from "./api";
import type { InputHints } from "./bindings";
import {
  type Aggregate, type Assignment, type Definition, type Expression, type Frame, type Join, type Measure,
  type Ordering, type Port, type Projection, type Source, type Step, type WindowFunction, type WindowNode,
  isScalar, localPaths, newProjection, newRole, relink, sourceKey, sourceName, stepPorts, uniqueName,
} from "./calculation";
import {
  type Change, type Options, Choice, Condition, Integer, List, PathInput, Paths, ScalarInput, SourceChoice,
  Text, Toggle, ValueEditor, newCondition,
} from "./controls";

type Editor<T> = { value: T; onChange: Change<T> };
type Context = {
  masks?: Mask[];
  sources: Source[];
  scalars: Port[];
  parameters: string[];
  paths: (source: Source) => Path[];
};
const methods: Options = {
  field: "字段", parameter: "参数", literal: "常量", scalar: "步骤标量",
  trim: "去首尾空白", normalize: "文本规范化", convert: "转换类型", mask: "受控脱敏",
  fill_missing: "填补缺席", fill_null: "填补显式空", if: "条件选择", add: "相加",
  eq: "等于", lt: "小于", le: "小于等于", gt: "大于", ge: "大于等于",
  missing: "判断缺席", null: "判断显式空", and: "并且", or: "或者", not: "取反",
};

function expressionType(value: Expression) {
  if (Array.isArray(value)) return "field";
  if ("op" in value) return value.op;
  if ("operand" in value) return "convert";
  if ("method" in value) return "mask";
  if ("parameter" in value) return "parameter";
  if ("literal" in value) return "literal";
  return "scalar";
}

function expressionFor(method: string, ctx: Context, member: boolean): Expression {
  const initial: Expression = member ? [""] : { literal: "" };
  switch (method) {
    case "field": return [""];
    case "parameter": return { parameter: ctx.parameters[0] };
    case "literal": return { literal: "" };
    case "scalar": return ctx.scalars[0];
    case "convert": return { operand: initial, to: { type: "text" }, onError: "fail" };
    case "mask": return { method: "redact", path: [""] };
    default: {
      const args = [initial];
      if (!["missing", "null", "trim", "normalize", "not"].includes(method)) {
        args.push(method === "add" ? initial : { literal: "" });
      }
      if (method === "if") args.push({ literal: "" });
      return { op: method, args };
    }
  }
}

function Expr({ title, value, onChange, ctx, paths }: Editor<Expression> & { title: string; ctx: Context; paths?: Path[] }) {
  const kind = expressionType(value);
  const selectedMask = "method" in value ? ctx.masks?.findIndex((mask) =>
    mask.method === value.method && (mask.scale ?? undefined) === value.scale
    && JSON.stringify(mask.path) === JSON.stringify(value.path)) : undefined;
  const options = Object.fromEntries(Object.entries(methods).filter(([name]) =>
    !((name === "field" || name === "mask") && !paths)
    && (name !== "parameter" || ctx.parameters.length)
    && (name !== "scalar" || ctx.scalars.length)));
  return <div className="expression">
    <div className="fields">
      <Choice title={title} value={kind} options={options}
        onChange={(op) => onChange(expressionFor(op, ctx, !!paths))} />
      {Array.isArray(value) ? <PathInput title="字段路径" value={value} onChange={onChange} paths={paths} />
        : "parameter" in value ? <Choice title="参数名" value={value.parameter}
          options={Object.fromEntries(ctx.parameters.map((k) => [k, k]))} onChange={(parameter) => onChange({ parameter })} />
        : "node" in value ? <SourceChoice title="标量来源" choices={ctx.scalars} value={value} onChange={onChange} />
        : "literal" in value ? <ScalarInput title="常量" value={value.literal} onChange={(literal) => onChange({ literal })} />
        : "method" in value ? <>
          {!!ctx.masks?.length && <Choice title="按许可填入" value={selectedMask != null && selectedMask >= 0 ? String(selectedMask) : ""}
            options={Object.fromEntries(ctx.masks.map((mask, i) => [i, maskName(mask)]))}
            onChange={(i) => {
              const { path, method, scale } = ctx.masks![Number(i)];
              onChange({ path, method, scale: method === "round" ? scale ?? undefined : undefined });
            }} />}
          <PathInput title="脱敏字段" paths={ctx.masks?.length ? ctx.masks.map((m) => m.path) : paths}
            value={value.path} onChange={(path) => onChange({ ...value, path })} />
          <Choice title="脱敏方式" value={value.method} options={{ redact: "遮盖", round: "降低精度" }}
            onChange={(method) => onChange({ ...value, method, scale: method === "round" ? 0 : undefined })} />
          {value.method === "round" && <Integer title="保留小数位数" value={value.scale}
            onChange={(scale) => onChange({ ...value, scale })} />}
        </> : null}
    </div>
    {!Array.isArray(value) && "args" in value && value.args.map((arg, i) =>
      <Expr key={i} ctx={ctx} paths={paths} title={kind === "if" ? ["条件", "满足时", "不满足时"][i] : "操作数 " + (i + 1)}
        value={arg} onChange={(next) => onChange({ ...value, args: value.args.map((x, j) => i === j ? next : x) })} />)}
    {!Array.isArray(value) && "operand" in value && <>
      <Expr title="转换来源" ctx={ctx} paths={paths} value={value.operand} onChange={(operand) => onChange({ ...value, operand })} />
      <ValueEditor title="目标类型" scalar value={value.to} onChange={(to) => onChange({ ...value, to })} />
      <div className="fields">
        <Choice title="转换失败时" value={value.onError}
          options={{ fail: "停止本端", missing: "标为缺席", null: "设为显式空", substitute: "指定替代值" }}
          onChange={(onError) => onChange({ ...value, onError, replacement: onError === "substitute" ? { literal: "" } : undefined })} />
        {value.replacement && <ScalarInput title="替代值" value={value.replacement.literal}
          onChange={(literal) => onChange({ ...value, replacement: { literal } })} />}
      </div>
    </>}
  </div>;
}

function Assignments({ ctx, paths, value, onChange }: Editor<Assignment[]> & { ctx: Context; paths?: Path[] }) {
  return <List title={paths ? "输出字段" : "标量端"} value={value} onChange={onChange} min={1}
    create={() => ({ key: uniqueName("value", value.map((f) => f.key)), expr: paths ? [""] : { literal: "" } })}>
    {(item, change) => <div className="assignment">
      <Text title={paths ? "输出键" : "端名"} value={item.key} onChange={(key) => change({ ...item, key })} />
      <Expr title="取值方式" ctx={ctx} paths={paths} value={item.expr} onChange={(expr) => change({ ...item, expr })} />
    </div>}
  </List>;
}

export function ProjectionEditor({ value: p, onChange, ctx, paths }: Editor<Projection> & { ctx: Context; paths: Path[] }) {
  const update = (patch: Partial<Projection>) => onChange({ ...p, ...patch });
  const extra = [p.unnest?.key, p.unnest?.position].flatMap((k) => k ? [[k]] : []);
  const columns = [...paths, ...extra];
  return <>
    <div className="fields">
      <Text title="端名" value={p.key} onChange={(key) => update({ key })} />
      <div className="row start">
        <Toggle title="展开数组" value={!!p.unnest}
          onChange={(v) => update({ unnest: v ? { path: [""], key: "element" } : undefined })} />
        <Toggle title="筛选成员" value={!!p.predicate}
          onChange={(v) => update({ predicate: v ? expressionFor("eq", ctx, true) : undefined })} />
        <Toggle title="消重" value={p.distinct} onChange={(distinct) => update({ distinct, distinctBy: [] })} />
      </div>
    </div>
    {p.unnest && <div className="fields">
      <PathInput title="数组路径" paths={paths} value={p.unnest.path} onChange={(path) => update({ unnest: { ...p.unnest!, path } })} />
      <Text title="元素键" value={p.unnest.key} onChange={(key) => update({ unnest: { ...p.unnest!, key } })} />
      <Text title="位置键（可选）" value={p.unnest.position}
        onChange={(s) => update({ unnest: { ...p.unnest!, position: s || undefined } })} />
      <Toggle title="保留空数组的父项" value={p.unnest.keepEmpty}
        onChange={(keepEmpty) => update({ unnest: { ...p.unnest!, keepEmpty } })} />
    </div>}
    {p.predicate && <Expr title="筛选条件" ctx={ctx} paths={columns} value={p.predicate} onChange={(predicate) => update({ predicate })} />}
    <Assignments ctx={ctx} paths={columns} value={p.outputs} onChange={(outputs) => update({ outputs })} />
    {p.distinct && <div className="row start">
      <small>消重依据 · 留空按全部字段</small>
      {p.outputs.map((f, i) => <Toggle key={i} title={f.key} value={p.distinctBy?.includes(f.key)}
        onChange={(v) => update({ distinctBy: v ? [...(p.distinctBy ?? []), f.key] : p.distinctBy?.filter((k) => k !== f.key) })} />)}
    </div>}
    <details>
      <summary>观察条件与输出限制</summary>
      <div className="fields">
        <Integer title="步骤返回上限" value={p.limit} onChange={(limit) => update({ limit })} />
        <Toggle title="要求完整" value={p.requireComplete} onChange={(requireComplete) => update({ requireComplete })} />
        <Toggle title="观察原始成员" value={!!p.observe} onChange={(v) => update({ observe: v ? newCondition() : undefined })} />
      </div>
      {p.observe && <Condition title="观察" value={p.observe} paths={paths} onChange={(observe) => update({ observe })} />}
    </details>
  </>;
}

function JoinEditor({ value: node, onChange, ctx }: Editor<Join> & { ctx: Context }) {
  const update = (patch: Partial<Join>) => onChange({ ...node, ...patch });
  const existence = node.how === "semi" || node.how === "anti";
  return <>
    <div className="fields">
      <SourceChoice title="左侧输入" choices={ctx.sources} value={node.left} onChange={(left) => update({ left })} />
      <SourceChoice title="右侧输入" choices={ctx.sources} value={node.right} onChange={(right) => update({ right })} />
      <Choice title="关联方式" value={node.how}
        options={{ inner: "仅匹配对", left: "保留左侧未匹配项", semi: "左侧有匹配", anti: "左侧无匹配" }}
        onChange={(how) => update({ how })} />
      <Text title="映射修订（按需）" value={node.mapping} onChange={(s) => update({ mapping: s || undefined })} />
      <Toggle title="核实实体身份" value={node.identity} onChange={(identity) => update({ identity })} />
    </div>
    <List title="匹配条件" min={node.identity ? 0 : 1} value={node.on} onChange={(on) => update({ on })}
      create={() => ({ left: [""], right: [""] })} compact>
      {(pair, change) => <div className="fields">
        <PathInput title="左键" paths={ctx.paths(node.left)} value={pair.left} onChange={(left) => change({ ...pair, left })} />
        <PathInput title="右键" paths={ctx.paths(node.right)} value={pair.right} onChange={(right) => change({ ...pair, right })} />
      </div>}
    </List>
    <List title="关联字段" min={1} value={node.outputs} onChange={(outputs) => update({ outputs })} compact
      create={() => ({ key: uniqueName("value", node.outputs.map((f) => f.key)), side: "left" as const, path: [""] })}>
      {(field, change) => <div className="fields">
        <Choice title="取值侧" value={field.side} options={existence ? { left: "左侧" } : { left: "左侧", right: "右侧" }}
          onChange={(side) => change({ ...field, side, path: [""] })} />
        <PathInput title="关联字段路径" value={field.path} paths={ctx.paths(node[field.side])} onChange={(path) => change({ ...field, path })} />
        <Text title="输出键" value={field.key} onChange={(key) => change({ ...field, key })} />
      </div>}
    </List>
    {existence && node.outputs.some((p) => p.side === "right") && <p className="warning">存在性判断只返回左侧字段，请移除或修改右侧投影。</p>}
  </>;
}

const metrics: Options = { count: "计数", sum: "总和", min: "最小值", max: "最大值", avg: "平均值" };
function Rounding<T extends { scale?: number; rounding?: string }>({ value, onChange }: Editor<T>) {
  return <div className="fields">
    <Choice title="舍入方式" value={value.rounding ?? "exact"} options={{ exact: "须精确表示", half_even: "舍入至偶数" }}
      onChange={(rounding) => onChange({ ...value, rounding })} />
    <Integer title="小数位数" value={value.scale} onChange={(scale) => onChange({ ...value, scale })} />
  </div>;
}
function MeasureEditor({ value: m, onChange, paths }: Editor<Measure> & { paths: Path[] }) {
  const edit = (patch: Partial<Measure>) => onChange({ ...m, ...patch });
  const groupedMean = m.op === "avg" && !!m.denominator;
  return <>
    <div className="fields">
      <Text title="度量键" value={m.key} onChange={(key) => edit({ key })} />
      <Choice title="聚合方式" value={m.op}
        options={{ ...metrics, count_distinct: "消重计数", weighted_avg: "加权平均", ratio: "比率" }}
        onChange={(op) => onChange({
          key: m.key, op, where: m.where, basis: m.basis, requiredGroups: m.requiredGroups,
          path: m.path ?? (op === "count" ? undefined : [""]),
          weight: op === "weighted_avg" ? [""] : undefined,
          denominator: op === "ratio" ? [""] : undefined,
        })} />
      <Choice title="计量依据" value={m.basis ?? ""} options={{
        "": "按契约核定", row: "按行", pair: "按匹配对", base: "按基准出现", source_object: "按源对象", entity: "按实体",
      }} onChange={(s) => edit({ basis: s || undefined, allocation: undefined })} />
      {m.op === "count" && <Toggle title="按指定字段计数" value={!!m.path} onChange={(v) => edit({ path: v ? [""] : undefined })} />}
      {m.op === "avg" && <Toggle title="使用上游合计与有效数" value={groupedMean}
        onChange={(v) => edit({ denominator: v ? [""] : undefined })} />}
      {m.path && <PathInput title={groupedMean ? "合计字段" : "度量字段"} paths={paths} value={m.path}
        onChange={(path) => edit({ path, allocation: m.allocation ? { ...m.allocation, value: path } : undefined })} />}
      {m.weight && <PathInput title="权重字段" paths={paths} value={m.weight} onChange={(weight) => edit({ weight })} />}
      {m.denominator && <PathInput title={groupedMean ? "有效数字段" : "分母字段"} paths={paths}
        value={m.denominator} onChange={(denominator) => edit({ denominator })} />}
    </div>
    {groupedMean && <small>合计和有效数须来自同一完整分组结果，取值字段和筛选条件一致。执行时核验。</small>}
    {["avg", "weighted_avg", "ratio"].includes(m.op) && <Rounding value={m} onChange={onChange} />}
    <div className="row start">
      <Toggle title="限定度量范围" value={!!m.where} onChange={(v) => edit({ where: v ? newCondition() : undefined })} />
      {m.op === "ratio" && <Toggle title="限定分母范围" value={!!m.denominatorWhere}
        onChange={(v) => edit({ denominatorWhere: v ? newCondition() : undefined })} />}
      {m.op === "sum" && m.basis === "pair" && <Toggle title="按批准规则分摊" value={!!m.allocation}
        onChange={(v) => edit({ allocation: v ? { rule: "", value: m.path!, weight: [""] } : undefined })} />}
    </div>
    {m.where && <Condition title="度量" paths={paths} value={m.where} onChange={(where) => edit({ where })} />}
    {m.denominatorWhere && <Condition title="分母" paths={paths} value={m.denominatorWhere}
      onChange={(denominatorWhere) => edit({ denominatorWhere })} />}
    {m.allocation && <div className="fields">
      <Text title="批准规则" value={m.allocation.rule} onChange={(rule) => edit({ allocation: { ...m.allocation!, rule } })} />
      <PathInput title="分摊权重" paths={paths} value={m.allocation.weight}
        onChange={(weight) => edit({ allocation: { ...m.allocation!, weight } })} />
      <Toggle title="允许未分配余量" value={m.allocation.allowRemainder}
        onChange={(allowRemainder) => edit({ allocation: { ...m.allocation!, allowRemainder } })} />
    </div>}
    <details>
      <summary>必须保留的分组维度</summary>
      <Paths title="必要维度" paths={paths} value={m.requiredGroups ?? []} onChange={(requiredGroups) => edit({ requiredGroups })} />
    </details>
  </>;
}

export function AggregateEditor({ value: node, onChange, paths }: Editor<Aggregate> & { paths: Path[] }) {
  return <>
    <Toggle title="单个数值输出" value={node.scalar} onChange={(scalar) => onChange({ ...node, scalar })} />
    {node.scalar && (node.groups.length || node.measures.length !== 1) ?
      <p className="warning">单值输出需要移除分组，并只保留一个度量。</p> : null}
    {(!node.scalar || !!node.groups.length) && <List title="分组字段" value={node.groups}
      onChange={(groups) => onChange({ ...node, groups })} compact create={(i) => ({ key: "group" + (i + 1), path: [""] })}>
      {(group, change) => <div className="fields">
        <PathInput title="分组路径" value={group.path} paths={paths} onChange={(path) => change({ ...group, path })} />
        <Text title="分组键" value={group.key} onChange={(key) => change({ ...group, key })} />
      </div>}
    </List>}
    <List title="度量" min={1} value={node.measures} onChange={(measures) => onChange({ ...node, measures })}
      create={() => ({ key: uniqueName("measure", node.measures.map((m) => m.key)), op: "count" })}>
      {(m, change) => <MeasureEditor value={m} onChange={change} paths={paths} />}
    </List>
  </>;
}

function OrderEditor({ title, value, onChange, paths, min }: Editor<Ordering[]> & { title: string; paths: Path[]; min?: number }) {
  return <List title={title} min={min} compact value={value} onChange={onChange} create={() => ({ path: [""] })}>
    {(order, change) => <div className="fields">
      <PathInput title={title + "路径"} paths={paths} value={order.path} onChange={(path) => change({ ...order, path })} />
      <Choice title="排序方向" value={order.descending ? "desc" : "asc"} options={{ asc: "升序", desc: "降序" }}
        onChange={(s) => change({ ...order, descending: s === "desc" })} />
      {(["missing", "nulls"] as const).map((k) => <Choice key={k} title={k === "missing" ? "缺席项" : "显式空"}
        value={order[k] ?? "last"} options={{ first: "在前", last: "在后" }} onChange={(v) => change({ ...order, [k]: v })} />)}
    </div>}
  </List>;
}
function FrameEditor({ value: frame, onChange }: Editor<Frame>) {
  const update = (patch: Partial<Frame>) => onChange({ ...frame, ...patch });
  return <>
    <small>相对当前项填写偏移，负数向前，留空表示不限。时间按秒、日期按日。</small>
    <div className="fields">
      <Choice title="窗口依据" value={frame.mode} options={{ rows: "行数", range: "排序值的范围" }}
        onChange={(mode) => update({ mode, start: null, end: 0 })} />
      {(["start", "end"] as const).map((edge) => {
        const title = edge === "start" ? "起点" : "终点";
        return frame.mode === "rows"
          ? <Integer key={edge} title={title} min={Number.MIN_SAFE_INTEGER} value={frame[edge] == null ? null : Number(frame[edge])}
            onChange={(v) => update({ [edge]: v ?? null })} />
          : <Text key={edge} title={title} value={String(frame[edge] ?? "")} onChange={(s) => update({ [edge]: s || null })} />;
      })}
      <Toggle title="包含起点" value={frame.startInclusive !== false} onChange={(startInclusive) => update({ startInclusive })} />
      <Toggle title="包含终点" value={frame.endInclusive !== false} onChange={(endInclusive) => update({ endInclusive })} />
    </div>
  </>;
}
function windowMethod(op: string, key: string): WindowFunction {
  const rank = ["rank", "dense_rank", "row_number"].includes(op);
  const shift = op === "lag" || op === "lead";
  return {
    op, key, path: rank || op === "count" ? undefined : [""], offset: shift ? 1 : undefined,
    frame: rank || shift ? undefined : { mode: "rows", start: null, end: 0 },
  };
}
function WindowEditor({ value: n, onChange, paths }: Editor<WindowNode> & { paths: Path[] }) {
  const update = (patch: Partial<WindowNode>) => onChange({ ...n, ...patch });
  return <>
    <Paths title="分区字段" paths={paths} value={n.partitionBy} onChange={(partitionBy) => update({ partitionBy })} />
    <OrderEditor title="排序键" min={1} paths={paths} value={n.orderBy} onChange={(orderBy) => update({ orderBy })} />
    <OrderEditor title="同分裁定键" paths={paths} value={n.tieBreak} onChange={(tieBreak) => update({ tieBreak })} />
    <div className="fields">
      <Integer title="每组取前几项" value={n.topK} onChange={(topK) => update({ topK, withTies: topK != null && n.withTies })} />
      {n.topK != null && <Toggle title="保留边界同分项" value={n.withTies} onChange={(withTies) => update({ withTies })} />}
      <Choice title="最终顺序" value={n.returnOrder ?? "window"} options={{ window: "按窗口", input: "按输入" }}
        onChange={(returnOrder) => update({ returnOrder })} />
    </div>
    <List title="保留字段" value={n.outputs} onChange={(outputs) => update({ outputs })} compact
      create={(i) => ({ key: "value" + (i + 1), path: [""] })}>
      {(o, change) => <div className="fields">
        <PathInput title="保留路径" paths={paths} value={o.path} onChange={(path) => change({ ...o, path })} />
        <Text title="输出键" value={o.key} onChange={(key) => change({ ...o, key })} />
      </div>}
    </List>
    <List title="窗口计算" value={n.functions} onChange={(functions) => update({ functions })}
      create={(i) => windowMethod("rank", "rank" + (i + 1))}>
      {(fn, change) => <>
        <div className="fields">
          <Text title="窗口输出键" value={fn.key} onChange={(key) => change({ ...fn, key })} />
          <Choice title="计算方式" value={fn.op} options={{
            row_number: "行号", rank: "并列排名", dense_rank: "连续排名", lag: "取前项", lead: "取后项", ...metrics,
          }} onChange={(op) => change(windowMethod(op, fn.key))} />
          {fn.op === "count" && <Toggle title="按指定字段计数" value={!!fn.path}
            onChange={(v) => change({ ...fn, path: v ? [""] : undefined })} />}
          {fn.path && <PathInput title="计算字段" value={fn.path} paths={paths} onChange={(path) => change({ ...fn, path })} />}
          {["lag", "lead"].includes(fn.op) && <Integer title="偏移量" min={1} value={fn.offset}
            onChange={(offset) => change({ ...fn, offset })} />}
        </div>
        {fn.frame && <FrameEditor value={fn.frame} onChange={(frame) => change({ ...fn, frame })} />}
        {fn.op === "avg" && <Rounding value={fn} onChange={change} />}
      </>}
    </List>
  </>;
}

const steps = { project: "清洗与投影", join: "多输入关联", aggregate: "聚合", window: "排序与窗口", values: "标量表达式" };
type Kind = keyof typeof steps;
function stepKind(node: Step): Kind {
  return "left" in node ? "join" : "measures" in node ? "aggregate" : "functions" in node ? "window"
    : "source" in node ? "project" : "values";
}
function newStep(kind: Kind, key: string, source: Source, inputs: Source[]): Step {
  const port = "out";
  switch (kind) {
    case "values": return { key, ports: [{ key: port, expr: { literal: "" } }] };
    case "join": return {
      key, port, left: source, right: inputs.find((i) => sourceKey(i) !== sourceKey(source)) ?? source,
      how: "inner", on: [{ left: [""], right: [""] }], outputs: [{ key: "value", side: "left", path: [""] }],
    };
    case "aggregate": return { key, port, source, measures: [{ key: "count", op: "count" }], groups: [] };
    case "window": return {
      key, port, source, orderBy: [{ path: [""] }], tieBreak: [], partitionBy: [],
      outputs: [], functions: [windowMethod("rank", "rank")],
    };
    case "project": return { key, source, ports: [newProjection(port)] };
  }
}

export function Steps({ value: def, onChange, hints }: Editor<Definition> & { hints: Map<string, InputHints> }) {
  const [kind, setKind] = useState<Kind>("project");
  const [active, setActive] = useState(0);
  const current = Math.min(active, def.nodes.length - 1);
  const ports = def.nodes.flatMap(stepPorts);
  const scalars = def.nodes.filter(isScalar).flatMap(stepPorts);
  const sources = [...def.inputs, ...def.nodes.filter((n) => !isScalar(n)).flatMap(stepPorts)];
  function paths(source: Source): Path[] {
    if ("role" in source) return hints.get(sourceKey(source))?.paths ?? [];
    const step = def.nodes.find((n) => n.key === source.node);
    return step ? localPaths(step, source.port) : [];
  }
  function add(extend: boolean) {
    const key = uniqueName("step", def.nodes.map((n) => n.key));
    const prev = def.nodes.at(-1);
    const input = extend && prev && !isScalar(prev) ? stepPorts(prev)[0] : sources[0] ?? newRole();
    const next = newStep(kind, key, input, sources);
    const source = stepPorts(next)[0];
    const outputs = extend && prev
      ? def.outputs.map((o) => sourceKey(o.source) === sourceKey(input) ? { ...o, source } : o)
      : [...def.outputs, { key: uniqueName("result", def.outputs.map((o) => o.key)), source }];
    setActive(def.nodes.length);
    onChange({ ...def, nodes: [...def.nodes, next], outputs });
  }
  function change(index: number, next: Step) {
    const old = stepPorts(def.nodes[index]);
    const now = stepPorts(next);
    let updated = { ...def, nodes: def.nodes.map((n, i) => i === index ? next : n) };
    if (old.length === now.length) {
      old.forEach((before, i) => {
        if (sourceKey(before) !== sourceKey(now[i])) updated = relink(updated, before, now[i]);
      });
    }
    onChange(updated);
  }
  const last = def.nodes.at(-1);
  const extendable = last && !isScalar(last) && kind !== "values" &&
    def.outputs.some((o) => sourceKey(o.source) === sourceKey(stepPorts(last)[0]));
  return <>
    <section className="panel">
      <div className="row"><h2>计算步骤</h2><small>编辑仅改变草稿</small></div>
      <div className="step-list">
        {def.nodes.map((node, i) => {
          const edit = (next: Step) => change(i, next);
          const ctx = {
            paths, sources: sources.filter((s) => !("node" in s) || s.node !== node.key),
            scalars, parameters: def.parameters.map((p) => p.key),
            masks: "source" in node ? hints.get(sourceKey(node.source))?.masks : undefined,
          };
          return <div key={i} className={"step" + (current === i ? " open" : "")}>
            <div className="row">
              <button type="button" className="step-title" aria-expanded={current === i} onClick={() => setActive(i)}>
                <span className="step-count">{i + 1}</span><strong>{node.key}</strong>{steps[stepKind(node)]}
              </button>
              <div className="row start">
                {current !== i && "source" in node && <small>{sourceName(node.source)}</small>}
                {def.nodes.length > 1 && <button type="button" className="icon" title={"移除步骤 " + (i + 1)} onClick={() => {
                  const nodes = def.nodes.filter((_, n) => n !== i);
                  setActive(Math.max(0, i - 1));
                  onChange({ ...def, nodes, outputs: def.outputs.filter((o) => o.source.node !== node.key) });
                }}><Trash2 /></button>}
              </div>
            </div>
            {current === i && <div className="step-body">
              <div className="fields">
                <Text title="步骤名" value={node.key} onChange={(key) => edit({ ...node, key })} />
                <Choice title="步骤类型" value={stepKind(node)} options={steps} onChange={(type) => {
                  const source = "source" in node ? node.source : "left" in node ? node.left : ctx.sources[0] ?? newRole();
                  edit(newStep(type, node.key, source, ctx.sources));
                }} />
                {"source" in node && <SourceChoice title="步骤输入" value={node.source} choices={ctx.sources}
                  onChange={(source) => edit({ ...node, source })} />}
                {"port" in node && <>
                  <Text title="端名" value={node.port} onChange={(port) => edit({ ...node, port })} />
                  <Toggle title="要求完整" value={node.requireComplete !== false}
                    onChange={(requireComplete) => edit({ ...node, requireComplete })} />
                </>}
              </div>
              {"left" in node ? <JoinEditor ctx={ctx} value={node} onChange={edit} />
                : "measures" in node ? <AggregateEditor value={node} paths={paths(node.source)} onChange={edit} />
                : "functions" in node ? <WindowEditor value={node} paths={paths(node.source)} onChange={edit} />
                : "source" in node ? <List title="步骤端" min={1} value={node.ports} onChange={(ports) => edit({ ...node, ports })}
                  create={() => newProjection(uniqueName("out", node.ports.map((p) => p.key)))}>
                  {(port, change) => <ProjectionEditor value={port} onChange={change} ctx={ctx} paths={paths(node.source)} />}
                </List>
                : <Assignments ctx={ctx} value={node.ports} onChange={(ports) => edit({ ...node, ports })} />}
            </div>}
          </div>;
        })}
      </div>
      <div className="row start add-step">
        <Choice title="新增步骤类型" options={steps} value={kind} onChange={setKind} />
        {extendable && <button type="button" onClick={() => add(true)}><ArrowDown />接续末步</button>}
        <button type="button" onClick={() => add(false)}><Plus />{def.nodes.length ? "新增分支" : "添加步骤"}</button>
      </div>
    </section>
    <section className="panel">
      <h2>对外输出</h2>
      <List title="输出端" min={1} value={def.outputs} onChange={(outputs) => onChange({ ...def, outputs })}
        create={() => ({ key: uniqueName("result", def.outputs.map((o) => o.key)), source: ports.at(-1) ?? { node: "", port: "" } })}>
        {(output, update) => <>
          <div className="fields">
            <Text title="输出名称" value={output.key} onChange={(key) => update({ ...output, key })} />
            <SourceChoice title="取自步骤端" choices={ports} value={output.source} onChange={(source) => update({ ...output, source })} />
          </div>
          {(!!scalars.length || !!output.requires?.length) && <details>
            <summary>共同标量条件</summary>
            <List title="必要条件" value={output.requires ?? []} onChange={(requires) => update({ ...output, requires })}
              create={() => scalars[0] ?? { node: "", port: "" }} compact>
              {(ref, change) => <SourceChoice title="须满足的标量" value={ref} onChange={change} choices={scalars} />}
            </List>
          </details>}
        </>}
      </List>
    </section>
  </>;
}
