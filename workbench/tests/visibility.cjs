const assert = require("node:assert/strict");
const session = require("./session.cjs");

session(async ({ ref, visible, exclusive, page, receipts, calls, click, field, text, fill, choose, sent, layouts }) => {
  await click("清洗与转换");
  await click("调用修订");
  const describe = async (revision) => {
    await fill("计算修订", revision);
    return await sent("读取可用输出", "calculations/" + revision + "/outputs");
  };
  const doc = await describe(visible);
  assert.deepEqual(doc.outputs.map((o) => o.key), ["name"]);
  await field("来源切面引用").waitFor();
  assert.equal(await field("来源切面引用").count(), 1);
  assert(!/otherSource|otherParameter|otherOutput/.test(await page.locator("body").textContent()));
  await fill("来源切面引用", ref);
  const request = page.waitForRequest((r) => r.url().endsWith("/queries"));
  receipts.single = await sent("运行临时查询", "queries");
  const args = (await request).postDataJSON().evaluation;
  assert.deepEqual(args.inputs.map((input) => input.source), [{ role: "src", ordinal: 0 }]);
  assert.deepEqual(args.parameters, {});
  assert.equal(args.definition, undefined);
  await text("first").first().waitFor();
  await layouts("single-visible");

  const both = await describe(exclusive);
  assert.deepEqual(both.outputs.map((o) => o.key).sort(), ["left", "right"]);
  await field("right").waitFor();
  assert.equal(await text("first").count(), 0);
  assert.equal(await field("来源切面引用").count(), 0);
  assert(!calls.some(([, path]) => path.endsWith("/calculations/" + visible)));
  const refuse = async () => {
    await choose("执行方式", "evaluate");
    const denied = page.waitForResponse((r) => r.url().endsWith("/evaluations"));
    await click("执行求值");
    const response = await denied;
    assert.equal(response.status(), 403);
    const error = await response.json();
    assert(!error.outputs && !error.deliveryRef);
    await page.getByRole("alert").waitFor();
    assert.equal(await page.locator(".result-port").count(), 0);
    assert.equal(await field("right").count(), 0);
  };
  await field("left").check();
  await field("right").check();
  await refuse();
  await describe(exclusive);
  await field("left").uncheck();
  await field("right").check();
  await choose("执行方式", "evaluate");
  receipts.chosen = await sent("执行求值", "evaluations");
  await page.locator("[data-output]").getByText("permitted", { exact: true }).waitFor();
  await field("right").uncheck();
  await field("left").check();
  await refuse();
  assert(!/permitted|undisclosed/.test(await page.locator("body").textContent()));
  await layouts("exclusive-denied");
});
