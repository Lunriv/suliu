const assert = require("node:assert/strict");
const session = require("./session.cjs");

session(async ({ current, prior, held, page, calls, click, sent, text, fill, field, layouts, receipts }) => {
  await click("检索与分析");
  await click("数据画像");
  await fill("画像对象引用", current);
  const consent = await sent("读取输入说明", "capabilities");
  const op = consent.operations.find((item) => item.operation === "profile");
  assert(op.bindings.some((binding) => binding.operationId === "profileData"));
  await field("与另一切面对照").check();
  await fill("对照切面引用", prior);
  const first = receipts.first = await sent("生成画像", "profiles");
  await text("1 个待核问题").waitFor();
  assert.equal(first.current.input.target.ref, current);
  assert.equal(first.reference.input.target.ref, prior);
  assert.equal(first.workRefs.length, 2);
  assert.deepEqual(first.questions.map((q) => q.path), [["x"]]);
  assert.equal(await page.getByRole("table", { name: "id的字段统计" }).getByText("均值").count(), 0);
  await text("精确均值 · 26 / 5").waitFor();
  await layouts("profile", page.getByRole("heading", { name: /数据画像 · 已观察/ }));
  const reused = receipts.reused = await sent("生成画像", "profiles");
  await text(reused.deliveryRef).first().waitFor();
  assert.notEqual(first.deliveryRef, reused.deliveryRef);
  assert.deepEqual(reused.workRefs, []);
  for (const side of ["current", "reference"]) {
    assert(reused[side].reused);
    assert.equal(reused[side].profileRef, first[side].profileRef);
  }
  await click("带入主动探索 · x · 取值范围变化");
  await text("待核问题 · x · 取值范围变化").waitFor();
  assert(!calls.some(([, path]) => path.endsWith("/explorations")));
  await field("指定独立核验材料").check();
  await fill("留出材料引用", held);
  const request = page.waitForRequest((entry) => entry.url().endsWith("/explorations"));
  receipts.explore = await sent("开始探索", "explorations");
  const args = (await request).postDataJSON();
  assert.deepEqual(args.inputs, [reused.current.input]);
  assert.deepEqual(args.reference, reused.reference.input);
  assert.deepEqual(args.paths, [["x"]]);
  assert.equal(args.confirmation.target.ref, held);
  await text("支持 · 已核独立").waitFor();
  await text(receipts.explore.validation.claimRef).first().waitFor();
  assert(!calls.some(([, path]) => path.includes("/findings")));
  await layouts("question", page.getByRole("heading", { name: /个候选/ }));
  await click("重新选择探索对象");
  assert.equal(await field("探索对象引用").inputValue(), "");
  assert.equal(await text(reused.current.profileRef).count(), 0);
});
