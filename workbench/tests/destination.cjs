const assert = require("node:assert/strict");
const fs = require("node:fs");
const session = require("./session.cjs");

session(async ({ delivery, observation, page, click, sent, text, fill, field, calls, layouts, receipts }) => {
  await click("追溯与治理");
  await fill("交付引用", delivery);
  await sent("交付查证", "deliveries/" + delivery);
  const missing = page.waitForResponse((r) => r.url().endsWith("/lineage-exports"));
  await click("查看指定去向");
  assert.equal((await missing).status(), 409);
  await page.getByRole("alert").filter({ hasText: "尚未登记去向" }).waitFor();
  assert.equal(await page.getByRole("link", { name: /下载/ }).count(), 0);

  const before = await sent("查看导出血缘", "lineage-exports");
  await text("登记指定去向").click();
  await fill("目的结构观察引用", observation);
  const meta = await sent("读取目的结构", "schema-observations/" + observation);
  assert.equal(meta.observation.nativeId, "sink-7");
  const first = field("交付字段 · c0");
  const second = field("交付字段 · c1");
  const save = page.getByRole("button", { name: "确认登记去向" });
  assert.equal(await first.inputValue(), "");
  assert.equal(await second.inputValue(), "");
  assert(await save.isDisabled());
  const literal = JSON.stringify(["left.n"]);
  const nested = JSON.stringify(["left", "n"]);
  await first.selectOption(literal);
  assert(await second.getByRole("option", { name: "left.n", exact: true }).isDisabled());
  await second.selectOption(nested);
  await fill("外部数据版本", "   ");
  assert.equal(await field("外部数据版本").evaluate((input) => input.checkValidity()), false);
  await fill("外部数据版本", "rev/5");
  const confirmed = page.getByRole("checkbox", { name: /我已核对去向/ });
  await confirmed.check();
  await fill("外部数据版本", "rev/15");
  assert.equal(await confirmed.isChecked(), false);
  assert(!calls.some(([, path]) => path.endsWith("/delivery-destinations")));
  await confirmed.check();
  await layouts("destination-map", text("登记指定去向"));
  const sentBinding = page.waitForResponse((r) => r.url().endsWith("/delivery-destinations"));
  const binding = await sent("确认登记去向", "delivery-destinations");
  const posted = await sentBinding;
  assert.equal(posted.status(), 201);
  assert.deepEqual(binding, { deliveryRef: delivery, observationRef: observation, datasetVersion: "rev/15" });
  assert.deepEqual(posted.request().postDataJSON().fieldMappings, [
    { path: ["c0"], externalPath: ["left.n"] },
    { path: ["c1"], externalPath: ["left", "n"] },
  ]);
  await text("已登记指定去向 · rev/15").waitFor();
  assert.equal(calls.filter(([, path]) => path.endsWith("/lineage-exports")).length, 2);

  const out = await sent("查看指定去向", "lineage-exports");
  const version = out.events[1].outputs[0];
  assert.equal(version.name, "sink-7");
  assert.equal(version.facets.version.datasetVersion, "rev/15");
  const preview = page.locator("section").filter({ has: page.getByRole("link", { name: "下载去向血缘事件" }) }).last();
  assert.match(await preview.innerText(), /无法证明已写入、签收、使用或产生效果/);
  await text("对象与字段对应 · 仅在此处核对").click();
  await preview.getByText(observation, { exact: true }).waitFor();
  const visible = await preview.innerText();
  assert(visible.includes('c0 → ["left.n"]') && visible.includes('c1 → ["left","n"]'));
  await layouts("destination-bound", preview);
  const saving = page.waitForEvent("download");
  await page.getByRole("link", { name: "下载去向血缘事件" }).click();
  const file = await saving;
  assert.equal(file.suggestedFilename(), "openlineage-destination-" + delivery + ".json");
  receipts.events = JSON.parse(fs.readFileSync(await file.path(), "utf8"));
  assert.deepEqual(receipts.events, out.events);
  assert.deepEqual(await sent("查看导出血缘", "lineage-exports"), before);
  assert.equal(await page.getByRole("link", { name: "下载去向血缘事件" }).count(), 0);
  assert.equal(await text(observation).count(), 0);
});
