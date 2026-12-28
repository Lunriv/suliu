const assert = require("node:assert/strict");
const session = require("./session.cjs");

session(async ({ dataset, delivery, page, click, fill, choose, text, calls, receipts, sent }) => {
  await click("数据探索");
  await click("正式供应");
  await page.getByTitle(dataset, { exact: true }).click();
  await click("加入 dataset");
  await choose("接收方式", "file");
  await fill("每卷条数（留空为单卷）", "1");
  if (delivery) {
    await text("续领或重传原卷").click();
    await fill("原交付引用", delivery);
    const basis = await sent("查证原卷", "deliveries/" + delivery);
    assert.deepEqual(basis.confirmed, [0]);
    assert(!calls.some(([method]) => method === "POST"));
    await fill("领取卷号", "1");
    receipts.resumed = await sent("按原交付领取", "deliveries");
    await text("本卷原始字节已与平台摘要核对。").waitFor();
  }
  receipts.first = await sent("新建交付并领取首卷", "deliveries");
  await text("本卷原始字节已与平台摘要核对。").waitFor();
  assert.equal(receipts.first.volume.number, 0);
});
