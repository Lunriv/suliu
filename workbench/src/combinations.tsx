import type { Path } from "./api";
import {
  type Input, type Join, type Role, type Slot, sourceKey, sourceName,
} from "./calculation";
import { type Change, Choice, List, PathInput, Paths, SourceChoice, Text, Toggle } from "./controls";
import { Ref } from "./ui";

type End = { source: Role; revision: string; keys: Path[]; projection: Path[] };
type Conversion = { rule: string; operation: string };
type Allocation = { rule: string; value: Path; weight: Path; allowRemainder?: boolean };
export type Pair = {
  left: End;
  right: End;
  validAt: string;
  operation: "join" | "condition" | "value";
  targetGrain: string;
  scopeKey?: string;
  how: Join["how"];
  mapping?: string;
  identity?: boolean;
  conversions: Conversion[];
  allocations: Allocation[];
};

const endpoint = (source: Role): End => ({ source, keys: [], projection: [], revision: "" });
const locate = (inputs: Input[], end: End) => inputs.find((b) => sourceKey(b.source) === sourceKey(end.source));

/** 只引用本次取用的角色。方向、键和投影都由调用者确认。 */
export function relationUses(terms: Pair[], inputs: Input[], domain: string) {
  return terms.map((term, i) => {
    const { operation, targetGrain, scopeKey, validAt, mapping, how, identity, conversions, allocations } = term;
    const join = operation === "join";
    const ends = [term.left, term.right].map((end) => {
      const input = locate(inputs, end);
      const label = "组合 " + (i + 1) + " · " + sourceName(end.source);
      if (!input || input.target.kind === "result")
        throw new Error(label + " 需要本次取用的原始角色或固定数据集");
      if (input.target.kind === "dataset" && !input.target.selections?.length)
        throw new Error(label + " 请先读取输入说明，再将获准的采用选择填入「分区、时间与固定选择」");
      const revision = input.revision || end.revision;
      if (!revision) throw new Error(label + " 请填写模型修订");
      return {
        ...end.source, domain: input.domain || domain, target: input.target, revision,
        keys: join ? end.keys : [], projection: end.projection,
      };
    });
    if (sourceKey(term.left.source) === sourceKey(term.right.source))
      throw new Error("请按约定选择不同的角色或序号");
    if (join && ends[0].keys.length !== ends[1].keys.length)
      throw new Error("请按对应顺序填写两侧的匹配键");
    if (join && ends[0].domain !== ends[1].domain && !mapping)
      throw new Error("跨域关联需要已登记的映射修订");
    return {
      validAt,
      combination: {
        operation, targetGrain, scopeKey, inputs: ends,
        ...(join ? { mapping, how, identity, conversions, allocations } : {}),
      },
    };
  });
}

function EndEditor({ title, value, onChange, roles, inputs, domain, join, paths }: {
  title: string; value: End; onChange: Change<End>; roles: Role[]; inputs: Input[];
  domain: string; join: boolean; paths?: Path[];
}) {
  const input = locate(inputs, value);
  return <div className="entry-main">
    <div className="fields">
      <SourceChoice title={title + "角色"} value={value.source} choices={roles} onChange={(s) => onChange(endpoint(s))} />
      {!input?.revision && <Text required title={title + "模型修订"} value={value.revision}
        onChange={(revision) => onChange({ ...value, revision })} />}
    </div>
    {input?.target.ref && <Ref name={(input.domain || domain) + " · 绑定对象"} value={input.target.ref} />}
    {input?.revision && <Ref name={title + "模型修订"} value={input.revision} />}
    {join && <Paths title={title + "匹配键"} value={value.keys} onChange={(keys) => onChange({ ...value, keys })} paths={paths} />}
    <Paths title={title + "投影"} value={value.projection} onChange={(projection) => onChange({ ...value, projection })} paths={paths} />
  </div>;
}

