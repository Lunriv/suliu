const assert = require("node:assert/strict");
const fs = require("node:fs");
const session = require("./session.cjs");

session(async ({ delivery, submission, observation, page, calls, click, sent, text, fill, layouts, receipts }) => {
  await click("追溯与治理");
  await fill("交付引用", delivery);
  await sent("交付查证", "deliveries/" + delivery);
  assert(!calls.some(([, path]) => path.endsWith("/lineage-exports")));
  const data = await sent("查看导出血缘", "lineage-exports");
  assert.equal(await page.getByRole("button", { name: "查看指定去向" }).count(), observation ? 1 : 0);
  assert.equal(await text("登记指定去向").count(), 0);
  const preview = page.locator("section").filter({ has: page.getByRole("link", { name: "下载血缘事件" }) }).last();
  await text("对象与字段对应 · 仅在此处核对").click();
  await preview.getByText(submission, { exact: true }).first().waitFor();
  if (observation) {
    await text(observation).waitFor();
    const visible = await preview.innerText();
    assert(visible.includes("view-123") && !visible.includes("private"));
    assert(visible.includes('["left","n"] → id'));
    assert(visible.includes('["left.n"] → n'));
  } else {
    await text("影响输出范围的间接依赖").waitFor();
    assert.match(await preview.innerText(), /直接 · .*\["name"\]/);
    assert.match(await preview.innerText(), /间接 · .*\["flag"\]/);
  }
  await layouts(observation ? "external-lineage" : "lineage-export", preview);
  const count = calls.length;
  const saving = page.waitForEvent("download");
  await page.getByRole("link", { name: "下载血缘事件" }).click();
  const file = await saving;
  assert.equal(file.suggestedFilename(), "openlineage-" + delivery + ".json");
  const events = JSON.parse(fs.readFileSync(await file.path(), "utf8"));
  assert.deepEqual(events, data.events);
  assert.equal(calls.length, count);
  receipts.events = events;
  await click("切换身份或范围");
  assert.equal(await page.getByRole("link", { name: "下载血缘事件" }).count(), 0);
});
