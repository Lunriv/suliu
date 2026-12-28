const assert = require("node:assert/strict");
const session = require("./session.cjs");

session(async ({ task, run, page, calls, receipts, click, text, fill, choose, sent, layouts }) => {
  await click("运行与反馈");
  const path = "tasks/" + task;
  await fill("任务引用", task);
  const large = page.waitForResponse((r) => new URL(r.url()).pathname.endsWith(path));
  await click("查证进度");
  const denied = await large;
  assert.equal(denied.status(), 422);
  assert.equal((await denied.json()).reason, "response_limit");
  await page.getByRole("alert").filter({ hasText: "输出端名" }).waitFor();
  async function check(endpoint, port) {
    await fill("输出端名（可选）", port);
    const request = page.waitForRequest((r) => new URL(r.url()).pathname.endsWith(endpoint));
    const answer = await sent("查证进度", endpoint);
    assert.equal(new URL((await request).url()).searchParams.get("port"), port);
    assert.deepEqual(answer.outputs.map((item) => item.port), [port]);
    assert.deepEqual(answer.remaining, []);
    assert(!Object.hasOwn(answer, "attempts"));
    await text(answer.outputs[0].resultRef).waitFor();
    await page.getByText("仅查输出端「" + port + "」").waitFor();
    assert.equal(await page.getByRole("alert").count(), 0);
    assert.equal(await page.getByRole("button", { name: "核对结果权限" }).count(), 1);
    return answer;
  }
  receipts.one = await check(path, "part8");
  await choose("查找方式", "run");
  assert.equal(await text(receipts.one.outputs[0].resultRef).count(), 0);
  await fill("运行引用", run);
  receipts.two = await check("runs/" + run, "part3");
  await layouts("task-port");
  const recent = await sent("查看最近运行", path);
  assert.deepEqual(recent, receipts.two);
  assert(!calls.some(([method]) => method === "POST"));
  assert.equal(calls.filter(([, p]) => p.endsWith(path) || p.endsWith("runs/" + run)).length, 4);
});
