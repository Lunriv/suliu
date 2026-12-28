const assert = require("node:assert/strict");
const session = require("./session.cjs");

session(async ({
  ref, expires, dataset, requirement, model, page, calls, receipts, click, field, text, fill, choose, sent, layouts, connect,
}) => {
  const change = async (identity, purpose) => {
    await click("切换身份或范围");
    await connect(identity, purpose);
  };

  await click("数据探索");
  await click("临时计算");
  await fill("来源切面引用", ref);
  const source = await sent("读取输入说明", "capabilities");
  assert.equal(source.revision, model);
  await choose("选择字段路径", JSON.stringify(["v"]));
  await fill("输出键", "v");
  await choose("执行方式", "evaluate");
  await choose("取用方式", "reference");
  await fill("保留至", expires);
  receipts.saved = await sent("执行求值", "evaluations");
  const [result] = receipts.saved.outputs;
  assert(!result.rows && result.resultRef);
  await click("核对结果权限");
  await page.getByRole("heading", { name: "清洗与转换" }).waitFor();
  await click("查看可用操作");
  await text("当前状态 · 可用").waitFor();
  assert.equal(await field("结果引用").inputValue(), result.resultRef);
  await text("将原结果采用到数据集").click();
  await fill("目标数据集", dataset);
  await fill("目标模型修订", model);
  await fill("质量要求修订", requirement);
  await fill("采用依据", "reviewed");
  await field("确认按原结果和指定前版采用").check();
  const adopted = receipts.adopted = await sent("采用原结果", "datasets/" + dataset + "/adoptions");
  await text(adopted.selection).waitFor();
  assert.equal(calls.filter(([m]) => m === "POST").length, 2);
  await layouts("journey-adopted", text("将原结果采用到数据集"));

  await change("viewer");
  await click("数据探索");
  await click("发布核查");
  await fill("服务范围键", "main");
  await fill("接收方", "owner");
  await fill("数据集引用", dataset);
  await fill("确定内容版", adopted.content);
  const prepared = await sent("准备发布候选", "releases");
  await fill("核准依据", "verified");
  const path = "releases/" + prepared.manifest.release + "/selections";
  const selected = receipts.selected = await sent("确认供应选择", path);
  await text(selected.selection).waitFor();
  assert.equal(selected.manifest.items[0].content, adopted.content);
  await layouts("journey-published", text(selected.selection));

  await change("owner");
  await click("数据探索");
  await click("正式供应");
  await page.getByTitle(dataset, { exact: true }).click();
  await text(selected.selection).waitFor();
  await click("加入 dataset");
  const served = receipts.served = await sent("运行查询", "queries");
  await text("z").first().waitFor();
  await layouts("journey-served", text(served.deliveryRef));
  await click("查证交付");
  assert.equal(await field("交付引用").inputValue(), served.deliveryRef);
  const proof = await sent("交付查证", "deliveries/" + served.deliveryRef);
  assert.equal(proof.supplySelection, selected.selection);
  await text("平台已发 · 对方签收未知").waitFor();

  await change("viewer", "govern");
  await click("追溯与治理");
  await page.locator(".tabs").getByText("血缘追溯").click();
  await fill("交付引用", served.deliveryRef);
  receipts.backward = await sent("血缘追溯", "lineage-queries");
  await text(selected.selection).first().waitFor();
  await choose("起点", "content");
  await fill("内容版引用", adopted.content);
  await choose("追溯粒度", "upstream");
  receipts.produced = await sent("血缘追溯", "lineage-queries");
  await text(ref).first().waitFor();
  await text(result.resultRef).first().waitFor();
  await layouts("journey-production", page.getByText(/上游生产 ·/));
  await page.locator(".tabs").getByText("发起撤回").click();
  await choose("起点", "result");
  await fill("确定结果引用", result.resultRef);
  await fill("指令依据", "halt");
  await fill("指令时间（本地）", "2021-01-01T08:00");
  await field("已核对指令与作用范围").check();
  const order = receipts.order = await sent("确认停供", "withdrawals");
  await text(order.withdrawalRef).waitFor();
  await click("撤回清查");
  await fill("撤回引用", order.withdrawalRef);
  receipts.affected = await sent("撤回清查", "withdrawals/" + order.withdrawalRef);
  await text(served.deliveryRef).first().waitFor();
  await text("已阻断 · 外部处置未证 1 笔").waitFor();
  await layouts("journey-blocked");

  await change("user");
  await click("清洗与转换");
  await click("确定结果");
  await fill("结果引用", result.resultRef);
  const remaining = await sent("查看可用操作", "capabilities");
  assert(!remaining.operations.some((o) => ["query", "take_result", "adopt", "evaluate"].includes(o.operation)));
  await text("当前状态 · 可查证，当前不可取用").waitFor();
  assert.equal(await page.getByRole("button", { name: /领取原结果|查询原结果|作为新计算输入/ }).count(), 0);
  assert.equal(await text("将原结果采用到数据集").count(), 0);
  assert.equal(calls.filter(([m, p]) => m === "POST" && p.endsWith("/queries")).length, 1);
});
