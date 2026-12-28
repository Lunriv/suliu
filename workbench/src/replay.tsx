import { type Client, type Spec, coverage, reasonText } from "./api";
import type { Evaluated } from "./calculation";
import { compareDeliveries } from "./compare";
import { Box, Values } from "./forms";
import { Delivery, type WorkspaceProps } from "./results";
import { Count, Raw, Ref, useTask } from "./ui";

type WorkOutput = {
  port: string; available: boolean; expiresAt: string; resultRef?: string; selectionRef?: string; reused: boolean;
  unavailableReason?: "expired" | "closed" | "unavailable";
};
export type Ticket = {
  taskRef: string; action: "evaluate" | "maintain"; runRef: string; runNumber: number;
  acceptedAt: string; status: string; reason?: string; requestedAt?: string; stopped?: boolean;
  expiresAt?: string; deadline?: string; remaining?: string[];
  attempts?: {
    attemptRef: string; port: string; outcome?: string; claimedAt: string; finishedAt?: string;
    reserved?: string; actual?: string; unit?: string;
  }[];
  outputs?: WorkOutput[];
};
export const statuses: Record<string, string> = {
  queued: "已排队", running: "运行中", deferred: "已延期", completed: "已完成", cancelled: "已取消", failed: "失败", expired: "已过期",
};
export const inactive = { expired: "已到期", closed: "已停用", unavailable: "当前不可用" };
const replay = ["register_work", "recomputeRun"] as const;
const inspect = ["inspect_work", "inspectRun"] as const;
const take = ["take_result", "takeResult"] as const;

async function deliver(api: Client, resultRef: string) {
  const spec = await api.call<Spec>("capabilities", { resultRef });
  if (!api.permits(take, spec, "result")) throw new Error("此结果当前未开放完整领取，无法核对。");
  return api.call<Evaluated>(take, { kind: "result", resultRef }, undefined, spec);
}

function Compare({ api, verify, port, original, rebuilt }: WorkspaceProps & {
  port: string; original: string; rebuilt: string;
}) {
  const first = useTask<Evaluated>();
  const second = useTask<Evaluated>();
  function receipt(title: string, ref: string, task: typeof first) {
    const item = task.data?.outputs[0];
    return <div className="entry-main">
      <strong>{title}结果</strong>
      <Ref name="结果引用" value={ref} />
      {!task.data && <button type="button" disabled={task.busy} onClick={() => task.run(() => deliver(api, ref))}>
        领取{title}结果
      </button>}
      {task.status}
      {task.data?.deliveryRef && <Delivery api={api} verify={verify} id={task.data.deliveryRef} name={title + "交付引用"} />}
      {item && <>
        <p>{item.rows?.length ?? 0} 项 · {coverage[item.coverage]}{item.truncated && " · 已截断"}</p>
        <Raw title={"核查" + title + "交付"} data={task.data} />
      </>}
    </div>;
  }
  return <div className="entry-main">
    <p>两次领取分别核对当前权限，并各产生一次正文交付。比较仅针对这两次交付。</p>
    <div className="comparison">
      {receipt("维护", original, first)}
      {receipt("重算", rebuilt, second)}
    </div>
    {first.data && second.data && <strong role="status">{compareDeliveries(first.data, second.data, port)}</strong>}
  </div>;
}

export function Recompute({ api, verify, runRef, output }: WorkspaceProps & { runRef: string; output: WorkOutput }) {
  const ticket = useTask<Ticket>();
  const state = useTask<Ticket>();
  if (!api.permits(replay) || !api.permits(inspect)) return null;
  const { port, resultRef } = output;
  const job = ticket.data;
  const run = state.data;
  const result = run?.outputs?.find((item) => item.port === port);
  return <details>
    <summary>按原输入重算 · {port}</summary>
    {!job ? <form className="entry-main" onSubmit={(e) => {
      e.preventDefault();
      const f = Values(e.currentTarget);
      ticket.run(() => api.call(replay, { port, expiresAt: f.text("expires"), deadline: f.maybe("deadline") }, runRef));
    }}>
      <small>单独计算此端的全量结果，另计用量，不改变采用选择或正式供应。</small>
      <div className="fields">
        <Box name="expires" title="重算结果保留至" placeholder="带时区的时间" />
        <Box name="deadline" title="重算期限（可选）" optional placeholder="带时区的时间" />
      </div>
      <div><button disabled={ticket.busy}>提交本端重算</button></div>
      {ticket.status}
    </form> : <div className="entry-main">
      <div className="row">
        <strong>独立重算 <Count>{statuses[run?.status ?? job.status]}</Count></strong>
        {!result && <button type="button" disabled={state.busy} onClick={() => state.run(() =>
          api.call(inspect, {}, job.runRef))}>查看重算进度</button>}
      </div>
      <Ref name="重算任务引用" value={job.taskRef} />
      <Ref name="重算运行引用" value={job.runRef} />
      {state.status}
      {run?.reason && <p className="warning">{reasonText(run.reason)} · {run.reason}</p>}
      {result && (result.available && result.resultRef && output.available && resultRef
        ? <Compare api={api} verify={verify} port={port} original={resultRef} rebuilt={result.resultRef} />
        : <>
          {result.resultRef && <Ref name="重算结果引用" value={result.resultRef} />}
          <p>至少一份结果当前不可用，无法核对两次完整交付。</p>
        </>)}
    </div>}
  </details>;
}
