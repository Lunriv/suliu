const assert = require("node:assert/strict");
const session = require("./session.cjs");

session(async ({ dataset, run, updated, page, text, fill, click, sent, receipts, choose, calls }) => {
  await click("追溯与治理");
  await click("变化核查");
  await fill("数据集引用", dataset);
  const data = await sent("核查变化", "datasets/" + dataset + "/changes");
  assert.equal(data.current.quality, null);
  assert.equal(data.previous.quality, null);
  assert.equal(data.memberDelta, 1);
  assert.equal(data.qualityComparable, false);
  await text("成员变化 · +1").waitFor();
  await text("未提供质量判断").first().waitFor();
  assert.equal(await page.locator(".quality-counts").count(), 0);
  assert.equal(await text("质量口径可比").count(), 0);
  const current = updated ? data.refreshed : data.impact;
  const other = updated ? data.impact : data.refreshed;
  assert.deepEqual(other.items, []);
  assert.equal(current.items.length, 1);
  const section = page.getByRole("region", {name:updated ? "已按本次选择更新的任务" : "仍依赖对照版的任务"});
  await section.getByText(run).waitFor();
  receipts.impact = current.items[0];
  await click("运行与反馈");
  await choose("查找方式", "run");
  await fill("运行引用", run);
  await sent("查证进度", "runs/" + run);
  if (updated) {
    await page.getByRole("heading", {name:/持续维护/}).waitFor();
    assert.equal(await page.getByText(/按原输入重算/).count(), 0);
  } else {
    await text("按原输入重算 · copy").waitFor();
  }
  assert.equal(calls.filter(([m]) => m === "POST").length, 0);
});
