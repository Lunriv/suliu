const assert = require("node:assert/strict");
const session = require("./session.cjs");

session(async ({ ref, dataset, requirement, model, page, calls, receipts, click, field, text, fill, sent, layouts }) => {
  await click("清洗与转换");
  await click("确定结果");
  await fill("结果引用", ref);
  await click("查看可用操作");
  await text("当前状态 · 可用").waitFor();
  await fill("领取上限（可选）", "1");
  await text("将原结果采用到数据集").click();
  await fill("目标数据集", dataset);
  await fill("目标模型修订", model);
  await fill("质量要求修订", requirement);
  await fill("预期前次采用", ref);
  await fill("采用依据", "verified");
  const confirm = field("确认按原结果和指定前版采用");
  await confirm.check();
  const conflict = page.waitForResponse((r) => r.url().endsWith("/adoptions"));
  await click("采用原结果");
  assert.equal((await conflict).status(), 409);
  await page.getByRole("alert").waitFor();
  assert.equal(await field("目标模型修订").inputValue(), model);
  await fill("预期前次采用", "");
  assert.equal(await confirm.isChecked(), false);
  await confirm.check();
  const request = page.waitForRequest((r) => r.url().endsWith("/adoptions"));
  receipts.adoption = await sent("采用原结果", "datasets/" + dataset + "/adoptions");
  assert.deepEqual((await request).postDataJSON().candidate, {
    resultRef: ref, requirement, modelRevision: model, expectedSelection: null, basis: "verified",
  });
  await text(receipts.adoption.selection).waitFor();
  await layouts("adopt");
  assert(!calls.some(([, p]) => /\/(queries|evaluations|deliveries|calculations)$/.test(p)));
  await text("停用结果").click();
  await fill("停用依据", "manual");
  await field("确认停止该引用的后续使用").check();
  await sent("确认停用", "results/" + ref + "/closures");
  await text("当前状态 · 已停用").waitFor();
  assert.equal(await text("当前状态 · 可用").count(), 0);
  assert.equal(await page.getByRole("button", { name: "领取原结果" }).count(), 0);
});
