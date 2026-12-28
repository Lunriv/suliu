const assert = require("node:assert/strict");
const session = require("./session.cjs");

session(async ({ ref, close, receipts, page, click, text, field, fill, choose, sent, layouts, connect }) => {
  await click("清洗与转换");
  await click("确定结果");
  await fill("结果引用", ref);
  await click("查看可用操作");
  await text("当前状态 · 可用").waitFor();
  if (close) {
    await text("停用结果").click();
    await fill("停用依据", "done");
    await field("确认停止该引用的后续使用").check();
    await sent("确认停用", "results/" + ref + "/closures");
    await text("当前状态 · 已停用").waitFor();
  }
  await click("切换身份或范围");
  await connect("owner", "govern");
  await click("追溯与治理");
  if (!close) {
    await click("发起撤回");
    await choose("起点", "result");
    await fill("确定结果引用", ref);
    await fill("结果位置（从 0 开始）", "1");
    await fill("指令依据", "partial");
    await fill("指令时间（本地）", "2021-01-01T08:00");
    await field("已核对指令与作用范围").check();
    receipts.order = await sent("确认停供", "withdrawals");
    await text(receipts.order.withdrawalRef).waitFor();
  }
  await click("副本处置");
  const kinds = await field("定位依据").evaluate((select) => [...select.options].map((s) => s.value));
  assert(kinds.includes("result"), JSON.stringify(kinds));
  assert(!kinds.includes("computation") && !kinds.includes("calculation"));
  await choose("定位依据", close ? "result" : "withdrawal");
  await fill("定位引用", close ? ref : receipts.order.withdrawalRef);
  await page.setViewportSize({ width: 390, height: 920 });
  assert(await field("定位引用").evaluate((input) => input.scrollWidth <= input.clientWidth + 1));
  const lookup = close ? "lineage-queries" : "withdrawals/" + receipts.order.withdrawalRef;
  const before = await sent("定位副本", lookup);
  const [item] = before.items;
  assert.equal(item.result, ref);
  assert.deepEqual(item.positions, close ? [0, 1] : [1]);
  await text(ref).waitFor();
  const confirmed = field("已核对表示及处置范围");
  const dispose = async (title, basis) => {
    await fill("处置依据", "old");
    await confirmed.check();
    await fill("处置依据", basis);
    assert.equal(await confirmed.isChecked(), false);
    await confirmed.check();
    const refreshed = page.waitForResponse((r) => new URL(r.url()).pathname.endsWith("/" + lookup));
    const proof = await sent(title, "representations/" + item.representation + "/disposals");
    assert.deepEqual(proof.positions, item.positions);
    const update = await refreshed;
    assert(update.ok(), await update.text());
    return (await update.json()).items[0];
  };
  if (close) {
    receipts.after = await dispose("确认释放旧副本", "released");
    await text("释放旧副本凭证").waitFor();
  } else {
    receipts.isolated = await dispose("确认隔离指定位置", "isolated");
    await text("隔离指定位置凭证").waitFor();
    await layouts("result-isolate");
    receipts.after = await dispose("确认删除已隔离行", "erased");
    await text("删除已隔离行凭证").waitFor();
    assert.equal(await field("处置依据").count(), 0);
  }
  assert.equal(receipts.after.nextAction, null);
  await layouts(close ? "result-release" : "result-erase");
});
