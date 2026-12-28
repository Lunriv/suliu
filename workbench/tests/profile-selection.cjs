const assert = require("node:assert/strict");
const session = require("./session.cjs");

session(async ({ dataset, selections, page, calls, click, text, sent, fill, field, choose, layouts, receipts }) => {
  await click("追溯与治理");
  await click("变化核查");
  await fill("数据集引用", dataset);
  await fill("数据集分区（按需）", "north");
  await fill("本次采用选择（可选）", selections[1]);
  await fill("对照采用选择（可选）", selections[0]);
  const changes = await sent("核查变化", "datasets/" + dataset + "/changes");
  const lookups = calls.filter(([, path]) => path.endsWith("/capabilities")).length;
  await click("带入画像对照");
  await text("沿用变化核查的两次采用").waitFor();
  assert.equal(calls.filter(([, path]) => path.endsWith("/capabilities")).length, lookups + 2);
  assert(!calls.some(([, path]) => path.endsWith("/profiles")));
  assert.equal(await text(selections[2]).count(), 0);
  const request = page.waitForRequest((r) => r.url().endsWith("/profiles"));
  const result = await sent("生成画像", "profiles");
  const args = (await request).postDataJSON();
  const pinned = (version) => ({
    role: "dataset", ordinal: 0, revision: version.modelRevision,
    target: { kind: "dataset", ref: dataset, knownAt: version.adoptedAt, scopeKey: "north", selections: [version.selection] },
  });
  assert.deepEqual(args.inputs, [pinned(changes.current)]);
  assert.deepEqual(args.reference, pinned(changes.previous));
  assert.deepEqual(args.paths, [["v"]]);
  receipts.current = result.current;
  receipts.reference = result.reference;
  await text("v · 取值范围变化").waitFor();
  await layouts("selection", page.getByText("沿用变化核查的两次采用"));
  await click("重新选择画像对象");
  assert.equal(await field("画像对象引用").inputValue(), "");
  assert.equal(await text(selections[1]).count(), 0);
  for (const [label, version] of [["画像对象", changes.current], ["对照切面", changes.previous]]) {
    if (label === "对照切面") await field("与另一切面对照").check();
    await choose(label + "类型", "dataset");
    await fill(label + "引用", dataset);
    await text("分区、时间与固定选择").last().click();
    await field("分区键").last().fill("north");
    await field("获知截止").last().fill(version.adoptedAt);
  }
  const manual = await sent("生成画像", "profiles");
  assert.deepEqual(manual.current.input, receipts.current.input);
  assert.deepEqual(manual.reference.input, receipts.reference.input);
  assert.deepEqual(manual.workRefs, []);
});
