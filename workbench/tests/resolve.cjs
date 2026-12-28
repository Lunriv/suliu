const assert = require("node:assert/strict");
const session = require("./session.cjs");

session(async ({ ref, revision, dataset, requirement, receipts, page, calls, click, text, field, fill, choose, sent, layouts }) => {
  await click("清洗与转换");
  await click("调用修订");
  await fill("计算修订", revision);
  await click("读取可用输出");
  await fill("来源切面引用", ref);
  await choose("执行方式", "evaluate");
  await choose("取用方式", "adopt");
  await fill("目标数据集", dataset);
  await fill("质量要求修订", requirement);
  await field("确认按指定前版采用所选结果").check();

  // 后端完成采用，只把截断的下行响应交给页面。完整响应仅用于事后断言。
  await page.route("**/api/v1/evaluations", async (route) => {
    const reply = await route.fetch();
    assert(reply.ok(), await reply.text());
    receipts.original = (await reply.json()).outputs[0];
    receipts.requestRef = reply.headers()["x-request-ref"];
    await route.fulfill({ response: reply, body: "{" });
  }, { times: 1 });
  await click("执行求值");
  const warning = await page.getByRole("alert").innerText();
  assert(warning.includes("响应未完整读取"));
  const requestRef = warning.split("排查号 ").at(-1);
  assert.equal(requestRef, receipts.requestRef);
  assert.equal(await page.locator(".result-port").count(), 0);

  await click("采用查证");
  await fill("目标数据集", dataset);
  await fill("质量要求修订", requirement);
  await text("按原请求进一步核对").click();
  await fill("计算修订", revision);
  await fill("原请求排查号", requestRef);
  receipts.observed = await sent("查原采用决定", "datasets/" + dataset + "/adoptions");
  await text(receipts.observed.selection).waitFor();
  await text(receipts.observed.decision).waitFor();
  await layouts("adoption-recovery");
  assert.equal(calls.filter(([method]) => method === "POST").length, 1);
});
