const assert = require("node:assert/strict");
const session = require("./session.cjs");

session(async ({ base, ref, control, revision, expires, grant, page, calls, receipts, click, field, text, fill, choose, sent, layouts }) => {
  async function directRead() {
    await click("数据探索");
    await fill("切面引用", control);
    await click("读取能力");
    const response = await sent("运行查询", "queries");
    await text("unrelated").first().waitFor();
    assert.deepEqual(response.result, [{ name: "unrelated" }]);
    return response;
  }
  await click("清洗与转换");
  await fill("来源切面引用", ref);
  await click("读取输入说明");
  await text("可见字段与使用条件").waitFor();
  await fill("字段路径", "name");
  await fill("输出键", "display");
  await click("接续末步");
  await choose("选择字段路径", JSON.stringify(["display"]));
  await choose("新增步骤类型", "values");
  await click("新增分支");
  await fill("常量", "0.030");
  await field("result1").check();
  const second = field("输出名称").nth(1);
  await second.fill("score");
  assert.equal(await field("score").isChecked(), true);
  await field("result").uncheck();
  await second.fill("result1");
  await text("当前输出未使用此角色").waitFor();
  assert.equal(await field("result1").isChecked(), true);
  await page.getByTitle("移除输出端 2", { exact: true }).click();
  await click("添加输出端");
  assert.equal(await field("result1").isChecked(), false);
  assert.equal(await page.getByRole("button", { name: "运行临时查询" }).isDisabled(), true);
  await field("result").check();
  await field("result1").check();
  assert(!calls.some(([method]) => method === "POST"), "editing must not evaluate");
  await layouts("steps");
  await text("登记或修订计算定义").click();
  await fill("计算命名空间", "browser");
  await fill("计算稳定键", "direct");
  receipts.registration = await sent("登记计算", "computations");
  const first = receipts.inline = await sent("运行临时查询", "queries");
  assert.equal(first.outputs.length, 2);
  assert.deepEqual(first.outputs[0].rows, [{ value: "first" }, { value: "second" }]);
  assert.equal(first.outputs[1].shape, "scalar");
  await page.locator('[data-port="result1"] [data-output]').getByText("0.030", { exact: true }).waitFor();
  await layouts("multi");
  await choose("执行方式", "evaluate");
  await field("result1").uncheck();
  await choose("取用方式", "reference");
  await fill("保留至", expires);
  receipts.retained = await sent("执行求值", "evaluations");
  assert.equal(await page.locator(".result-port td").count(), 0);
  await click("核对结果权限");
  // 修订调用出现未知前提时，只有该动作退出，仍可使用已理解的即席求值。
  await page.route((url) => url.pathname.endsWith("/capabilities") && url.searchParams.has("resultRef"),
    async (route) => {
      const response = await route.fetch();
      const json = await response.json();
      json.operations.find((op) => op.operation === "call").conditions.push("unrecognised_requirement");
      await route.fulfill({ response, json });
    }, { times: 1 });
  await click("查看可用操作");
  await text("当前状态 · 可用").waitFor();
  assert.equal(await page.getByRole("button", { name: "作为修订调用输入" }).count(), 0);
  assert.equal(await page.getByRole("button", { name: "作为新计算输入" }).count(), 1);
  assert.equal(await page.locator(".result-port td").count(), 0);
  const claimed = receipts.claimed = await sent("领取原结果", "deliveries");
  assert.deepEqual(claimed.outputs[0].rows, first.outputs[0].rows);
  await click("作为新计算输入");
  assert.equal(await field("确定结果引用").inputValue(), receipts.retained.outputs[0].resultRef);
  await fill("字段路径", "value");
  receipts.rebound = await sent("运行临时查询", "queries");
  await click("查证交付");
  await click("交付查证");
  await text("平台已发 · 对方签收未知").waitFor();
  receipts.controlBefore = await directRead();
  await click("清洗与转换");
  await click("调用修订");
  await fill("计算修订", revision);
  await click("读取可用输出");
  await field("来源切面引用").waitFor();
  assert(!calls.some(([, path]) => path.endsWith("/calculations/" + revision)));
  assert.equal(await page.getByRole("checkbox", { name: "flag", exact: true }).count(), 0);
  await fill("来源切面引用", ref);
  await choose("执行方式", "evaluate");
  receipts.fixed = await sent("执行求值", "evaluations");
  await text("second").first().waitFor();
  await layouts("fixed");

  // 服务器真实执行后暂缓交付给页面，跨修订的迟到响应不能恢复旧预览。
  let hold, loaded;
  const delay = new Promise((r) => { hold = r; });
  const ready = new Promise((r) => { loaded = r; });
  await page.route("**/api/v1/evaluations", async (route) => {
    const response = await route.fetch();
    loaded();
    await delay;
    await route.fulfill({ response });
  }, { times: 1 });
  const closed = page.waitForResponse((r) => r.url().endsWith("/evaluations"));
  await click("执行求值");
  await ready;
  await fill("计算修订", receipts.registration.revision);
  hold();
  await closed;
  await page.waitForLoadState("networkidle");
  assert.equal(await page.locator(".result-port").count(), 0);
  assert.equal(await field("来源切面引用").count(), 0);
  await fill("计算修订", revision);
  await click("读取可用输出");
  await fill("来源切面引用", ref);
  const preview = await sent("运行临时查询", "queries");
  assert.equal(preview.revision, revision);
  assert.deepEqual(preview.outputs, receipts.fixed.outputs);
  await text("second").first().waitFor();

  // 在测试库通过公开授权接口收窄访问，历史查证保留。
  const changed = await page.request.post(base + "/api/v1/grants/" + grant + "/changes", {
    headers: { Authorization: "Bearer admin" },
    data: { domain: "A", scope: ["definition"], purpose: "manage", expectedRevision: grant,
      permissions: { actions: ["verify_delivery"], describe: [["name"]] } },
  });
  assert(changed.ok(), await changed.text());
  const rejected = page.waitForResponse((r) => r.url().endsWith("/queries"));
  await click("运行临时查询");
  assert([403, 404].includes((await rejected).status()));
  await page.getByRole("alert").waitFor();
  assert.equal(await page.locator(".result-port").count(), 0);
  assert.equal(await page.getByText("second", { exact: true }).count(), 0);
  receipts.controlAfter = await directRead();
  await click("查证交付");
  await fill("交付引用", receipts.fixed.deliveryRef);
  receipts.fixedProof = await sent("交付查证", "deliveries/" + receipts.fixed.deliveryRef);
  await text("平台已发 · 对方签收未知").waitFor();
});
