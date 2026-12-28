const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const { createHash } = require("node:crypto");
const session = require("./session.cjs");

session(async ({ ref, page, calls, receipts, click, field, text, fill, choose, sent, layouts }) => {
  await fill("切面引用", ref);
  await click("读取能力");
  await choose("接收方式", "file");
  await fill("每卷条数（留空为单卷）", "1");
  assert(!calls.some(([method]) => method === "POST"));
  const parts = receipts.parts = [];
  async function save(name) {
    const pending = page.waitForResponse((res) => res.url().endsWith("/deliveries"));
    await click(name);
    const res = await pending;
    assert(res.ok(), await res.text());
    await text("本卷原始字节已与平台摘要核对。").waitFor();
    const transfer = page.waitForEvent("download");
    await page.getByRole("link", { name: "保存本卷" }).click();
    const data = await fs.readFile(await (await transfer).path());
    assert.equal(createHash("sha256").update(data).digest("hex"), res.headers()["x-volume-sha256"]);
    assert.deepEqual(data, await res.body());
    const part = JSON.parse(data.toString("utf8"));
    parts.push(part);
    assert.equal(part.deliveryRef, parts[0].deliveryRef);
    assert.equal(part.volume.volumeCount, 3);
  }
  await save("新建交付并领取首卷");
  await text("续领或重传原卷").click();
  const refKey = parts[0].deliveryRef;
  assert.equal(await field("原交付引用").inputValue(), refKey);
  const basis = () => sent("查证原卷", "deliveries/" + refKey);
  assert.deepEqual((await basis()).confirmed, [0]);
  await fill("领取卷号", "2");
  await save("按原交付领取");
  assert.deepEqual((await basis()).confirmed, [0, 2]);
  await layouts("exchange");
  await fill("领取卷号", "1");
  await save("按原交付领取");
  assert.deepEqual((await basis()).confirmed, [0, 1, 2]);

  // 模拟下行校验失败。服务器提供了字节，页面拒绝让用户把坏卷存成有效结果。
  await page.route("**/api/v1/deliveries", async (route) => {
    const response = await route.fetch();
    await route.fulfill({ response, headers: { ...response.headers(), "x-volume-sha256": "0".repeat(64) } });
  }, { times: 1 });
  await fill("领取卷号", "1");
  await click("按原交付领取");
  await page.getByRole("alert").filter({ hasText: "未通过校验" }).waitFor();
  assert.equal(await page.getByRole("link", { name: "保存本卷" }).count(), 0);
  await choose("接收方式", "inline");
  receipts.direct = await sent("运行查询", "queries");
  await text("甲").first().waitFor();
});
