const assert = require("node:assert/strict");
const session = require("./session.cjs");

session(async ({ ref, receipts, calls, page, click, text, fill }) => {
  await click("清洗与转换");
  await fill("结果引用", ref);
  const details = page.waitForResponse((r) => new URL(r.url()).pathname.endsWith("/results/" + ref));
  await click("查看可用操作");
  receipts.limited = await (await details).json();
  await text("当前状态 · 可查证，当前不可取用").waitFor();
  const output = page.locator(".result-port");
  await output.getByText(/总量未提供/).waitFor();
  assert(!/· [02] 项/.test(await output.innerText()));
  assert.equal(await output.locator("td").count(), 0);
  assert.equal(await page.getByRole("button", { name: /领取原结果|查询原结果|作为新计算输入|作为修订调用输入/ }).count(), 0);
  assert(!calls.some(([method]) => method === "POST"));
});
