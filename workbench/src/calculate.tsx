import { useLayoutEffect, useState } from "react";
import { ArrowRight, Save } from "lucide-react";
import { type ApiError, type Client } from "./api";
import {
  type Choices, type Definition, type Description, type Registered,
  draftOutput, initialChoices, newDefinition, newRole, relink, requirements, uniqueName, updateChoices,
} from "./calculation";
import { type Bindings, BindingsEditor, bindingHints, emptyBindings } from "./bindings";
import { Choice, List, SpecEditor, Text, Toggle, emptySpec } from "./controls";
import { Execute } from "./execute";
import { type WorkspaceProps, AdoptionLookup, ResultLookup } from "./results";
import { Steps } from "./steps";
import { Empty, Raw, Ref, Tabs, useTask } from "./ui";

type Body = Registered & { body: Definition };
type Navigate = { call?: (revision: string) => void; locate?: (ref: string) => void };
export const canEdit = (api: Client) => ["evaluate", "register_computation", "revise_computation"].some(api.has);
export const canLocate = (api: Client) => ["verify_result", "manage_result", "take_result", "evaluate", "call", "adopt", "inspect_work"].some(api.has)
  || api.permits(["query", "query"], api.root, "result");
export const canCalculate = (api: Client) => canEdit(api) || canLocate(api)
  || ["call", "describe_calculation", "stop_calculation"].some(api.has);

function RegistrationReceipt({ data, call }: { data: Registered } & Navigate) {
  return <div className="notice">
    <div className="row">
      <strong>第 {data.number} 版{data.stopped && " · 已停止新调用"}</strong>
      {call && !data.stopped && <button type="button" onClick={() => call(data.revision)}>去调用此版 <ArrowRight /></button>}
    </div>
    <Ref name="计算定义" value={data.definition} />
    <Ref name="计算修订" value={data.revision} />
  </div>;
}

function Register({ api, definition, loaded, call }: {
  api: Client; definition: Definition; loaded?: Body;
} & Navigate) {
  const create = api.permits("register_computation");
  const revise = api.permits("revise_computation");
  const [mode, setMode] = useState((!create || (revise && !!loaded)) ? "edit" : "new");
  const [namespace, setNamespace] = useState("");
  const [shortKey, setShortKey] = useState("");
  const [id, setId] = useState(loaded?.definition ?? "");
  const [previous, setPrevious] = useState(loaded?.revision ?? "");
  const task = useTask<Registered>();
  useLayoutEffect(() => { task.clear(); }, [definition]);
  if (!create && !revise) return <Raw title="计算草稿" data={definition} />;
  return <section className="panel">
    <details>
      <summary>登记或修订计算定义</summary>
      <form className="entry-main" onChange={task.clear} onSubmit={(e) => {
        e.preventDefault();
        task.run(() => mode === "new" ? api.call("register_computation", { definition, namespace, shortKey })
          : api.call("revise_computation", { definition, expectedRevision: previous }, { id }));
      }}>
        <p>仅保存计算关系和输入要求。各次调用的具体目标与参数单独填写。</p>
        <div className="fields">
          {create && revise && <Choice title="登记方式" value={mode} options={{ new: "新建", edit: "修订已有定义" }} onChange={setMode} />}
          {mode === "new" ? <>
            <Text title="计算命名空间" required value={namespace} onChange={setNamespace} />
            <Text title="计算稳定键" required value={shortKey} onChange={setShortKey} />
          </> : <>
            <Text title="计算定义引用" required value={id} onChange={setId} />
            <Text title="预期前版" required value={previous} onChange={setPrevious} />
          </>}
        </div>
        <div className="row">
          <button disabled={task.busy || !!task.data}><Save />{mode === "new" ? "登记计算" : "提交计算修订"}</button>
        </div>
        {task.status}
        {task.data && <RegistrationReceipt data={task.data} call={call} />}
      </form>
    </details>
    <Raw title="计算草稿" data={definition} />
  </section>;
}

