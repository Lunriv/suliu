const assert = require("node:assert/strict");
const session = require("./session.cjs");

session(async ({ target, prior, retained, page, click, text, sent, fill, choose, field, layouts, receipts }) => {
  await click("检索与分析");
  await click("数据画像");
  await fill("画像对象引用", target);
  if (prior) {
    await field("与另一切面对照").check();
    await fill("对照切面引用", prior);
    receipts.deferred = await sent("生成画像", "profiles");
    await page.getByText("可用额度不足", { exact: false }).waitFor();
    await text("本次新增计量 · 1 项").click();
    await text(receipts.deferred.workRefs[0]).first().waitFor();
    assert.equal(await page.getByRole("button", { name: "查证交付" }).count(), 0);
    assert.equal(await page.getByRole("table").count(), 0);
    return;
  }

  const consent = await sent("读取输入说明", "capabilities");
  const rules = consent.operations.find((op) => op.operation === "profile").constraints;
  assert.deepEqual(rules.explicitPaths, [["textual"]]);
  await page.getByText("可测长度 · textual", { exact: false }).waitFor();
  for (const [i, key] of ["x", "textual"].entries()) {
    await click("添加画像字段");
    const select = field("选择画像字段 " + (i + 1));
    assert.deepEqual(await select.locator("option:not([disabled])").evaluateAll((items) =>
      items.map((item) => JSON.parse(item.value))), rules.paths);
    await select.selectOption(JSON.stringify([key]));
  }
  const result = await sent("生成画像", "profiles");
  assert.deepEqual(result.current.fields.map((f) => f.path[0]).sort(), ["textual", "x"]);
  await text("精确均值 · 1 / 1500").waitFor();
  await text("9007199254740993.001").waitFor();
  const counts = page.getByRole("table", { name: "x的字段统计" }).locator("td");
  assert.deepEqual((await counts.allTextContents()).slice(0, 4), ["3", "1", "1", "3"]);
  assert(!/样本原文|另外内容|"hidden"/.test(await page.locator("body").textContent()));
  await layouts("profile-exact", page.getByRole("table", { name: "x的字段统计" }));
  await field("与另一切面对照").check();
  await choose("画像对象类型", "result");
  assert.equal(await field("画像字段 1").count(), 0);
  assert.equal(await field("与另一切面对照").count(), 0);
  assert.equal(await field("对照切面引用").count(), 0);
  await fill("画像对象引用", retained);
  await sent("读取输入说明", "capabilities");
  const request = page.waitForRequest((r) => r.url().endsWith("/profiles"));
  const report = await sent("生成画像", "profiles");
  const body = (await request).postDataJSON();
  assert(!("paths" in body) && !("reference" in body));
  await text("精确均值 · 1 / 1500").waitFor();
  assert.equal(await page.getByRole("button", { name: /带入主动探索/ }).count(), 0);
  receipts.retained = report.current;
});
