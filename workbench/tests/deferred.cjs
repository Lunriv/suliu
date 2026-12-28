const assert = require("node:assert/strict");
const session = require("./session.cjs");

session(async ({ task, run, resume, account, page, receipts, calls, click, text, fill, choose, sent, layouts }) => {
  await click("运行与反馈");
  if (resume) {
    await click("预算");
    await choose("预算操作", "adjust");
    await fill("预算引用", account);
    await fill("预期前版", "1");
    await fill("额度上限", "2");
    await fill("预算依据", "approved");
    const updated = await sent("调整预算", "budgets/" + account + "/changes");
    assert.equal(updated.available, "1");
    await click("任务");
  }
  const path = "tasks/" + task;
  await fill("任务引用", task);
  const before = await sent("查证进度", path);
  assert.equal(before.status, "deferred");
  assert.deepEqual(before.remaining, ["second"]);
  await text("尚未完成 · second").waitFor();
  await choose("后续操作", resume ? "resume" : "cancel");
  if (!resume) await fill("停止依据", "user stopped");
  let latest = await sent(resume ? "确认续做原运行" : "确认停止原运行",
    path + (resume ? "/attempts" : "/cancellations"));
  assert.equal(latest.runRef, run);
  if (!resume) assert(latest.stopped && latest.requestedAt);
  for (let i = 0; i < 15 && (!latest.outputs || ["queued", "running"].includes(latest.status)); i++) {
    latest = await sent("查看最近运行", path);
  }
  assert.equal(latest.status, resume ? "completed" : "cancelled");
  assert.equal(latest.runRef, run);
  assert.deepEqual(latest.outputs[0], before.outputs[0]);
  await text(resume ? "已完成" : "已取消").first().waitFor();
  await page.getByText(/^执行尝试与消耗/).click();
  await text("已生成").first().waitFor();
  await layouts(resume ? "resumed" : "cancelled");
  assert(!calls.some(([method, route]) => method === "POST" && route.endsWith("/deliveries")));
  receipts.latest = latest;
});
