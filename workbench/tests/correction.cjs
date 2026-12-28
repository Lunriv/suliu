const assert = require("node:assert/strict");
const session = require("./session.cjs");

session(async ({
  dataset, material, candidate, task, run, prior, target, port, expires, keys,
  page, calls, receipts, click, text, field, fill, choose, sent, layouts,
}) => {
  const materialPath = "materials/" + material;
  async function inspect() {
    await choose("反馈操作", "inspect");
    await fill("材料引用", material);
    return sent("查证材料状态", materialPath);
  }
  await click("运行与反馈");
  await click("回传与更正");
  await choose("反馈操作", "verify");
  await fill("材料引用", material);
  await fill("复核依据", "reviewed");
  receipts.verified = await sent("确认核实材料", materialPath + "/reviews");
  await text("更正 · 核实材料已完成").waitFor();
  assert.equal((await inspect()).status, "verified");
  await choose("反馈操作", "adopt");
  await fill("材料引用", material);
  await fill("复核依据", "verified");
  await fill("更正提交引用", candidate.correction);
  await fill("预期采用选择", candidate.expectedSelection);
  await fill("采用要求修订", candidate.requirement);
  await fill("解释模型修订", candidate.modelRevision);
  const confirm = field("确认采用已核实的更正");
  await confirm.check();
  await fill("采用依据", candidate.basis);
  assert.equal(await confirm.isChecked(), false);
  await confirm.check();
  receipts.adopted = await sent("确认采用更正", materialPath + "/reviews");
  receipts.applied = await inspect();
  assert.equal(receipts.applied.status, "adopted");
  await text("受影响的维护任务 · 1 项").click();
  await text(run).waitFor();
  await layouts("correction");
  assert(!calls.some(([, path]) => path.includes("/tasks/") || path.includes("/runs/")));

  await click("清洗与转换");
  await fill("输入角色", port);
  await choose("输入类型", "dataset");
  await fill("数据集引用", dataset);
  await fill("步骤名", port);
  await fill("端名", "value");
  for (const [i, key] of keys.entries()) {
    if (i) await click("添加输出字段");
    await field("输出键").nth(i).fill(key);
    await field("字段路径").nth(i).fill(key);
  }
  await fill("输出名称", port);
  await choose("执行方式", "work");
  await choose("取用方式", "adopt");
  await fill("目标数据集", target.dataset);
  await fill("质量要求修订", target.requirement);
  await fill("预期前次采用", prior);
  await choose("任务类型", "maintain");
  await fill("任务结果保留至", expires);
  await fill("原任务引用", task);
  await fill("预期运行引用", run);
  await field("确认按指定前版采用所选结果").check();
  const next = await sent("继续维护", "tasks/" + task + "/runs");
  assert.equal(next.runNumber, 2);
  await click("运行与反馈");
  await choose("查找方式", "run");
  await fill("运行引用", next.runRef);
  for (let i = 0; i < 15; i++) {
    receipts.run = await sent("查证进度", "runs/" + next.runRef);
    if (!["queued", "running"].includes(receipts.run.status)) break;
  }
  assert.equal(receipts.run.status, "completed", JSON.stringify(receipts.run));
  await click("回传与更正");
  receipts.refreshed = await inspect();
  await text("已更新的维护任务 · 1 项").click();
  await text(next.runRef).waitFor();
  assert(!calls.some(([, path]) => /\/(deliveries|queries|evaluations)$/.test(path)));
  assert.equal(await page.locator("td[data-output]").count(), 0);
});
