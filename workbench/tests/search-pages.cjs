const assert = require("node:assert/strict");
const session = require("./session.cjs");

session(async ({ ref, grant, base, page, receipts, click, text, field, fill, choose, sent, layouts }) => {
  await click("检索与分析");
  await fill("检索对象引用", ref);
  await fill("文本路径", "body");
  await fill("检索内容", "amber light");
  await choose("匹配方式", "phrase");
  await fill("最多返回", "1");
  const first = receipts.first = await sent("检索并返回", "queries");
  assert(first.nextAfter);
  await text("amber light amber light").waitFor();
  assert(!/secret/.test(await page.locator("body").textContent()));
  await layouts("search-pages");
  await fill("最多返回", "2");
  const next = page.waitForRequest((r) => r.url().endsWith("/queries"));
  const tail = receipts.tail = await sent("下一页", "queries");
  const body = (await next).postDataJSON();
  assert.equal(body.limit, 2);
  assert.equal(body.after, first.nextAfter);
  assert.equal(body.expectedBuild, first.build);
  assert.equal(tail.build, first.build);
  assert(!tail.nextAfter);
  await text("amber light").waitFor();
  assert.equal(await text("amber light amber light").count(), 0);
  assert.equal(await page.getByRole("button", { name: "下一页" }).count(), 0);
  assert.equal(await text(first.deliveryRef).count(), 0);

  await text("原件定位、切分与版本").click();
  await fill("预期检索版本", first.build);
  await fill("检索内容", "amber");
  assert.equal(await field("预期检索版本").inputValue(), "");
  await fill("最多返回", "1");
  const newSearch = page.waitForRequest((r) => r.url().endsWith("/queries"));
  await sent("检索并返回", "queries");
  const restarted = (await newSearch).postDataJSON();
  assert(!Object.hasOwn(restarted, "after") && !Object.hasOwn(restarted, "expectedBuild"));

  const cut = await page.request.post(base + "/api/v1/grants/" + grant + "/changes", {
    headers: { Authorization: "Bearer admin" },
    data: { domain: "A", scope: ["definition"], purpose: "manage", expectedRevision: grant, permissions: null },
  });
  assert(cut.ok(), await cut.text());
  const denied = page.waitForResponse((res) => res.url().endsWith("/queries"));
  await click("下一页");
  assert([403, 404].includes((await denied).status()));
  await page.getByRole("alert").waitFor();
  assert.equal(await page.locator(".hit").count(), 0);
  assert.equal(await page.getByRole("button", { name: "下一页" }).count(), 0);
});
