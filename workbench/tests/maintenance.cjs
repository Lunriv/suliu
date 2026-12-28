const assert = require("node:assert/strict");
const session = require("./session.cjs");
const { compareDeliveries } = require("../src/compare.ts");

// 用本次实发结构在本地检验差异判定，不修改服务响应或交付证据。
function checkComparison(original, fresh) {
  const [source] = original.outputs;
  const [a, , b] = [...source.rows].sort((x, y) => x.v.localeCompare(y.v));
  assert.notEqual(a.v, b.v);
  const pair = (first, second, ordered = false) => {
    const make = (delivery, rows) => ({
      ...delivery, outputs:[{ ...source, rows, members:rows.length, descriptor:{...source.descriptor, ordered} }],
    });
    return compareDeliveries(make(original, first), make(fresh, second), source.key);
  };
  assert.match(pair([a,a,b], [b,a,a]), /重复次数一致/);
  assert.match(pair([a,a,b], [b,a,b]), /少 1 项，多 1 项/);
  assert.match(pair([a,b], [b,a], true), /第 1 项起有差异/);
  assert.match(pair([a,b], [a,b], true), /顺序一致/);
  assert.match(pair([{v:null}], [{}]), /少 1 项，多 1 项/);
  assert.match(pair([{a,b}], [{b,a}]), /重复次数一致/);
  assert.match(pair([{v:[a,b]}], [{v:[b,a]}]), /少 1 项，多 1 项/);
  const variant = (changes) => ({...fresh, outputs:[{...source, ...changes}]});
  for (const incomplete of [
    variant({truncated:true}), variant({rows:undefined}), variant({members:null}),
    variant({coverage:"partial"}), variant({coverage:"unknown"}), original, {...fresh, deliveryRef:null},
  ]) assert.match(compareDeliveries(original, incomplete, source.key), /无法确认/);
  const changed = variant({descriptor:{...source.descriptor, grain:"other"}});
  assert.match(compareDeliveries(original, changed, source.key), /结构或编码不同/);
}

session(async ({ ref, dataset, requirement, expires, click, text, sent, choose, fill, field, page, receipts, calls, layouts }) => {
  const writes = (endpoint) => calls.filter(([m,path]) => m === "POST" && path.endsWith("/" + endpoint)).length;

  async function maintain(prior) {
    await click("数据探索");
    await click("临时计算");
    await fill("来源切面引用", ref);
    await sent("读取输入说明", "capabilities");
    await choose("选择字段路径", JSON.stringify(["v"]));
    await fill("输出键", "v");
    await choose("执行方式", "work");
    await choose("任务类型", "maintain");
    await choose("取用方式", "adopt");
    await fill("目标数据集", dataset);
    await fill("目标分区（按需）", "shard.one");
    await fill("质量要求修订", requirement);
    await fill("任务结果保留至", expires);
    if (prior) {
      await fill("原任务引用", prior.taskRef);
      await fill("预期运行引用", prior.runRef);
      await fill("预期前次采用", prior.outputs[0].selectionRef);
    }
    const payload = page.waitForRequest((r) => r.url().endsWith("/maintenance-preview"));
    const {ports:[plan]} = await sent("预览维护范围", "tasks/maintenance-preview");
    const sample = (await payload).postDataJSON();
    assert.equal(plan.scopeKey, "shard.one");
    assert.equal(plan.action, prior ? "reuse" : "recompute");
    assert.deepEqual(plan.inputs[0].paths, [["v"]]);
    await text("可见依赖 · v").waitFor();
    const path = prior ? "tasks/" + prior.taskRef + "/runs" : "tasks";
    assert.equal(writes(path), 0);
    if (!prior) {
      await fill("任务结果保留至", "");
      assert.equal(await text("可见依赖 · v").count(), 0);
      await fill("任务结果保留至", expires);
      await sent("预览维护范围", "tasks/maintenance-preview");
    } else {
      assert.equal(sample.taskRef, prior.taskRef);
      assert.equal(sample.expectedRun, prior.runRef);
      await layouts("maintenance");
    }
    await field("确认按指定前版采用所选结果").check();
    const request = page.waitForRequest((r) => r.method() === "POST" && r.url().endsWith("/" + path));
    const task = await sent(prior ? "继续维护" : "提交后台任务", path);
    assert.deepEqual((await request).postDataJSON().evaluation, sample.evaluation);
    await click("运行与反馈");
    await choose("查找方式", "run");
    await fill("运行引用", task.runRef);
    return finished("查证进度", task.runRef);
  }

  async function finished(button, run) {
    let state;
    for (let i = 0; i < 12; i++) {
      state = await sent(button, "runs/" + run);
      if (!["running","queued"].includes(state.status)) break;
    }
    assert.equal(state.status, "completed", JSON.stringify(state));
    return state;
  }

  const first = await maintain();
  const second = await maintain(first);
  const history = await sent("查看运行历史", "tasks/" + first.taskRef + "/runs");
  assert.deepEqual(history.items.map((item) => item.runRef), [second.runRef, first.runRef]);
  assert.equal(history.items[0].reused, 1);
  assert.equal(history.items[1].usage[0].actual, "1");
  await text("已确认 1 / 1 个输出 · 复用 1 个 · 执行尝试 " + history.items[0].attempts + " 次").waitFor();
  await layouts("history");
  await sent("核查第 1 次运行", "runs/" + first.runRef);
  assert.equal(await field("运行引用").inputValue(), first.runRef);
  await text("按原输入重算 · result").click();
  await fill("重算结果保留至", expires);
  const rebuilt = await sent("提交本端重算", "runs/" + first.runRef + "/recomputations");
  assert.equal(rebuilt.action, "evaluate");
  const independent = await finished("查看重算进度", rebuilt.runRef);
  assert.ok(!independent.outputs[0].selectionRef);
  assert.equal(writes("deliveries"), 0);
  const original = await sent("领取维护结果", "deliveries");
  await text(original.deliveryRef).waitFor();
  assert.equal(writes("deliveries"), 1);
  const fresh = await sent("领取重算结果", "deliveries");
  await text(fresh.deliveryRef).waitFor();
  await text("结构、内容和重复次数一致。").waitFor();
  await layouts("recomputed");
  assert.equal(writes("deliveries"), 2);
  assert.deepEqual(fresh.outputs[0].rows, original.outputs[0].rows);
  checkComparison(original, fresh);
  receipts.claims = [original.deliveryRef, fresh.deliveryRef];
  receipts.results = [first.outputs[0].resultRef, independent.outputs[0].resultRef];
  receipts.values = fresh.outputs[0].rows.map((row) => row.v);
});