export function DraftEditor({ api, verify, loaded, initialResult, call, locate }: WorkspaceProps & Navigate & {
  loaded?: Body; initialResult?: string;
}) {
  const [definition, setDefinition] = useState(() => loaded?.body ?? newDefinition());
  const [bindings, setBindings] = useState<Bindings>(() => initialResult
    ? { inputs: [{ source: newRole(), target: { kind: "result", ref: initialResult } }], hints: new Map() }
    : emptyBindings());
  const [choices, setChoices] = useState(() => initialChoices(definition.outputs));
  const slots = requirements(definition.outputs.filter((_, i) => !!choices[i])
    .map((o) => draftOutput(definition, o))).inputs;
  const hints = bindingHints(bindings, definition);
  function update(d: Definition, b = bindings) {
    if (d.outputs !== definition.outputs) setChoices(updateChoices(definition.outputs, d.outputs, choices));
    setDefinition(d); setBindings(b);
  }
  return <div className="stack studio">
    {loaded && <RegistrationReceipt data={loaded} />}
    <BindingsEditor api={api} value={bindings} onChange={setBindings} slots={slots} editor={{ definition, update }} />
    <section className="panel">
      <details open={definition.parameters.length > 0 || undefined}>
      <summary>参数声明 · {definition.parameters.length}</summary>
      <List title="参数" value={definition.parameters} onChange={(parameters) => update({ ...definition, parameters })}
        create={() => ({ key: uniqueName("p", definition.parameters.map((p) => p.key)), spec: emptySpec() })}>
        {(p, change, index) => <>
          <Text title="参数名" value={p.key} onChange={(key) => {
            const parameters = definition.parameters.map((item, i) => i === index ? { ...item, key } : item);
            const draft = { ...definition, parameters };
            update(parameters.some((item) => item.key === p.key) ? draft : relink(draft, p.key, key));
          }} />
          <SpecEditor title="参数类型" scalar value={p.spec} onChange={(spec) => change({ ...p, spec })} />
        </>}
      </List>
      </details>
    </section>
    <Steps value={definition} onChange={(d) => update(d)} hints={hints} />
    <Register api={api} definition={definition} loaded={loaded} call={call} />
    <Execute api={api} verify={verify} source={definition} draftInputs={bindings} locate={locate}
      choices={choices} setChoices={setChoices} />
  </div>;
}

function CallRevision({ api, verify, initial = "", locate, result }: WorkspaceProps & Navigate & { initial?: string; result?: string }) {
  const [revision, setRevision] = useState(initial);
  const [outputs, setOutputs] = useState<string[]>([]);
  const [choices, setChoices] = useState<Choices>([]);
  const [denied, setDenied] = useState("");
  const task = useTask<Description>();
  function clear() { task.clear(); setDenied(""); }
  function reject(error: ApiError) {
    if (error.status === 409) return;
    task.clear(); setDenied(error.message);
  }
  return <div className="stack studio">
    <form className="panel" onSubmit={(e) => {
      e.preventDefault();
      setDenied("");
      task.run(() => api.call(["call", "describeCalculation"], { outputs }, { rev: revision }),
        (description) => setChoices(initialChoices(description.outputs)));
    }}>
      <h2>按已获准的修订调用</h2>
      {result && <Ref name="待绑定结果" value={result} />}
      <Text title="计算修订" required value={revision} onChange={(s) => { clear(); setRevision(s.trim()); }} />
      <List compact title="指定输出" value={outputs} create={() => ""} onChange={(next) => { clear(); setOutputs(next); }}>
        {(key, change) => <Text title="已知输出名称" value={key} required onChange={change} />}
      </List>
      <div className="row">
        <button className="primary" disabled={task.busy}>读取可用输出</button>
        <small>留空查看全部可见输出，无需加载定义正文。</small>
      </div>
      {task.status}
      {denied && <p className="warning" role="alert">{denied}，请重新读取可用范围。</p>}
      {task.data && <Raw title="逐端输入与参数要求" data={task.data} />}
    </form>
    {task.data && <Execute api={api} verify={verify} source={task.data} locate={locate} denied={reject}
      choices={choices} setChoices={setChoices} resultInput={result} />}
  </div>;
}
function RevisionManagement({ api, call, edit }: Navigate & { api: Client; edit?: (data: Body) => void }) {
  const [rev, setRev] = useState("");
  const [definition, setDefinition] = useState("");
  const [basis, setBasis] = useState("");
  const [confirm, setConfirm] = useState(false);
  const body = useTask<Body>();
  const stop = useTask<Registered>(() => body.clear());
  return <section className="panel studio">
    <h2>修订说明</h2>
    <Text title="计算修订" value={rev} onChange={(v) => {
      body.clear(); stop.clear(); setRev(v.trim()); setDefinition(""); setBasis(""); setConfirm(false);
    }} />
    {api.permits("describe_calculation") && <div className="row start">
      <button type="button" disabled={!rev || body.busy || stop.busy} onClick={() => {
        stop.clear(); setConfirm(false);
        body.run(() => api.call("describe_calculation", {}, { rev }), (data) => setDefinition(data.definition));
      }}>读取定义正文</button>
      {body.data && edit && <button type="button" onClick={() => edit(body.data!)}>载入编辑器</button>}
    </div>}
    {body.status}
    {body.data && !stop.data && <>
      <RegistrationReceipt data={body.data} call={call} />
      <Raw title="已登记的计算关系" data={body.data.body} />
    </>}
    {api.permits("stop_calculation") && !body.data?.stopped && !stop.data && <details>
      <summary>停止该修订的新调用</summary>
      <form className="entry-main" onSubmit={(e) => {
        e.preventDefault();
        stop.run(() => api.call("stop_calculation", { expectedRevision: rev, basis }, { id: definition }));
      }}>
        <div className="fields">
          <Text title="计算定义引用" required value={definition} onChange={(s) => { setDefinition(s); setConfirm(false); }} />
          <Text title="停用依据" required value={basis} onChange={(s) => { setBasis(s); setConfirm(false); }} />
        </div>
        <Toggle title="确认停止该修订的新调用" value={confirm} onChange={setConfirm} />
        <div className="row start"><button className="danger" disabled={stop.busy || !confirm || !rev}>停止新调用</button></div>
      </form>
    </details>}
    {stop.status}
    {stop.data && <RegistrationReceipt data={stop.data} />}
  </section>;
}

