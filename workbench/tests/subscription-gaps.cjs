const assert = require("node:assert/strict");
const session = require("./session.cjs");

session(async ({ path, page, receipts, click, fill, sent, layouts }) => {
  await click("运行与反馈");
  await click("连续供应");
  await fill("订阅引用", path.split("/")[1]);
  const first = await sent("查询进度", path);
  const cursor = first.partitions[0].nextGap;
  assert(cursor > 0);
  const next = `从位置 ${cursor} 继续查看`;
  await page.getByRole("button", { name: next }).waitFor();
  assert.equal(await page.getByText(`0 至 ${cursor - 1}`, { exact: true }).count(), 2);
  await layouts("subscription-gaps");
  receipts.second = await sent(next, path);
  const second = receipts.second.partitions[0];
  assert.equal(second.receiptGaps[0], cursor);
  assert.equal(second.nextReceipt, 0);
  await page.getByRole("button", { name: `从位置 ${second.nextGap} 继续查看` }).waitFor();
  assert.equal(await page.getByText(`${cursor} 至 ${second.nextGap - 1}`, { exact: true }).count(), 2);
  assert.deepEqual(await sent("重查本代进度", path), first);
});
