const assert = require("node:assert/strict");
const session = require("./session.cjs");

session(async ({ base, grant, term, validAt, page, calls, receipts, click, text, field, fill, choose, sent, layouts }) => {
  await click("清洗与转换");
  const visible = (name) => field(name).filter({ visible: true });
  for (const [i, end] of term.inputs.entries()) {
    if (i > 0) await click("添加角色");
    await visible("输入角色").fill(end.role);
    await visible("角色序号").fill(String(end.ordinal));
    await visible("来源切面引用").fill(end.target.ref);
    await visible("输入数据域").fill(end.domain);
  }
  await choose("步骤类型", "join");
  await fill("映射修订（按需）", term.mapping);
  await fill("左键", term.inputs[0].keys[0][0]);
  await fill("右键", term.inputs[1].keys[0][0]);

  async function path(title, parts, index = 0) {
    await field(title).nth(index).fill(parts[0]);
    for (const [j, part] of parts.slice(1).entries()) {
      await page.getByTitle(title + " · 添加子键", { exact: true }).nth(index).click();
      await field(title + " · 第 " + (j + 2) + " 层").nth(index).fill(part);
    }
  }
  for (const [i, end] of term.inputs.entries()) {
    const side = i === 0 ? "left" : "right";
    if (i) await click("添加关联字段");
    await field("取值侧").nth(i).selectOption(side);
    await path("关联字段路径", end.projection[0], i);
    await field("输出键").nth(i).fill(side);
  }
  await choose("执行方式", "evaluate");
  await page.getByText("组合准入", { exact: false }).first().click();
  await click("添加组合约定");
  await fill("约定映射修订", term.mapping);
  await fill("约定有效时点", validAt);
  await fill("目标粒度", term.targetGrain);
  await fill("约定范围键", term.scopeKey);
  for (const [i, end] of term.inputs.entries()) {
    const side = i === 0 ? "提供方" : "使用方";
    await fill(side + "模型修订", end.revision);
    await click("添加" + side + "匹配键");
    await path(side + "匹配键 1", end.keys[0]);
    await click("添加" + side + "投影");
    await path(side + "投影 1", end.projection[0]);
  }
  assert(!calls.some(([method]) => method === "POST"));
  receipts.joined = await sent("执行求值", "evaluations");
  await page.locator(".result-port table").first().waitFor();
  await layouts("join", page.getByText("组合准入", { exact: false }));
  assert.equal(receipts.joined.outputs[0].members, 1);
  assert.deepEqual(Object.keys(receipts.joined.outputs[0].rows[0]).sort(), ["left", "right"]);

  const cut = await page.request.post(base + "/api/v1/grants/" + grant + "/changes", {
    headers: { Authorization: "Bearer admin" },
    data: { domain: term.inputs[1].domain, scope: ["definition"], purpose: "manage",
      expectedRevision: grant, permissions: null },
  });
  assert(cut.ok(), await cut.text());
  const denied = page.waitForResponse((r) => r.url().endsWith("/evaluations"));
  await click("执行求值");
  assert.equal((await denied).status(), 404);
  await page.getByRole("alert").waitFor();
  assert.equal(await page.locator(".result-port").count(), 0);
  await click("追溯与治理");
  await page.locator(".tabs").getByText("血缘追溯").click();
  await fill("交付引用", receipts.joined.deliveryRef);
  receipts.trace = await sent("血缘追溯", "lineage-queries");
  await text("组合准入依据 · 1 项").click();
  await text(term.mapping).waitFor();
  await text(grant).first().waitFor();
  await page.getByText(/参与计算/).first().waitFor();
  await layouts("combination", page.getByText(/平台已发/));
});