export type CalculationEntry = {
  tab: "编辑计算" | "调用修订" | "确定结果";
  revision?: string;
  result?: string;
};
export type CalculationLink = { calculate: (entry: CalculationEntry) => void };

export function Calculate({ api, verify, entry }: WorkspaceProps & { entry?: CalculationEntry }) {
  const editor = canEdit(api);
  const fixed = api.permits(["call", "describeCalculation"]);
  const result = canLocate(api);
  const choices = [
    ...(editor ? ["编辑计算"] : []), ...(fixed ? ["调用修订"] : []), ...(result ? ["确定结果"] : []),
    ...(api.permits(["adopt", "inspectAdoption"]) ? ["采用查证"] : []),
    ...(["describe_calculation", "stop_calculation"].some(api.has) ? ["修订与停用"] : []),
  ];
  const [tab, setTab] = useState(entry && choices.includes(entry.tab) ? entry.tab : choices[0]);
  const [initial, setInitial] = useState<{ revision?: string; result?: string; body?: Body }>(entry ?? {});
  function open(next: string, value: typeof initial = {}) {
    setInitial(value); setTab(next);
  }
  const call = fixed ? (revision: string) => open("调用修订", { revision }) : undefined;
  const locate = result ? (ref: string) => open("确定结果", { result: ref }) : undefined;
  if (!choices.length) return <Empty>当前范围没有可用的计算操作。</Empty>;
  return <div className="stack">
    {choices.length > 1 && <Tabs choices={choices} active={tab} select={(s) => { if (tab !== s) open(s); }} />}
    {tab === "编辑计算" && <DraftEditor api={api} verify={verify} loaded={initial.body} initialResult={initial.result} call={call} locate={locate} />}
    {tab === "调用修订" && <CallRevision api={api} verify={verify} initial={initial.revision} result={initial.result} locate={locate} />}
    {tab === "确定结果" && <div className="studio">
      <ResultLookup api={api} verify={verify} initial={initial.result}
        rebind={api.has("evaluate") ? (ref) => open("编辑计算", { result: ref }) : undefined}
        rebindCall={fixed ? (ref) => open("调用修订", { result: ref }) : undefined} />
    </div>}
    {tab === "采用查证" && <div className="studio"><AdoptionLookup api={api} /></div>}
    {tab === "修订与停用" && <RevisionManagement api={api} call={call}
      edit={editor ? (body) => open("编辑计算", { body }) : undefined} />}
  </div>;
}
