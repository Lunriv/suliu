import type { Descriptor, Field, Path, Value } from "./api";
import type { Evidence } from "./evidence";

export type Role = { role: string; ordinal: number };
export type FindingTarget = { kind: "finding"; ref: string; revision: number; claimRef: string };
export type Port = { node: string; port: string };
export type Source = Role | Port;
export type Target = {
  kind: "source_slice" | "dataset" | "content" | "result";
  ref: string;
  dataset?: string;
  scopeKey?: string;
  selections?: string[];
  validAt?: string;
  knownAt?: string;
};
export type Alias = { path: Path; actual: Path };
export type Input = {
  source: Role;
  target: Target;
  domain?: string;
  revision?: string;
  selection?: string;
  aliases?: Alias[];
};
export type Requirement = {
  source: Role;
  revision?: string;
  grain?: string;
  ordered?: boolean;
  key?: Path[];
  fields?: { path: Path; spec: Field }[];
};
export type Include = {
  slot: Role;
  revision: string;
  output: string;
  inputs: { slot: Role; source: Role }[];
  parameters: Record<string, string>;
};
export type Parameter = { key: string; spec: Field };
export type Scalar = string | number | boolean | null;
export type Predicate = { path: Path; op: string; value?: Scalar };
export type Expression =
  | Path
  | Port
  | { parameter: string }
  | { literal: Scalar }
  | { op: string; args: Expression[] }
  | { path: Path; method: string; scale?: number }
  | { operand: Expression; to: Value; onError: string; replacement?: { literal: Scalar } };
export type Assignment = { key: string; expr: Expression };
export type Projection = {
  key: string;
  outputs: Assignment[];
  predicate?: Expression;
  unnest?: { path: Path; key: string; position?: string; keepEmpty?: boolean };
  distinct?: boolean;
  distinctBy?: string[];
  limit?: number;
  requireComplete?: boolean;
  observe?: Predicate;
};
export type Project = { key: string; source: Source; ports: Projection[] };
export type Values = { key: string; ports: Assignment[] };
export type Column = { path: Path; key: string };
export type Relation = { key: string; port: string; requireComplete?: boolean };
export type Join = Relation & {
  how: "inner" | "left" | "semi" | "anti";
  left: Source;
  right: Source;
  identity?: boolean;
  mapping?: string;
  on: { left: Path; right: Path }[];
  outputs: (Column & { side: "left" | "right" })[];
};
type Rounding = { scale?: number; rounding?: string };
export type Measure = Rounding & {
  key: string;
  op: string;
  path?: Path;
  where?: Predicate;
  requiredGroups?: Path[];
  basis?: string;
  weight?: Path;
  denominator?: Path;
  denominatorWhere?: Predicate;
  allocation?: { rule: string; value: Path; weight: Path; allowRemainder?: boolean };
};
export type Aggregate = Relation & {
  source: Source;
  groups: Column[];
  measures: Measure[];
  scalar?: boolean;
};
export type Ordering = { path: Path; descending?: boolean; missing?: string; nulls?: string };
export type Frame = {
  mode: "rows" | "range";
  start: number | string | null;
  end: number | string | null;
  startInclusive?: boolean;
  endInclusive?: boolean;
};
export type WindowFunction = Rounding & {
  key: string;
  op: string;
  frame?: Frame;
  offset?: number;
  path?: Path;
};
export type WindowNode = Relation & {
  source: Source;
  outputs: Column[];
  partitionBy: Path[];
  orderBy: Ordering[];
  tieBreak: Ordering[];
  functions: WindowFunction[];
  topK?: number;
  withTies?: boolean;
  returnOrder?: string;
};
export type Step = Project | Values | Join | Aggregate | WindowNode;
export type Export = { key: string; source: Port; requires?: Port[] };
export type Definition = {
  inputs: Role[];
  parameters: Parameter[];
  includes: Include[];
  requirements: Requirement[];
  nodes: Step[];
  outputs: Export[];
};
export type Slot = { source: Role; paths: Path[]; requirement?: Requirement };
export type Output = { key: string; inputs: Slot[]; parameters: Parameter[] };
export type Description = { revision: string; outputs: Output[] };
export type Registered = {
  definition: string;
  revision: string;
  number: number;
  stopped: boolean;
};
export type Adoption = {
  dataset: string;
  previous: string | null;
  scopeKey?: string;
  requirement?: string;
  approval?: "inline";
};
export type Take = {
  key: string;
  mode: "inline" | "reference" | "adopt";
  limit?: number;
  fields?: Path[];
  reuse?: string;
  expiresAt?: string;
  adopt?: Adoption;
};
export type Choices = (Take | null)[];
export function initialChoices(outputs: { key: string }[]): Choices {
  return outputs.map((output, i) => i === 0 ? { key: output.key, mode: "inline" } : null);
}

