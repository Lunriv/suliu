import { useRef, useState } from "react";
import { Plus, Trash2 } from "lucide-react";
import { type CalculationInput, type Client, type Descriptor, type Mask, type Path, type Spec, maskName, pathName, coverage } from "./api";
import {
  type Definition, type Include, type Input, type Parameter, type Requirement, type Role,
  type Slot, type Target, newInput, newRole, relink, sourceKey, sourceName, uniqueName,
} from "./calculation";
import {
  type Change, Choice, Integer, List, PathInput, Paths, SourceChoice, SpecEditor,
  Text, Toggle, comparisons, emptySpec, typeLabel,
} from "./controls";
import { Count, Raw, Ref, useTask } from "./ui";

const targets = { source_slice: "来源切面", dataset: "数据集", content: "固定内容版" };
export const targetLabels = { ...targets, result: "确定结果" };

export function descriptorPaths(fields: Descriptor["fields"], prefix: Path = []): Path[] {
  return Object.entries(fields).flatMap(([key, field]) => {
    const path = [...prefix, key];
    let value = field.value;
    while (value.items) value = value.items;
    return value.fields ? [path, ...descriptorPaths(value.fields, path)] : [path];
  });
}

function visiblePaths(spec?: Spec) {
  const paths = spec?.descriptor ? descriptorPaths(spec.descriptor.fields) : [];
  for (const op of spec?.operations ?? []) {
    if (op.fields) paths.push(...op.fields.project, ...op.fields.add, ...op.fields.filters.map((f) => f.path));
  }
  return [...new Map(paths.map((p) => [JSON.stringify(p), p])).values()];
}

function InputRules({ rules }: { rules: CalculationInput }) {
  return <div className="entry-main">
    <strong>本次输入许可</strong>
    <p>原值投影 · {rules.project.map(pathName).join("、") || "未开放"}</p>
    <p>表达式 · {rules.expression.map(pathName).join("、") || "未开放"}</p>
    {!!rules.masks.length && <div className="row start">
      <span>受控脱敏</span>
      {rules.masks.map((rule, i) => <span className="scope" key={i}>{maskName(rule)}</span>)}
    </div>}
    {!!rules.filters.length && <p>允许的筛选 · {rules.filters.map((f) =>
      [pathName(f.path), comparisons[f.op] ?? f.op, JSON.stringify(f.value)].filter(Boolean).join(" ")).join("、")}</p>}
    <small>计数{rules.count ? "已开放" : "未开放"}。调用与组合另行核验。</small>
  </div>;
}

export function DescriptorInfo({ descriptor: d, actualCoverage }: { descriptor: Descriptor; actualCoverage?: string }) {
  const scope = actualCoverage ?? d.coverage;
  return <div className="entry-main">
    <p>{d.grain} · {d.ordered ? "有序" : "无序"} · {coverage[scope] ?? scope}
      {d.key?.length ? " · 键 " + d.key.map(pathName).join("、") : " · 未声明键"}</p>
    <div className="row start">
      {Object.entries(d.fields).map(([key, f]) => <span className="scope" key={key}>
        {key} · {typeLabel(f.value)}{f.required === false ? " · 允许缺席" : ""}{f.nullable ? " · 可空" : ""}
      </span>)}
    </div>
  </div>;
}

export function observation(input: Input) {
  if (!input.target.ref || (input.target.kind === "content" && !input.target.dataset))
    throw new Error("请填写观察对象和对应引用");
  if (input.target.kind === "result") return { role: "result", ordinal: 0, target: input.target };
  return {
    role: input.target.kind === "source_slice" ? "source" : "dataset", ordinal: 0,
    target: input.target, revision: input.revision,
  };
}

type TargetProps = {
  api: Client;
  value: Input;
  onChange: Change<Input>;
  onDescribe?: (paths: Path[]) => void;
  observationOnly?: boolean | "include_result";
  onInspect?: (data?: Spec) => void;
  paths?: Path[];
  title?: string;
  resultInput?: string;
};