export function Combinations({ value, onChange, inputs, slots, domain, hints }: {
  value: Pair[]; onChange: Change<Pair[]>; inputs: Input[]; slots: Slot[]; domain: string; hints: ReadonlyMap<string, { paths: Path[] }>;
}) {
  const roles = slots.map((s) => s.source);
  if (roles.length < 2 && !value.length) return null;
  if (roles.length < 2) return <div className="notice">
    <p>原组合使用的角色已不在本次范围内。可恢复选取，或移除组合。</p>
    <div><button type="button" onClick={() => onChange([])}>移除全部组合</button></div>
  </div>;
  function create(): Pair {
    return {
      left: endpoint(roles[0]), right: endpoint(roles[1]), operation: "join", how: "inner",
      targetGrain: "", validAt: "", conversions: [], allocations: [],
    };
  }
  return <details>
    <summary>组合准入{value.length ? " · " + value.length + " 组" : "（跨域或有明确约定时）"}</summary>
    <List title="组合约定" value={value} onChange={onChange} create={create}>
      {(term, update) => {
        const edit = (patch: Partial<Pair>) => update({ ...term, ...patch });
        const join = term.operation === "join";
        return <>
          <div className="fields">
            <Choice title="组合用途" options={{ join: "关联", condition: "条件", value: "取值" }}
              value={term.operation} onChange={(operation) => edit({ operation })} />
            <Text required title="约定有效时点" value={term.validAt} placeholder="带时区的时间" onChange={(validAt) => edit({ validAt })} />
            <Text required title="目标粒度" value={term.targetGrain} onChange={(targetGrain) => edit({ targetGrain })} />
            <Text title="约定范围键" value={term.scopeKey} onChange={(s) => edit({ scopeKey: s || undefined })} />
          </div>
          {join && <div className="fields">
            <Choice title="约定关联方式" value={term.how}
              options={{ inner: "内关联", left: "左关联", semi: "有匹配的左侧", anti: "无匹配的左侧" }}
              onChange={(how) => edit({ how })} />
            <Text title="约定映射修订" value={term.mapping} onChange={(s) => edit({ mapping: s || undefined })} />
            <Toggle title="要求身份确认" value={!!term.identity} onChange={(identity) => edit({ identity })} />
          </div>}
          <div className="grid">
            {(["left", "right"] as const).map((side) => <EndEditor key={side} join={join}
              title={side === "left" ? "提供方" : "使用方"} roles={roles} value={term[side]}
              onChange={(next) => edit({ [side]: next })} inputs={inputs} domain={domain}
              paths={hints.get(sourceKey(term[side].source))?.paths} />)}
          </div>
          {join && <details>
            <summary>有向转换与分摊</summary>
            <List title="转换依据" value={term.conversions} create={() => ({ rule: "", operation: "" })}
              onChange={(conversions) => edit({ conversions })}>
              {(row, change) => <div className="fields">
                <Text title="转换规则" value={row.rule} required onChange={(rule) => change({ ...row, rule })} />
                <Text title="已批准的转换或倍率" value={row.operation} required onChange={(operation) => change({ ...row, operation })} />
              </div>}
            </List>
            <List title="分摊依据" value={term.allocations} create={() => ({ rule: "", value: [""], weight: [""] })}
              onChange={(allocations) => edit({ allocations })}>
              {(row, change) => <div className="fields">
                <Text title="分摊规则" value={row.rule} required onChange={(rule) => change({ ...row, rule })} />
                <PathInput title="约定数值路径" value={row.value} onChange={(value) => change({ ...row, value })} />
                <PathInput title="约定权重路径" value={row.weight} onChange={(weight) => change({ ...row, weight })} />
                <Toggle title="允许未分配余量" value={!!row.allowRemainder}
                  onChange={(allowRemainder) => change({ ...row, allowRemainder })} />
              </div>}
            </List>
          </details>}
        </>;
      }}
    </List>
  </details>;
}
