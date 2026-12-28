const assert = require("node:assert/strict");
const session = require("./session.cjs");

session(async ({ source, first, last, delivery, receipts, page, click, text, field, fill, choose, sent, layouts }) => {
  await click("追溯与治理");
  await page.locator(".tabs").getByText("血缘追溯").click();
  await choose("起点", "result");
  await fill("确定结果引用", last);
  await choose("追溯粒度", "upstream");
  assert.equal(await field("字段路径（可选）").count(), 0);
  receipts.backward = await sent("血缘追溯", "lineage-queries");
  await text("上游生产 · 2 笔").waitFor();
  await text("上游生产记录").waitFor();
  await text(source).first().waitFor();
  await layouts("production");

  await choose("起点", "submission");
  assert.equal(await text("上游生产记录").count(), 0);
  await fill("提交引用", source);
  await fill("字段路径（可选）", "x");
  await choose("追溯粒度", "production");
  await fill("每页条数", "1");
  receipts.start = await sent("血缘追溯", "lineage-queries");
  receipts.tail = await sent("下一页", "lineage-queries");
  assert.equal(receipts.tail.truncated, false);

  await choose("起点", "delivery");
  await fill("交付引用", delivery);
  await sent("血缘追溯", "lineage-queries");
  await text(last).first().waitFor();
  await text("上游生产记录").waitFor();
  assert.equal(await text(first).count(), 0);
  assert.equal(await text(source).count(), 0);

  await page.locator(".tabs").getByText("发起撤回").click();
  await choose("起点", "calculation");
  assert.equal(await field("字段路径（可选）").count(), 0);
  await choose("起点", "result");
  await fill("确定结果引用", first);
  await page.locator('[name="path"]').fill("[]");
  assert.equal(await page.getByRole("button", { name: "确认停供" }).isDisabled(), true);
  await page.locator('[name="path"]').fill('["display"]');
  await text("实际路径 · display").waitFor();
  await fill("字段路径（可选）", "display");
  await fill("结果位置（从 0 开始）", "0");
  await fill("指令依据", "scoped");
  await fill("指令时间（本地）", "2021-01-01T08:00");
  const check = field("已核对指令与作用范围");
  await check.check();
  await page.getByTitle("字段路径（可选） · 添加子键").click();
  assert.equal(await check.isChecked(), false);
  assert.equal(await page.getByRole("button", { name: "确认停供" }).isDisabled(), true);
  await page.getByTitle("字段路径（可选） · 移除末级").click();
  await check.check();
  receipts.order = await sent("确认停供", "withdrawals");
  await text(receipts.order.withdrawalRef).waitFor();
});
