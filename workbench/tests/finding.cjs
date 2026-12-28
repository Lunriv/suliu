const assert = require("node:assert/strict");
const session = require("./session.cjs");

session(async ({ issue, receipts, page, field, click, text, fill, choose, sent, layouts }) => {
  const path = "findings/" + issue.findingRef;
  await click("检索与分析");
  await click("正式发现");
  async function lookup(revision) {
    await choose("发现操作", "read");
    await fill("发现引用", issue.findingRef);
    await fill("查阅版号", String(revision));
    const result = await sent("查阅发现", path + "/revisions/" + revision);
    return result;
  }
  const read = await lookup(issue.revision);
  assert.equal(read.status, "active");
  await text("用于临时计算").click();
  assert.equal(await field("取用方式").count(), 0);
  assert.equal(await field("独立复算").count(), 0);
  assert.equal(await field("执行方式").locator("option").count(), 2);
  const columns = ["value", "numerator", "denominator"];
  for (const [i, key] of columns.entries()) {
    if (i) await click("添加输出字段");
    await field("输出键").nth(i).fill(key);
    await field("选择字段路径").nth(i).selectOption(JSON.stringify([key]));
  }
  const request = page.waitForRequest((r) => r.url().endsWith("/queries"));
  receipts.answer = await sent("运行临时查询", "queries");
  const args = (await request).postDataJSON();
  assert.equal(args.kind, "calculation");
  assert.deepEqual(args.evaluation.inputs[0].target, read.claims[0].calculationInput.target);
  const port = page.locator(".result-port");
  await port.getByText("显式空", { exact: true }).waitFor();
  await port.getByText("本次计算不增加观察", { exact: false }).waitFor();
  await port.getByText("本次实际输入 · 1").click();
  await port.getByText("正式发现 · 第 " + issue.revision + " 版").first().waitFor();
  await layouts("finding-input", page.getByRole("heading", { name: /执行结果/ }));
  await choose("步骤类型", "aggregate");
  assert.equal(await port.count(), 0);
  await choose("执行方式", "evaluate");
  receipts.count = await sent("执行求值", "evaluations");
  await port.locator('dd[data-output="count"]').getByText("1", { exact: true }).waitFor();

  await choose("发现操作", "withdraw");
  await fill("发现引用", issue.findingRef);
  await fill("预期前版", String(issue.revision));
  await fill("决定依据", "withdrawn");
  await field("确认撤销此发现").check();
  const withdrawn = await sent("撤销发现", path + "/revisions");
  const result = await lookup(withdrawn.revision);
  assert.equal(result.status, "withdrawn");
  await text("已撤销").first().waitFor();
  assert.equal(await text("用于临时计算").count(), 0);
});
