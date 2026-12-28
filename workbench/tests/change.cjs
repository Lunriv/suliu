const assert = require("node:assert/strict");
const session = require("./session.cjs");

session(async ({ original, target, selection, key, receipts, page, field, click, text, fill, choose, sent, layouts }) => {
  async function reviews() {
    await click("运行与反馈");
    await click("改进评审");
  }
  await reviews();
  await choose("改进评审", "create");
  await choose("比较指标", original.objective);
  await fill("指标上限", String(original.ceiling));
  await fill("观察期（毫秒）", String(original.observationMs));
  await fill("基线实发", original.baseline.join("\n"));
  await fill("候选实发", original.candidate.join("\n"));
  await fill("比较限制", original.limitations.join("\n"));
  await fill("评审依据", original.basis);
  const proposal = await sent("比较两组交付", "changes");
  assert.equal(proposal.status, "reviewed");
  assert.equal(proposal.finding, "unchanged");
  const path = "changes/" + proposal.changeRef;
  async function action(mode) {
    await choose("改进评审", mode);
    await fill("评审引用", proposal.changeRef);
    if (mode !== "inspect") await fill("评审依据", "confirmed");
  }
  await action("adopt");
  await fill("实际供应选择", selection);
  const accepted = await sent("记录采用", path + "/reviews");
  assert.equal(accepted.status, "observing");
  await action("observe");
  await fill("观察期实发", original.candidate[0]);
  const stale = page.waitForResponse((r) => r.url().endsWith(path + "/reviews"));
  await click("补充观察");
  assert.equal((await stale).status(), 409);
  await page.getByRole("alert").filter({ hasText: "采用后的实发" }).waitFor();
  assert.equal(await field("评审引用").inputValue(), proposal.changeRef);

  await click("数据探索");
  await click("正式供应");
  await page.getByTitle(target, { exact: true }).click();
  await click("加入 dataset");
  await fill("输出键", key);
  const fresh = await sent("运行查询", "queries");
  await reviews();
  await action("observe");
  await fill("观察期实发", fresh.deliveryRef);
  const closed = await sent("补充观察", path + "/reviews");
  assert.equal(closed.status, "closed");
  await action("inspect");
  receipts.report = await sent("查看评审", path);
  assert.deepEqual(receipts.report, closed);
  await text("观察").first().waitFor();
  await layouts("change");
});
