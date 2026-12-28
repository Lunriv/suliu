const assert = require("node:assert/strict");
const session = require("./session.cjs");

session(async ({ pair, start, end, cut, resumed, page, receipts, click, field, text, fill, choose, sent, layouts }) => {
  await click("追溯与治理");
  await click("身份认定");
  for (const [i, side] of [pair.left, pair.right].entries()) {
    await fill(i ? "右端域" : "左端域", side.domain);
    await field("原始提交引用").nth(i).fill(side.submission);
    await field("原提交位置（从 0 开始）").nth(i).fill(String(side.position));
  }
  await fill("身份范围", pair.scopeKey);
  await fill("有效起点", start);
  await fill("有效截止", end);
  await fill("身份依据", "candidate");
  receipts.candidate = await sent("提请核实", "identity-links");
  await text("待核").first().waitFor();
  await choose("身份操作", "confirm");
  await fill("身份依据", "confirmed");
  const checkbox = field("已核对身份决定和有效范围");
  await checkbox.check();
  const stale = page.waitForResponse((r) => r.url().endsWith("/identity-links"));
  await click("确认关系");
  assert.equal((await stale).status(), 409);
  await page.getByRole("alert").waitFor();
  assert.equal(await field("身份范围").inputValue(), pair.scopeKey);
  await fill("前次身份决定", receipts.candidate.record.decision);
  assert.equal(await checkbox.isChecked(), false);
  await checkbox.check();
  receipts.agreed = await sent("确认关系", "identity-links");
  await text("已确认同一实体").waitFor();
  await choose("身份操作", "release");
  assert.equal(await field("身份结论").count(), 0);
  await fill("前次身份决定", receipts.agreed.record.decision);
  await fill("有效起点", cut);
  await fill("有效截止", resumed);
  await fill("身份依据", "released");
  await checkbox.check();
  receipts.released = await sent("解除关系", "identity-links");
  await text("关系已解除").waitFor();
  await layouts("identity");
});