// 改名沿用当前行的选项。增删只保留仍在列表中的行，同名新端不继承旧目标。
export function updateChoices(previous: Export[], next: Export[], choices: Choices): Choices {
  return next.map((output, i) => {
    const take = choices[previous.length === next.length ? i : previous.indexOf(output)];
    return take ? { ...take, key: output.key } : null;
  });
}

export type Horizon = {
  mode: "snapshot" | "latest" | "common" | "bounded";
  since?: string;
  until?: string;
  knownAt?: string;
  maxAgeSeconds?: number;
  maxSkewSeconds?: number;
};
export type Invocation = {
  inputs: Input[];
  parameters: Record<string, Scalar>;
  outputs: Take[];
  consistency: Horizon;
  independent: boolean;
};
export type Evaluation = Invocation & ({ definition: Definition } | { revision: string });
export type Included = {
  key: string;
  shape: string;
  mode: string;
  descriptor: Descriptor;
  changes: { form: string; appendOnly: boolean; key: Path[]; parentKey?: Path[] };
  coverage: string;
  members?: number | null;
  truncated: boolean;
  rows?: Record<string, unknown>[];
  resultRef?: string;
  expiresAt?: string;
  content?: string;
  selection?: string;
  adoptedAt?: string;
  decision?: string;
  judgment?: string;
  approval?: string;
  reused?: boolean;
  resolvedInputs?: { source: Role; domain: string; target: Target | FindingTarget; paths: Path[] }[];
  evidence?: Evidence;
};
export type Evaluated = {
  revision?: string;
  outputs: Included[];
  failures: { key: string; reason: string }[];
  deliveryRef?: string;
  encoding: Record<string, string>;
};

export function sourceKey(source: Source) {
  return "role" in source
    ? JSON.stringify(["role", source.role, source.ordinal])
    : JSON.stringify(["port", source.node, source.port]);
}
export const sourceName = (s: Source) => "role" in s
  ? s.role + " · " + s.ordinal
  : s.node + " → " + s.port;
export const newInput = (source: Role): Input => ({ source, target: { kind: "source_slice", ref: "" } });
export const newProjection = (key: string): Projection => ({ key, outputs: [{ key: "value", expr: [""] }] });
export const newRole = (): Role => ({ role: "source", ordinal: 0 });
export const newDefinition = (): Definition => ({
  inputs: [newRole()], parameters: [], requirements: [], includes: [],
  nodes: [{ key: "step1", source: newRole(), ports: [newProjection("out")] }],
  outputs: [{ key: "result", source: { node: "step1", port: "out" } }],
});
export function uniqueName(prefix: string, keys: string[]) {
  let i = 1;
  while (keys.includes(prefix + i)) i++;
  return prefix + i;
}

export function stepPorts(step: Step) {
  const names = "ports" in step ? step.ports.map((p) => p.key) : [step.port];
  return names.map((port) => ({ node: step.key, port }));
}

export function isScalar(step: Step) {
  return ("ports" in step && !("source" in step)) || ("measures" in step && step.scalar === true);
}

export function localPaths(step: Step, port: string): Path[] {
  if ("ports" in step) {
    if (!("source" in step)) return [];
    return step.ports.find((p) => p.key === port)?.outputs.map((f) => [f.key]) ?? [];
  }
  const cols = "measures" in step ? [...step.groups, ...step.measures]
    : "functions" in step ? [...step.outputs, ...step.functions]
    : step.outputs;
  return cols.map((f) => [f.key]);
}

// 只改同一份草稿里的符号连线。局部键、字面量和固定修订内部的角色各自独立。
export function relink(definition: Definition, ...[before, after]: [Source, Source] | [string, string]): Definition {
  const parameter = (key: string) => typeof after === "string" && key === before ? after : key;
  const map = <T extends Source>(s: T): T =>
    typeof before !== "string" && sourceKey(s) === sourceKey(before) ? after as T : s;
  function expression(expr: Expression): Expression {
    if (Array.isArray(expr)) return expr;
    if ("node" in expr) return map(expr);
    if ("parameter" in expr) return { parameter: parameter(expr.parameter) };
    if ("operand" in expr) return { ...expr, operand: expression(expr.operand) };
    if ("args" in expr) return { ...expr, args: expr.args.map(expression) };
    return expr;
  }
  const assignment = (a: Assignment) => ({ ...a, expr: expression(a.expr) });
  return {
    ...definition,
    inputs: definition.inputs.map(map),
    requirements: definition.requirements.map((r) => ({ ...r, source: map(r.source) })),
    includes: definition.includes.map((edge) => ({
      ...edge, slot: map(edge.slot),
      inputs: edge.inputs.map((wire) => ({ ...wire, source: map(wire.source) })),
      parameters: Object.fromEntries(Object.entries(edge.parameters).map(([foreign, local]) => [foreign, parameter(local)])),
    })),
    nodes: definition.nodes.map((node): Step => {
      if ("left" in node) return { ...node, left: map(node.left), right: map(node.right) };
      if (!("source" in node)) return { ...node, ports: node.ports.map(assignment) };
      if (!("ports" in node)) return { ...node, source: map(node.source) };
      return { ...node, source: map(node.source), ports: node.ports.map((p) => ({
        ...p,
        predicate: p.predicate && expression(p.predicate),
        outputs: p.outputs.map(assignment),
      })) };
    }),
    outputs: definition.outputs.map((o) => ({ ...o, source: map(o.source), requires: o.requires?.map(map) })),
  };
}

