const assert = require("node:assert/strict");
const session = require("./session.cjs");

session(async ({ ref, page, receipts, click, fill, choose, sent, layouts }) => {
  await click("检索与分析");
  await click("统计分析");
  await fill("观察对象引用", ref);
  await choose("分析方法", "contribution");
  await fill("观测字段", "x");
  await fill("分组字段", "category");
  await fill("时期字段", "period");
  await fill("基准期", "old");
  await fill("本期", "new");
  receipts.groups = await sent("计算并查看", "analyses");
  const table = page.locator(".report");
  await table.getByText("-5", { exact: true }).waitFor();
  assert.deepEqual((await table.locator('td[data-label="变化量"]').allTextContents()).sort(), ["-5", "5"]);
  await layouts("groups");
  await choose("分析方法", "frequency");
  assert.equal(await table.count(), 0);
  await fill("观测字段", "category");
  receipts.frequencies = await sent("计算并查看", "analyses");
  await table.getByText("次数", { exact: true }).waitFor();
  assert.deepEqual(await table.locator('td[data-label="次数"]').allTextContents(), ["3", "2"]);
});
