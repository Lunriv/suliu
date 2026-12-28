const assert = require("node:assert/strict");
const session = require("./session.cjs");

session(async ({ ref, contract, page, receipts, click, text, fill, choose, sent, layouts }) => {
  await click("检索与分析");
  await click("向量空间");
  await fill("空间来源引用", ref);
  for (const [title, name] of Object.entries({
    空间标记: "key", 编码模型: "model", 模型版本: "version", 向量维数: "dimensions",
    内容编码规则: "contentEncoder", 查询编码规则: "queryEncoder", 预处理规则: "preprocessing", 兼容依据: "compatibilityBasis",
  })) await fill(title, String(contract[name]));
  await choose("距离或相似度", contract.metric);
  await choose("归一化", contract.normalization);
  await fill("向量路径", contract.vectorPath[0]);
  await fill("空间标记路径", contract.spacePath[0]);
  const request = page.waitForRequest((r) => r.url().endsWith("/search-spaces"));
  const registered = receipts.registered = await sent("登记向量空间", "search-spaces");
  assert.deepEqual((await request).postDataJSON().space, contract);
  await text(registered.space).waitFor();
  await text(registered.revision).waitFor();
  await click("检索");
  await fill("检索对象引用", ref);
  await choose("检索方式", "vector");
  await fill("向量空间引用", registered.space);
  await fill("查询向量", "1，0");
  const vector = receipts.vector = await sent("检索并返回", "queries");
  assert.equal(vector.ranking.method, "vector");
  await text("第 1 名 · 记录 2").waitFor();
  await choose("检索方式", "hybrid");
  assert.equal(await page.locator(".hit").count(), 0);
  await fill("文本路径", "body");
  await choose("匹配方式", "terms");
  await fill("检索内容", "sample");
  const hybrid = receipts.hybrid = await sent("检索并返回", "queries");
  assert.equal(hybrid.ranking.method, "hybrid");
  await text("第 1 名 · 记录 0").waitFor();
  await text("sample sample").waitFor();
  await layouts("hybrid");
  await fill("查询向量", "0 0");
  const invalid = page.waitForResponse((r) => r.url().endsWith("/queries"));
  await click("检索并返回");
  assert.equal((await (await invalid).json()).reason, "zero_query_vector");
  await page.getByRole("alert").filter({ hasText: "余弦相似度查询不能使用全零向量" }).waitFor();
  assert.equal(await page.locator(".hit").count(), 0);
});