// 只合并公开的调用要求。不可由输出名推断其他端，且同一角色可出现多次。
export function requirements(outputs: Output[]) {
  const inputs = new Map<string, Slot>();
  const parameters = new Map<string, Parameter>();
  for (const output of outputs) {
    for (const item of output.inputs) {
      const key = sourceKey(item.source);
      const prior = inputs.get(key);
      const paths = [...(prior?.paths ?? []), ...item.paths];
      inputs.set(key, {
        ...item,
        requirement: item.requirement ?? prior?.requirement,
        paths: [...new Map(paths.map((p) => [JSON.stringify(p), p])).values()],
      });
    }
    for (const p of output.parameters) parameters.set(p.key, p);
  }
  return { inputs: [...inputs.values()], parameters: [...parameters.values()] };
}

// 草稿仅按可见连线收集所选端要填的角色和参数。服务端负责检查环、字段许可和实际依赖。
export function draftOutput(definition: Definition, out: Export): Output {
  const roles = new Map<string, Role>();
  const params = new Set<string>();
  const visited = new Set<string>();
  function expression(expr: Expression) {
    if (Array.isArray(expr)) return;
    if ("node" in expr) visit(expr);
    if ("parameter" in expr) params.add(expr.parameter);
    if ("operand" in expr) expression(expr.operand);
    if ("args" in expr) expr.args.forEach(expression);
  }
  function visit(source: Source) {
    const key = sourceKey(source);
    if (visited.has(key)) return;
    visited.add(key);
    if ("role" in source) {
      const include = definition.includes.find((i) => sourceKey(i.slot) === key);
      if (!include) roles.set(key, source);
      else {
        for (const wire of include.inputs) visit(wire.source);
        for (const p of Object.values(include.parameters)) params.add(p);
      }
      return;
    }
    const node = definition.nodes.find((n) => n.key === source.node);
    if (!node) return;
    if ("left" in node) {
      visit(node.left);
      visit(node.right);
    }
    if ("source" in node) visit(node.source);
    if ("ports" in node) {
      const port = node.ports.find((p) => p.key === source.port);
      if (port && "outputs" in port) {
        if (port.predicate) expression(port.predicate);
        port.outputs.forEach((o) => expression(o.expr));
      } else if (port) expression(port.expr);
    }
  }
  visit(out.source);
  out.requires?.forEach(visit);
  return {
    key: out.key,
    inputs: [...roles.entries()].map(([key, source]) => {
      const requirement = definition.requirements.find((r) => sourceKey(r.source) === key);
      return { source, requirement, paths: requirement?.fields?.map((f) => f.path) ?? [] };
    }),
    parameters: definition.parameters.filter((p) => params.has(p.key)),
  };
}

export function invocation(
  needs: ReturnType<typeof requirements>, bindings: Input[], parameters: Record<string, Scalar | undefined>,
  outputs: Take[], consistency: Horizon, independent: boolean,
): Invocation {
  if (!outputs.length) throw new Error("请至少选择一个输出");
  const inputs = needs.inputs.map(({ source }) => {
    const item = bindings.find((b) => sourceKey(b.source) === sourceKey(source));
    if (!item?.target.ref) throw new Error("请填写输入引用 · " + sourceName(source));
    if (item.target.kind === "content" && !item.target.dataset) throw new Error("请填写固定内容所属的数据集");
    return item;
  });
  const pairs: [string, Scalar][] = [];
  for (const { key, spec } of needs.parameters) {
    const value = Object.hasOwn(parameters, key) ? parameters[key] : undefined;
    if (value !== undefined) pairs.push([key, value]);
    else if (spec.required !== false) throw new Error("请填写参数 · " + key);
  }
  return { inputs, parameters: Object.fromEntries(pairs), outputs, consistency, independent };
}
