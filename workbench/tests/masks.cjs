const assert = require("node:assert/strict");
const session = require("./session.cjs");

session(async ({ ref, page, receipts, calls, field, click, text, fill, choose, sent, layouts }) => {
  await click("清洗与转换");
  await fill("来源切面引用", ref);
  await click("读取输入说明");
  await text("原值投影 · 未开放").waitFor();
  await text("表达式 · 未开放").waitFor();
  await text("name · 遮盖").waitFor();
  await text("amount · 保留 1 位小数").waitFor();
  assert.equal(await field("选择字段路径").count(), 0);
  const labels = ["name · 遮盖", "amount · 保留 1 位小数"];
  for (const [i, key] of ["name", "amount"].entries()) {
    if (i) await click("添加输出字段");
    await field("输出键").nth(i).fill(key);
    await field("取值方式").nth(i).selectOption("mask");
    await field("按许可填入").nth(i).selectOption({ label: labels[i] });
    assert.equal(await field("按许可填入").nth(i).locator("option:checked").textContent(), labels[i]);
    assert.equal(await field("脱敏字段").nth(i).inputValue(), key);
  }
  assert.equal(await field("保留小数位数").inputValue(), "1");
  await choose("执行方式", "evaluate");
  assert(!calls.some(([method]) => method === "POST"));
  await fill("保留小数位数", "2");
  assert.equal(await field("按许可填入").last().inputValue(), "");
  const denied = page.waitForResponse((r) => r.url().endsWith("/evaluations"));
  await click("执行求值");
  assert.equal((await denied).status(), 403);
  await page.getByRole("alert").waitFor();
  assert.equal(await page.locator(".result-port").count(), 0);
  await field("按许可填入").last().selectOption({ label: labels[1] });
  receipts.answer = await sent("执行求值", "evaluations");
  await text("***").waitFor();
  await text("2.2").waitFor();
  for (const raw of ["first", "second", "19.950", "2.250"])
    assert.equal(await text(raw).count(), 0);
  await layouts("masks", text("本次输入许可"));
  await choose("绑定方式", "include");
  assert.equal(await field("按许可填入").count(), 0);
  await choose("绑定方式", "direct");
  assert.equal(await field("按许可填入").count(), 0);
  await click("读取输入说明");
  await text("本次输入许可").waitFor();
  assert.equal(await field("按许可填入").count(), 2);
  await fill("来源切面引用", "");
  assert.equal(await field("按许可填入").count(), 0);
  assert.equal(await text("本次输入许可").count(), 0);
  assert.equal(await page.locator(".result-port").count(), 0);
});
