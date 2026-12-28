const assert = require("node:assert/strict");
const session = require("./session.cjs");

session(async ({ startsAt, endsAt, expires, calls, receipts, click, text, field, page, fill, choose, sent, layouts }) => {
  await click("运行与反馈");
  await click("预算");
  await choose("预算操作", "create");
  await fill("起始时间", startsAt);
  await fill("结束时间", endsAt);
  await fill("额度上限", "2");
  await fill("预算依据", "approved");
  const budget = receipts.budget = await sent("设定预算", "budgets");
  assert.equal(budget.available, "2");

  await click("清洗与转换");
  await choose("步骤类型", "values");
  await fill("常量", "7");
  await choose("执行方式", "work");
  await fill("委托键（用于查回原任务）", "background");
  await fill("任务结果保留至", expires);
  const ticket = receipts.first = await sent("提交后台任务", "tasks");
  await click("运行与反馈");
  await choose("查找方式", "key");
  await fill("原委托键", "background");
  let info = await sent("查证进度", "tasks");
  async function completed() {
    assert(!Object.hasOwn(info, "outputs"));
    for (let i = 0; i < 15 && (!info.outputs || ["queued", "running"].includes(info.status)); i++) {
      info = await sent("查看最近运行", "tasks/" + ticket.taskRef);
    }
    assert.equal(info.status, "completed", JSON.stringify(info));
    await text("已完成").first().waitFor();
  }
  await completed();
  assert.equal(info.runRef, ticket.runRef);
  await layouts("running");
  assert(!calls.some(([method, path]) => method === "POST" && path.endsWith("/deliveries")));
  await click("核对结果权限");
  await click("查看可用操作");
  receipts.taken = await sent("领取原结果", "deliveries");
  await text("7").first().waitFor();
  await choose("后续操作", "repeat");
  await fill("新结果保留至", expires);
  info = await sent("确认独立复算", "tasks/" + ticket.taskRef + "/runs");
  await completed();
  assert.notEqual(info.runRef, ticket.runRef);
  await choose("查找方式", "run");
  await fill("运行引用", ticket.runRef);
  await sent("查证进度", "runs/" + ticket.runRef);
  await choose("后续操作", "repeat");
  await fill("新结果保留至", expires);
  const conflict = page.waitForResponse((r) => r.url().endsWith("/tasks/" + ticket.taskRef + "/runs"));
  await click("确认独立复算");
  assert.equal((await conflict).status(), 409);
  await page.getByRole("alert").filter({ hasText: "核对最近运行" }).waitFor();
  assert.equal(await field("新结果保留至").inputValue(), expires);
  assert.equal(await field("运行引用").inputValue(), ticket.runRef);
  const latest = await sent("查看最近运行", "tasks/" + ticket.taskRef);
  assert.equal(latest.runRef, info.runRef);
  receipts.closedRef = latest.outputs[0].resultRef;
  await click("核对结果权限");
  await click("查看可用操作");
  await text("停用结果").click();
  await fill("停用依据", "obsolete");
  await field("确认停止该引用的后续使用").check();
  await sent("确认停用", "results/" + receipts.closedRef + "/closures");
  await sent("查看最近运行", "tasks/" + ticket.taskRef);
  await text("result · 已停用").waitFor();
  assert.equal(await page.getByRole("button", { name: "核对结果权限" }).count(), 0);
  await click("预算");
  await fill("预算引用", budget.budgetRef);
  const balance = await sent("查看余额", "budgets/" + budget.budgetRef);
  assert.equal(balance.available, "0");
  assert.equal(balance.settled, "2");
});
