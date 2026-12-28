const assert = require("node:assert/strict");
const session = require("./session.cjs");

session(async ({ ref, receipts, page, field, click, text, fill, choose, sent, layouts }) => {
  await click("清洗与转换");
  await choose("输入类型", "result");
  await fill("确定结果引用", ref);
  await choose("步骤类型", "aggregate");
  await choose("聚合方式", "avg");
  await fill("度量键", "mean");
  await field("使用上游合计与有效数").check();
  await fill("合计字段", "mean");
  await fill("有效数字段", "valid");
  await choose("执行方式", "evaluate");
  const blocked = page.waitForResponse((r) => r.url().endsWith("/evaluations"));
  await click("执行求值");
  assert.equal((await blocked).status(), 422);
  await page.getByRole("alert").filter({ hasText: "无法确认合计与有效数" }).waitFor();
  assert.equal(await field("有效数字段").inputValue(), "valid");

  await fill("合计字段", "total");
  const request = page.waitForRequest((r) => r.url().endsWith("/evaluations"));
  const answer = receipts.answer = await sent("执行求值", "evaluations");
  const { inputs, definition } = (await request).postDataJSON().evaluation;
  assert.deepEqual(inputs[0].target, { kind: "result", ref });
  assert.deepEqual(definition.nodes[0].measures[0], { key: "mean", op: "avg", path: ["total"], denominator: ["valid"] });
  assert.deepEqual(answer.outputs[0].rows, [{ mean: "25.00" }]);
  await page.locator('dd[data-output="mean"]').getByText("25.00", { exact: true }).waitFor();
  await text("度量依据 · 1 组").click();
  await page.getByRole("columnheader", { name: "分母", exact: true }).waitFor();
  await page.getByRole("cell", { name: "40", exact: true }).waitFor();
  await layouts("components");
});
