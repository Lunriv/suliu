import { coverage, pathName, type Path } from "./api";
import { Raw, Ref } from "./ui";

export type CombinationUse = {
  decision?: string; operation: "join" | "condition" | "value"; mapping?: string;
  grants: [string, string]; identityKind?: "entity" | "source_object"; identityDecisions: string[];
};
const operations = { join: "关联", condition: "条件", value: "取值" };

export function CombinationRecords({ refs, uses }: { refs?: string[]; uses?: CombinationUse[] }) {
  if (!uses?.length) return <>{refs?.map((ref) => <Ref key={ref} name="组合依据" value={ref} />)}</>;
  return <details>
    <summary>组合准入依据 · {uses.length} 项</summary>
    {uses.map((item, i) => <div className="input-trail" key={i}>
      <strong>{operations[item.operation]}{item.identityKind &&
        (item.identityKind === "entity" ? " · 按实体身份" : " · 按来源对象")}</strong>
      {item.decision && <Ref name="组合决定" value={item.decision} />}
      {item.mapping && <Ref name="映射修订" value={item.mapping} />}
      {item.grants.map((id, j) => <Ref key={j} name={"端 " + (j + 1) + " 许可"} value={id} />)}
      {item.identityDecisions.map((id) => <Ref key={id} name="采用的身份决定" value={id} />)}
    </div>)}
  </details>;
}

export type ActualInput = {
  domain: string; role: string; ordinal: number; readDecision: string;
  producer?: string; result?: string; dataset?: string; content?: string; submission?: string;
  selection?: string; readPositions?: number[]; dependencyPaths?: Path[];
  origins?: { submission: string; positions: number[]; dependencyPaths: Path[] }[];
  evaluation?: {
    output: string; count: number; coverage: string; revisions: string[]; inputs: ActualInput[];
    combinationUses?: CombinationUse[];
  };
};

export type ProductionPage = {
  direction: "forward" | "backward";
  matched: number; cutoff: string; nextAfter?: string;
  items: {
    productionRef: string; domain: string; subject: string; purpose: string;
    decisionRef: string; producedAt: string; output: string; result?: string; content?: string;
    adoptedResult?: string; selection?: string; calculation?: string; revisions: string[];
    combinations: string[]; combinationUses?: CombinationUse[]; inputs: ActualInput[];
  }[];
};

function Revisions({ refs }: { refs: string[] }) {
  return <>{refs.map((ref) => <Ref key={ref} name="用到的修订" value={ref} />)}</>;
}

export function ActualSource({ input }: { input: ActualInput }) {
  const live = input.evaluation;
  return <>
    <strong>{input.domain} · {input.role} / {input.ordinal}</strong>
    {input.result && <Ref name="本次实读结果" value={input.result} />}
    {input.content && <Ref name="本次实读内容" value={input.content} />}
    {input.submission && <Ref name="本次实读提交" value={input.submission} />}
    {input.selection && <Ref name="采用选择" value={input.selection} />}
    {input.producer && <Ref name="上游生产记录" value={input.producer} />}
    <Ref name="读取决定" value={input.readDecision} />
    {!!input.dependencyPaths?.length && <p>依赖字段 · {input.dependencyPaths.map(pathName).join("、")}</p>}
    {input.readPositions && <details>
      <summary>实读位置 · {input.readPositions.length} 项</summary>
      <p>{input.readPositions.join("、") || "空集"}</p>
    </details>}
    {!!input.origins?.length && <details>
      <summary>原始贡献 · {input.origins.length} 项</summary>
      {input.origins.map((origin, i) => <div key={i}>
        <Ref name="原提交" value={origin.submission} />
        <p>位置 · {origin.positions.join("、") || "空集"}</p>
        {!!origin.dependencyPaths.length && <p>字段 · {origin.dependencyPaths.map(pathName).join("、")}</p>}
      </div>)}
    </details>}
    {live && <details>
      <summary>读取时求值 · {live.output} · {live.count} 项 · {coverage[live.coverage] ?? live.coverage}</summary>
      <Revisions refs={live.revisions} />
      <CombinationRecords uses={live.combinationUses} />
      {live.inputs.map((part, i) => <div key={i} className="input-trail"><ActualSource input={part} /></div>)}
    </details>}
  </>;
}

export function Productions({ page }: { page: ProductionPage }) {
  return <>
    <div className="row">
      <h3>{page.direction === "backward" ? "上游生产" : "影响生产"} · {page.matched} 笔</h3>
      <small>截止 {page.cutoff}</small>
    </div>
    {page.items.map((stage) => <div className="notice" key={stage.productionRef}>
      <strong>{stage.domain} · {stage.output}</strong>
      <p>{stage.subject} · {stage.purpose} · {stage.producedAt}</p>
      <Ref name="生产记录" value={stage.productionRef} />
      {stage.result && <Ref name="产出结果" value={stage.result} />}
      {stage.content && <Ref name="产出内容版" value={stage.content} />}
      {stage.adoptedResult && <Ref name="采用的原结果" value={stage.adoptedResult} />}
      {stage.selection && <Ref name="采用选择" value={stage.selection} />}
      <Ref name="生产决定" value={stage.decisionRef} />
      {stage.calculation && <Ref name="计算修订" value={stage.calculation} />}
      <Revisions refs={stage.revisions.filter((revision) => revision !== stage.calculation)} />
      <CombinationRecords refs={stage.combinations} uses={stage.combinationUses} />
      {stage.inputs.map((input, i) => <div key={i} className="input-trail"><ActualSource input={input} /></div>)}
      <Raw title="生产详情" data={stage} />
    </div>)}
  </>;
}
