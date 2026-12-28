const assert = require("node:assert/strict");
const session = require("./session.cjs");

session(async ({ ref, supply, file, expires, terms, receipts, page, calls, field, text, fill, choose, click, sent, layouts }) => {
  async function agreement(title = "交付前约定回传") {
    await field(title).check();
    await fill("材料来源引用", terms.source);
    await fill("绑定修订号", String(terms.binding));
    await fill("签发方", terms.issuer);
    await fill("材料对象路径", terms.path[0]);
    await choose("回传约定", terms.level);
    if (terms.windowStart) {
      await fill("观察期开始", terms.windowStart);
      assert(await field("观察期结束").evaluate((input) => input.required));
      await choose("回传约定", "L1");
      assert.equal(await field("观察期开始").count(), 0);
      await choose("回传约定", "L3");
      assert.equal(await field("观察期开始").inputValue(), "");
      await fill("观察期开始", terms.windowStart);
      await fill("观察期结束", terms.windowEnd);
    } else assert.equal(await field("观察期结束").count(), 0);
    await fill("约定依据", terms.basis);
  }
  async function provide(name, endpoint, body = "inline") {
    const taking = page.waitForRequest((r) => r.url().endsWith("/" + endpoint));
    const data = await sent(name, endpoint);
    const args = (await taking).postDataJSON();
    if (body === "file") assert.deepEqual(args.query.feedback, terms);
    else if (body === "resume") assert(!Object.hasOwn(args.query, "feedback"));
    else assert.deepEqual(args.feedback, terms);
    return data.deliveryRef;
  }
  if (supply) {
    await click("正式供应");
    await page.getByTitle(ref, { exact: true }).click();
    await click("加入 dataset");
    await agreement();
    receipts.supply = await provide("运行查询", "queries");
    return;
  }
  await fill("切面引用", ref);
  await click("读取能力");
  if (file) {
    await choose("接收方式", "file");
    await fill("每卷条数（留空为单卷）", "2");
    await agreement("首卷交付前约定回传");
    receipts.first = await provide("新建交付并领取首卷", "deliveries", "file");
    await text("续领或重传原卷").click();
    await sent("查证原卷", "deliveries/" + receipts.first);
    await fill("领取卷号", "1");
    receipts.last = await provide("按原交付领取", "deliveries", "resume");
    assert.equal(receipts.first, receipts.last);
    return;
  }
  await agreement();
  receipts.source = await provide("运行查询", "queries");
  await text("second").first().waitFor();
  await click("临时计算");
  await fill("来源切面引用", ref);
  await fill("字段路径", "name");
  await agreement();
  receipts.query = await provide("运行临时查询", "queries");
  await choose("执行方式", "evaluate");
  assert.equal(await field("交付前约定回传").isChecked(), false);
  await agreement();
  receipts.evaluation = await provide("执行求值", "evaluations");
  await text("second").first().waitFor();
  await choose("取用方式", "reference");
  assert.equal(await field("交付前约定回传").count(), 0);
  await fill("保留至", expires);
  const request = page.waitForRequest((r) => r.url().endsWith("/evaluations"));
  const saved = await sent("执行求值", "evaluations");
  assert(!Object.hasOwn((await request).postDataJSON(), "feedback"));
  assert(!saved.deliveryRef);
  await click("核对结果权限");
  await click("查看可用操作");
  await agreement();
  receipts.claim = await provide("领取原结果", "deliveries");
  receipts.read = await provide("查询原结果", "queries");
  await text("second").first().waitFor();
  await layouts("terms");
  await click("查证交付");
  await click("交付查证");
  await page.getByText(/回传约定 · 实际使用/).first().waitFor();
  assert(!calls.some(([m, path]) => m === "POST" && path.endsWith("/feedback")));
});