export function TargetEditor({ api, value, onChange, paths = [], onDescribe, onInspect, observationOnly, title, resultInput }: TargetProps) {
  const info = useTask<Spec>();
  const accept = useRef({ onDescribe, onInspect });
  accept.current = { onDescribe, onInspect };
  const target = value.target;
  const kind = target.kind;
  function update(patch: Partial<Input>) {
    info.clear();
    onDescribe?.([]);
    onInspect?.();
    onChange({ ...value, ...patch });
  }
  const edit = (patch: Partial<Target>) => update({ target: { ...target, ...patch } });
  function describe() {
    const details = kind === "result" ? { resultRef: target.ref } : {
      kind, target: target.ref, dataset: target.dataset, scopeKey: target.scopeKey,
      validAt: target.validAt, knownAt: target.knownAt, revision: value.revision,
    };
    onDescribe?.([]);
    onInspect?.();
    info.run(() => api.call("capabilities", { ...details, ...(value.domain && { domain: value.domain }) }),
      (spec) => {
        accept.current.onDescribe?.(visiblePaths(spec));
        accept.current.onInspect?.(spec);
      });
  }
  return <div className="entry-main">
    <div className="fields">
      <Choice title={title ? title + "类型" : "输入类型"} value={kind} options={observationOnly === true ? targets : targetLabels}
        onChange={(next) => update({ target: { kind: next, ref: "" }, revision: undefined, selection: undefined })} />
      {kind === "content" && <Text title="所属数据集" value={target.dataset} onChange={(dataset) => edit({ dataset })} />}
      <Text title={title ? title + "引用" : targetLabels[kind] + "引用"} value={target.ref}
        onChange={(s) => edit({ ref: s.trim() })} />
      {!observationOnly && <Text title="输入数据域" value={value.domain} placeholder="留空沿用当前域"
        onChange={(s) => update({ domain: s || undefined })} />}
    </div>
    {resultInput && (kind !== "result" || target.ref !== resultInput || value.domain) && <div>
      <button type="button" onClick={() => update({
        target: { kind: "result", ref: resultInput }, domain: undefined, revision: undefined, selection: undefined, aliases: [],
      })}>将待绑定结果用于此角色</button>
    </div>}
    {kind !== "result" && <details>
      <summary>{kind === "dataset" ? "分区、时间与固定选择" : "限定模型修订"}</summary>
      <div className="fields">
        <Text title="模型修订（按需）" value={value.revision} onChange={(s) => update({ revision: s || undefined })} />
        {kind === "dataset" && <>
          <Text title="分区键" value={target.scopeKey} onChange={(s) => edit({ scopeKey: s || undefined })} />
          <Text title="有效时点" value={target.validAt} placeholder="带时区" onChange={(s) => edit({ validAt: s || undefined })} />
          <Text title="获知截止" value={target.knownAt} placeholder="带时区" onChange={(s) => edit({ knownAt: s || undefined })} />
        </>}
      </div>
      {kind === "dataset" && <List title="固定选择" compact value={target.selections ?? []} create={() => ""}
        onChange={(selections) => edit({ selections: selections.length ? selections : undefined })}>
        {(s, change) => <Text title="采用选择" value={s} onChange={change} />}
      </List>}
    </details>}
    <div className="row start">
      <button type="button" disabled={info.busy || !target.ref || (kind === "content" && !target.dataset)}
        onClick={describe}>读取输入说明</button>
      {info.data?.revision && <Ref name="可见修订" value={info.data.revision} />}
    </div>
    {info.status}
    {info.data && <div className="notice">
      {info.data.descriptor && <DescriptorInfo descriptor={info.data.descriptor} />}
      {!observationOnly && info.data.calculationInput && <InputRules rules={info.data.calculationInput} />}
      <Raw title="可见字段与使用条件" data={info.data} />
    </div>}
    {!observationOnly && <List title="字段对应" compact value={value.aliases ?? []}
      create={(i) => ({ path: paths[i] ?? [""], actual: [""] })} onChange={(aliases) => onChange({ ...value, aliases })}>
      {(alias, change) => <div className="fields">
        <PathInput title="定义中的路径" paths={paths} value={alias.path} onChange={(path) => change({ ...alias, path })} />
        <PathInput title="实际路径" paths={visiblePaths(info.data)} value={alias.actual} onChange={(actual) => change({ ...alias, actual })} />
      </div>}
    </List>}
  </div>;
}

function RoleName({ value, onChange }: { value: Role; onChange: Change<Role> }) {
  return <div className="fields">
    <Text title="输入角色" value={value.role} onChange={(role) => onChange({ ...value, role })} />
    <Integer title="角色序号" value={value.ordinal} onChange={(ordinal) => onChange({ ...value, ordinal: ordinal ?? 0 })} />
  </div>;
}

