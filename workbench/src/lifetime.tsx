import { useState } from "react";
import { type Client } from "./api";
import { clearConfirmation } from "./forms";
import { Field, Raw, Ref, useTask } from "./ui";

const actions = { release:"释放旧副本", isolate:"隔离指定位置", erase:"删除已隔离行" };
const reasons:Record<string,string> = {
  incomplete:"位置缺失或已删除", isolated:"已隔离", transmission:"交接待核",
  retention:"采用留存期内", supply_retention:"供应留存期内", supply:"供应或候选占用",
  shared:"其他表示借用", restricted_scope:"不能扩大处置范围", selected:"当前选用", released:"已释放",
  pending_removal:"删除结果待核", store_unavailable:"原件存储未绑定，无法执行物理移除"
};
type Copy = {
  original?:{number:number;start:number;members:number;removalPending:boolean};
  result?:string; validUntil?:string;
  representation:string; holder:string; positions:number[]; present:number[]; isolated:number[];
  pendingHandoffs:string[]; shared:string[]; retainUntil?:string; supplyUntil?:string;
  holds:string[]; nextAction:keyof typeof actions|null;
  receipts:{receipt:string; action:keyof typeof actions; positions:number[]; verification?:string; withdrawalRef?:string}[];
};
type Copies = {items:Copy[]; matched:number; cutoff:string; nextAfter?:string; unresolved:boolean};
type Refresh = {api:Client; refresh:()=>void};

function CopyDetail({api,row,order,refresh}:Refresh & {row:Copy;order?:string}) {
  const task=useTask<void>();
  const action=row.nextAction;
  const labels=row.original ? {release:"释放原件",isolate:"隔离整卷",erase:"删除已隔离原件"} : actions;
  function submit(op:string,ref:string,body:object){
    task.run(async()=>{await api.call(op,body,ref);refresh()});
  }
  return <div className="notice stack">
    {row.result && <Ref name="确定结果" value={row.result}/>}
    <Ref name="物理表示" value={row.representation}/>
    {row.result && row.validUntil && <p>副本有效至 · {row.validUntil}</p>}
    {row.original && <p>原件卷号 {row.original.number} · 从提交位置 {row.original.start} 起，共 {row.original.members} 条
      {row.original.removalPending && " · 删除结果待核"}</p>}
    {row.original
      ? <strong>持有方 {row.holder} · {row.original.removalPending?"等待核对原件版本":row.isolated.length?"原件已隔离":row.present.length?"原件已保存":"原件已移除"}</strong>
      : <strong>持有方 {row.holder} · 物理位置 {row.positions.join("、")} · 仍在库 {row.present.length} · 已隔离 {row.isolated.length}</strong>}
    <p>共享引用 {row.shared.length} 项 · 待核交接 {row.pendingHandoffs.length} 笔
      {row.retainUntil && " · 采用留存至 "+row.retainUntil}
      {row.supplyUntil && " · 供应留存至 "+row.supplyUntil}</p>
    {row.holds.length>0 && <p>{row.holds.map(h=>reasons[h]||h).join(" · ")}</p>}
    {row.receipts.map(z=><div key={z.receipt}>
      <Ref name={labels[z.action]+"凭证"} value={z.receipt}/>
      {z.verification ? <Ref name="核验决定" value={z.verification}/> :
        order && order===z.withdrawalRef && <><span>该凭证待核</span>
        {api.has("verify_disposition") && <button disabled={task.busy}
          onClick={()=>submit("verify_disposition",order,{proof:{kind:"local",holder:row.holder,receipt:z.receipt}})}>核验本地凭证</button>}</>}
    </div>)}
    <Raw title="实际位置、引用与处置记录" data={row}/>
    {action && api.has("dispose_representation") && <form className="stack" onChange={clearConfirmation} onSubmit={e=>{
      e.preventDefault();
      const basis=new FormData(e.currentTarget).get("basis");
      submit("dispose_representation",row.representation,{instruction:{basis,action,withdrawalRef:order}});
    }}>
      <Field title="处置依据"><input required name="basis"/></Field>
      <label><input required type="checkbox"/>已核对表示及处置范围</label>
      <button disabled={task.busy}>确认{labels[action]}</button>
    </form>}
    {task.status}
  </div>
}

export function CopyTrail({api}:{api:Client}) {
  const [kind,setKind]=useState("withdrawal");
  const [ref,setRef]=useState("");
  const [cursor,setCursor]=useState<string>();
  const task=useTask<Copies>();
  const order=kind==="withdrawal" ? ref : undefined;
  function load(after?:string){
    setCursor(after);
    task.run(()=>order ? api.call("read_withdrawal",{view:"copies",after},order)
      : api.call("trace",{start:{target:{kind,ref}},direction:"forward",granularity:"copies",after}));
  }
  const page=task.data;
  return <div className="stack">
    <p>按撤回引用核查受影响位置。正常退出按原引用定位，已关闭的结果也可查证。删除凭证只覆盖对应的库内位置或原件版本，外部持有方另查。</p>
    <div className="grid">
      <Field title="定位依据"><select aria-label="定位依据" value={kind} onChange={e=>{setKind(e.target.value);setRef("");task.clear()}}>
        <option value="withdrawal">治理撤回</option><option value="submission">提交</option>
        <option value="source">来源</option><option value="content">内容版</option><option value="dataset">数据集</option>
        <option value="result">确定结果</option>
      </select></Field>
      <Field title="定位引用"><input value={ref} onChange={e=>{setRef(e.target.value);task.clear()}}/></Field>
    </div>
    <button disabled={!ref||task.busy} onClick={()=>load()}>定位副本</button>
    {task.status}
    {page && <>
      <p>{order && "已阻断 · "}共 {page.matched} 项 · 截止 {page.cutoff}{page.unresolved && " · 位置范围待核"}</p>
      {page.items.map(row=><CopyDetail key={row.representation} api={api} row={row} order={order} refresh={()=>load(cursor)}/>)}
      {page.nextAfter && <button onClick={()=>load(page.nextAfter)}>下一页</button>}
    </>}
  </div>
}

export function ExternalCheck({api,order,delivery,holder,canErase,refresh}:Refresh & {order:string;delivery:string;holder:string;canErase:boolean}){
  const task=useTask<void>();
  return <details><summary>核验外部处置材料</summary>
    <form className="stack" onChange={clearConfirmation} onSubmit={e=>{
      e.preventDefault();
      const data=new FormData(e.currentTarget);
      const proof={kind:"external",delivery,holder,evidence:data.get("material"),outcome:data.get("outcome"),
        observedAt:new Date(String(data.get("observed"))).toISOString(),outstanding:data.get("remaining")||null};
      task.run(async()=>{await api.call("verify_disposition",{proof},order);refresh()});
    }}>
      <Field title="材料引用"><input name="material" required/></Field>
      <Field title="材料所证时间（本地）"><input name="observed" type="datetime-local" step="any" required/></Field>
      <Field title="处置结果"><select aria-label="处置结果" name="outcome">
        <option value="notified">仅通知</option><option value="partial">部分完成</option>
        <option value="isolated">已隔离</option><option value="erased" disabled={!canErase}>已删除</option>
      </select></Field>
      {!canErase && <small>交付范围仍待核，暂不能按整笔已删除核销。</small>}
      <Field title="未决范围（仅通知或部分完成时必填）"><input name="remaining"/></Field>
      <label><input type="checkbox" required/>已核对持有方、材料及材料可证明的范围</label>
      <button disabled={task.busy}>记录外部核验</button>{task.status}
    </form>
  </details>
}
