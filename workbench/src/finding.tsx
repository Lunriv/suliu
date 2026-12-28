import { useState } from "react";
import { type Descriptor, type Path } from "./api";
import { type Aggregate, type Evaluated, type FindingTarget, type Project, newDefinition, newProjection, newRole } from "./calculation";
import { type Options, Choice, Paths } from "./controls";
import { Box, Operation } from "./forms";
import { type WorkspaceProps, EvaluationResult } from "./results";
import { AggregateEditor, ProjectionEditor } from "./steps";
import { type Terms, OptionalTerms } from "./terms";

export type FindingInput = { target: FindingTarget; descriptor: Descriptor };

export function FindingCalculation({ api, verify, input }: WorkspaceProps & { input: FindingInput }) {
  const methods: Options = {};
  if (api.permits(["evaluate", "query"], api.root, "calculation")) methods.query = "运行临时查询";
  if (api.permits(["evaluate", "evaluate"])) methods.evaluate = "执行求值";
  const [method, setMethod] = useState(Object.keys(methods)[0]);
  const [kind, setKind] = useState("project");
  const [projection, setProjection] = useState(() => newProjection("out"));
  const [aggregate, setAggregate] = useState<Aggregate>(() => ({
    key: "step1", source: newRole(), port: "out", groups: [], measures: [{ key: "count", op: "count" }],
  }));
  const [fields, setFields] = useState<Path[]>([]);
  const [feedback, setFeedback] = useState<Terms>();
  if (!method) return null;
  const paths = Object.keys(input.descriptor.fields).map((name) => [name]);
  const source = newRole();
  const query = method === "query";
  const terms = api.canSetTerms(["evaluate", method], api.root, query ? "calculation" : undefined);
  const node: Aggregate | Project = kind === "aggregate"
    ? aggregate : { key: "step1", source, ports: [projection] };
  const port = "ports" in node ? projection.key : node.port;
  return <details>
    <summary>用于临时计算</summary>
    <Operation<Evaluated> api={api} button={methods[method]} watch={[node, fields, feedback]}
      request={(form) => ({
        action: ["evaluate", method],
        args: {
          kind: query ? "calculation" : undefined, feedback: terms ? feedback : undefined,
          evaluation: {
            definition: {
              ...newDefinition(), nodes: [node], outputs: [{ key: "result", source: { node: node.key, port } }],
            },
            inputs: [{ source, target: input.target }],
            outputs: [{ key: "result", mode: "inline", limit: form.int("limit"), fields: fields.length ? fields : undefined }],
          },
        },
      })}
      result={(result) => <EvaluationResult api={api} verify={verify} result={result} />}>
      <small>只使用本版的一条判断。计算时会重新核验原始观察和权限。</small>
      <small>若均值无法精确写成有限小数，value 会返回显式空。可取 numerator 和 denominator 核对原值。</small>
      <div className="fields">
        <Choice title="步骤类型" options={{ project: "清洗与投影", aggregate: "聚合" }} value={kind}
          onChange={(next) => { setKind(next); setFields([]); }} />
        <Choice title="执行方式" options={methods} value={method}
          onChange={(next) => { setMethod(next); setFeedback(undefined); }} />
      </div>
      {kind === "aggregate" ? <AggregateEditor value={aggregate} onChange={setAggregate} paths={paths} />
        : <ProjectionEditor value={projection} onChange={setProjection} paths={paths}
          ctx={{ sources: [source], scalars: [], parameters: [], paths: () => paths }} />}
      <details>
        <summary>领取范围</summary>
        <Box title="本端返回上限" name="limit" min={0} optional />
        <Paths title="返回字段" value={fields} onChange={setFields} />
      </details>
      {terms && <OptionalTerms value={feedback} onChange={setFeedback} />}
    </Operation>
  </details>;
}
