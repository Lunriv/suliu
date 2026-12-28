const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const {base,x,ref,adoption} = JSON.parse(require("node:fs").readFileSync(0,"utf8"));

(async () => {
  const browser = await chromium.launch({headless:true});
  try {
    const page = await browser.newPage();
    page.setDefaultTimeout(8000);
    const button = name => page.getByRole("button", {name,exact:true});
    await page.goto(base+"/workbench/");
    const schema = await (await page.request.get(base+"/openapi.json")).json();
    const post = schema.paths["/api/v1/sources/{id}/submissions"].post;
    const request = post.requestBody.content["application/json"].schema;
    assert(!JSON.stringify(request).includes("#/$defs/"));
    assert(request.properties.change);
    for (const [key,value] of Object.entries({domain:"A",purpose:"use",token:"user"}))
      await page.locator('[name="'+key+'"]').fill(value);
    await button("进入工作台").click();
    await button("模型与接入").click();
    await button("批次对账").first().click();
    await page.locator('[name="ref"]').fill(ref);
    await page.locator('[name="dataset"]').fill(x);
    await button("批次对账").last().click();
    await page.getByText(/新增 0 · 修改 1 · 退出 0 · 沿用 1 · 待核 0/).waitFor();
    assert(!(await page.locator("body").innerText()).includes("old"));
    if (adoption) {
      assert(schema.components.schemas.Candidate.properties.correction);
      await button("采用内容").first().click();
      await page.locator('[name="mode"]').selectOption("correction");
      for (const [key,value] of Object.entries({...adoption,dataset:x,basis:"verified",correction:ref}))
        await page.locator('[name="'+key+'"]').fill(value);
      await button("采用内容").last().click();
      await page.getByText(/已采用 2 项/).waitFor();
    }
  } finally {
    await browser.close();
  }
})().catch(e => { console.error(e); process.exitCode=1; });