function RequirementEditor({ value: req, onChange, paths }: { value: Requirement; onChange: Change<Requirement>; paths: Path[] }) {
  const update = (patch: Partial<Requirement>) => onChange({ ...req, ...patch });
  return <div className="entry-main">
    <div className="fields">
      <Text title="限定修订" value={req.revision} onChange={(s) => update({ revision: s || undefined })} />
      <Text title="要求粒度" value={req.grain} onChange={(s) => update({ grain: s || undefined })} />
      <Toggle title="要求有序" value={req.ordered} onChange={(ordered) => update({ ordered })} />
    </div>
    <Paths title="必要键" paths={paths} value={req.key ?? []} onChange={(key) => update({ key })} />
    <List title="字段要求" value={req.fields ?? []} onChange={(fields) => update({ fields })}
      create={() => ({ path: [""], spec: emptySpec() })}>
      {(slot, change) => <>
        <PathInput title="要求路径" value={slot.path} paths={paths} onChange={(path) => change({ ...slot, path })} />
        <SpecEditor title="要求类型" value={slot.spec} onChange={(spec) => change({ ...slot, spec })} />
      </>}
    </List>
  </div>;
}

function IncludeEditor({ value: edge, onChange, roles, parameters }: {
  value: Include; onChange: Change<Include>; roles: Role[]; parameters: Parameter[];
}) {
  return <div className="entry-main">
    <div className="fields">
      <Text title="上游计算修订" value={edge.revision} onChange={(revision) => onChange({ ...edge, revision })} />
      <Text title="上游输出名称" value={edge.output} onChange={(output) => onChange({ ...edge, output })} />
    </div>
    <List title="上游连线" value={edge.inputs} onChange={(inputs) => onChange({ ...edge, inputs })}
      create={() => ({ slot: newRole(), source: roles[0] ?? newRole() })}>
      {(wire, change) => <>
        <RoleName value={wire.slot} onChange={(slot) => change({ ...wire, slot })} />
        <SourceChoice title="使用本地角色" value={wire.source} choices={roles} onChange={(source) => change({ ...wire, source })} />
      </>}
    </List>
    <List title="参数对应" value={Object.entries(edge.parameters)}
      create={(): [string, string] => [uniqueName("p", Object.keys(edge.parameters)), parameters[0]?.key ?? ""]}
      onChange={(rows) => onChange({ ...edge, parameters: Object.fromEntries(rows) })}>
      {([key, target], change) => <div className="fields">
        <Text title="上游参数名" value={key} onChange={(s) => {
          if (!Object.hasOwn(edge.parameters, s)) change([s, target]);
        }} />
        <Choice title="本地参数" value={target} options={Object.fromEntries(parameters.map((p) => [p.key, p.key]))}
          onChange={(s) => change([key, s])} />
      </div>}
    </List>
  </div>;
}

export type InputHints = { paths: Path[]; masks: Mask[] };
export type Bindings = { inputs: Input[]; hints: Map<string, InputHints> };
export const emptyBindings = (): Bindings => ({ inputs: [], hints: new Map() });

export function bindingHints({ inputs, hints }: Bindings, def: Definition) {
  const available = new Map<string, InputHints>();
  for (const role of def.inputs) {
    const id = sourceKey(role);
    if (def.includes.some((e) => sourceKey(e.slot) === id)) continue;
    const aliases = inputs.find((b) => sourceKey(b.source) === id)?.aliases ?? [];
    const fields = def.requirements.find((r) => sourceKey(r.source) === id)?.fields ?? [];
    const hint = hints.get(id);
    const masks = (hint?.masks ?? []).map((rule) => {
      const alias = aliases.find((a) => JSON.stringify(a.actual) === JSON.stringify(rule.path));
      return alias ? { ...rule, path: alias.path } : rule;
    });
    const paths = [...fields.map((f) => f.path), ...aliases.map((a) => a.path), ...(hint?.paths ?? [])];
    available.set(id, { paths, masks });
  }
  return available;
}

type BindingProps = {
  api: Client; slots: Slot[]; value: Bindings; onChange: Change<Bindings>;
  resultInput?: string;
  editor?: { definition: Definition; update: (d: Definition, b: Bindings) => void };
};

