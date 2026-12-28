const assert = require("node:assert/strict");
const session = require("./session.cjs");

session(async ({ ref, revision, calls, receipts, page, field, text, click, fill, choose, sent, layouts }) => {
  await click("清洗与转换");
  if (revision) await click("确定结果");
  await fill("结果引用", ref);
  if (revision) {
    // 模拟协议只对领取动作增加新条件。查询仍可用，页面不会擅自提交领取。
    await page.route((url) => url.pathname.endsWith("/capabilities") && url.searchParams.get("resultRef") === ref,
      async (route) => {
        const response = await route.fetch();
        const json = await response.json();
        json.operations.find((o) => o.operation === "take_result").conditions.push("unrecognised_requirement");
        await route.fulfill({ response, json });
      }, { times: 1 });
    await click("查看可用操作");
    await text("部分操作的条件或输出格式暂不支持，仍可使用其他已开放的操作。").waitFor();
    await page.getByRole("button", { name: "查询原结果" }).waitFor();
    assert.equal(await page.getByRole("button", { name: "领取原结果" }).count(), 0);
  }
  await click("查看可用操作");
  await click("添加领取字段");
  await choose("选择领取字段 1", JSON.stringify(["display"]));
  assert.equal(await text("部分操作的条件或输出格式暂不支持，仍可使用其他已开放的操作。").count(), 0);
  assert.equal(await page.getByRole("button", { name: "作为修订调用输入" }).count(), revision ? 1 : 0);
  assert.equal(await page.getByRole("button", { name: "作为新计算输入" }).count(), 0);
  assert.equal(await text("停用结果").count(), 0);
  assert(!calls.some(([method, path]) => method === "POST" || path.includes("/results/") || path.includes("/catalog")));
  receipts.take = await sent("领取原结果", "deliveries");
  await text("second").waitFor();
  assert.equal(await text("first").count(), 0);
  await layouts(revision ? "consumer" : "result-only");
  if (revision) {
    await page.evaluate(() => Object.defineProperty(navigator, "clipboard", { value: undefined }));
    await page.getByTitle("复制交付引用", { exact: true }).click();
    await text("浏览器未允许自动复制，请手动复制引用。").waitFor();
    assert.equal(await page.evaluate(() => window.getSelection().toString()), receipts.take.deliveryRef);
  }
  receipts.query = await sent("查询原结果", "queries");
  if (!revision) return;
  await click("作为修订调用输入");
  await text(ref).waitFor();
  await fill("计算修订", revision);
  await click("读取可用输出");
  await click("将待绑定结果用于此角色");
  assert.equal(await field("确定结果引用").inputValue(), ref);
  receipts.next = await sent("运行临时查询", "queries");
  await text("second").waitFor();
  assert.equal(await text("first").count(), 0);
  assert(!calls.some(([, path]) => path.endsWith("/calculations/" + revision)));
});