export function BindingsEditor({ api, slots, value: bindings, onChange, editor, resultInput }: BindingProps) {
  const def = editor?.definition;
  const [opened, setOpened] = useState(0);
  const roles = def ? def.inputs : slots.map((s) => s.source);
  function updateInfo(key: string, spec?: Spec) {
    const hints = new Map(bindings.hints);
    const rules = spec?.calculationInput;
    if (spec) hints.set(key, {
      paths: rules ? [...rules.project, ...rules.expression] : visiblePaths(spec),
      masks: rules?.masks.filter((m) => m.method === "redact" || (m.method === "round" && m.scale != null)) ?? [],
    });
    else hints.delete(key);
    onChange({ ...bindings, hints });
  }
  function rename(role: Role, next: Role) {
    const key = sourceKey(role);
    if (!editor || sourceKey(next) === key || roles.some((s) => sourceKey(s) === sourceKey(next))) return;
    const hints = new Map(bindings.hints);
    hints.delete(key);
    editor.update(relink(editor.definition, role, next), {
      hints,
      inputs: bindings.inputs.map((b) => sourceKey(b.source) === key ? { ...b, source: next } : b),
    });
  }
  function addRole() {
    if (!editor) return;
    const role = newRole();
    while (roles.some((r) => sourceKey(r) === sourceKey(role))) role.ordinal++;
    setOpened(roles.length);
    editor.update({ ...editor.definition, inputs: [...roles, role] }, bindings);
  }
  function removeRole(key: string) {
    if (!editor) return;
    const { definition } = editor;
    const hints = new Map(bindings.hints);
    hints.delete(key);
    editor.update({
      ...definition, inputs: roles.filter((s) => sourceKey(s) !== key),
      requirements: definition.requirements.filter((r) => sourceKey(r.source) !== key),
      includes: definition.includes.filter((i) => sourceKey(i.slot) !== key),
    }, { hints, inputs: bindings.inputs.filter((b) => sourceKey(b.source) !== key) });
    setOpened(0);
  }
  if (!roles.length && !editor) return null;
  const selected = Math.min(roles.length - 1, opened);
  return <section className="panel">
    <div className="row">
      <h2>输入角色 <Count>{roles.length}</Count></h2>
      {editor && <button type="button" onClick={addRole}><Plus />添加角色</button>}
    </div>
    {roles.length > 1 && <div className="row start">
      {roles.map((s, i) => <button type="button" key={i} className={selected === i ? "selected" : ""}
        onClick={() => setOpened(i)}>{sourceName(s)}</button>)}
    </div>}
    {roles.map((source, i) => {
      const key = sourceKey(source);
      const input = bindings.inputs.find((b) => sourceKey(b.source) === key) ?? newInput(source);
      const slot = slots.find((s) => sourceKey(s.source) === key);
      const req = def?.requirements.find((r) => sourceKey(r.source) === key) ?? slot?.requirement;
      const include = def?.includes.find((e) => sourceKey(e.slot) === key);
      const external = roles.filter((r) => !def?.includes.some((e) => sourceKey(e.slot) === sourceKey(r)));
      const update = (requirement?: Requirement, edge?: Include) => {
        if (!editor || !def) return;
        const hints = new Map(bindings.hints);
        if (edge) hints.delete(key);
        editor.update({
          ...def,
          requirements: [...def.requirements.filter((r) => sourceKey(r.source) !== key), ...(requirement ? [requirement] : [])],
          includes: [...def.includes.filter((item) => sourceKey(item.slot) !== key), ...(edge ? [edge] : [])],
        }, { ...bindings, hints });
      };
      return <div className="entry-main" hidden={i !== selected} key={editor ? i : key}>
        {editor && def ? <>
          <div className="entry">
            <RoleName value={source} onChange={(s) => rename(source, s)} />
            <button className="icon" type="button" title="移除角色" onClick={() => removeRole(key)}><Trash2 /></button>
          </div>
          <div className="row start">
            <Choice title="绑定方式" value={include ? "include" : req ? "contract" : "direct"}
              options={{ direct: "按调用绑定", contract: "声明输入要求", include: "固定上游输出" }}
              onChange={(v) => update(v === "contract" ? { source } : undefined,
                v === "include" ? { slot: source, revision: "", output: "", inputs: [], parameters: {} } : undefined)} />
            {!slot && !include && <small>当前输出未使用此角色</small>}
          </div>
          {include && <IncludeEditor value={include} roles={external} parameters={def.parameters} onChange={(edge) => update(undefined, edge)} />}
          {req && <RequirementEditor value={req} paths={bindings.hints.get(key)?.paths ?? []} onChange={(r) => update(r)} />}
        </> : <>
          <strong>{sourceName(source)}</strong>
          {!!slot?.paths.length && <p>所需字段 · {slot.paths.map(pathName).join("、")}</p>}
          {req && <Raw title="该角色的输入要求" data={req} />}
        </>}
        {!include && <TargetEditor key={key} api={api} value={input} paths={slot?.paths} resultInput={resultInput}
          onInspect={(spec) => updateInfo(key, spec)}
          onChange={(next) => {
            const hints = new Map(bindings.hints);
            if (next.target !== input.target || next.domain !== input.domain || next.revision !== input.revision) hints.delete(key);
            onChange({ hints, inputs: [...bindings.inputs.filter((b) => sourceKey(b.source) !== key), next] });
          }} />}
      </div>;
    })}
  </section>;
}
