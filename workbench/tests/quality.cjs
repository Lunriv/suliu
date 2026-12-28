const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const {base,x,ref} = JSON.parse(require("node:fs").readFileSync(0,"utf8"));

(async () => {
  const browser = await chromium.launch({headless:true});
  try {
    const page = await browser.newPage();
    page.setDefaultTimeout(8000);
    const button = name => page.getByRole("button", {name,exact:true});
    await page.goto(base+"/workbench/");
    for (const [key,value] of Object.entries({domain:"A",purpose:"use",token:"user"}))
      await page.locator('[name="'+key+'"]').fill(value);
    await button("进入工作台").click();
    await button("模型与接入").click();
    await button("批次对账").first().click();
    await page.locator('[name="ref"]').fill(ref);
    await page.locator('[name="dataset"]').fill(x);
    await page.getByLabel("按对照数据集规则预检质量").check();
    await button("批次对账").last().click();
    await page.getByText("质量预检 · 未达到阈值").waitFor();
    await page.getByText("沿用 1 · 重核 1").waitFor();
    await page.getByText(/适用总数 2 · 通过 1 · 失败 1/).waitFor();
    await page.getByText(/新增 0 · 修改 1 · 退出 0 · 沿用 1 · 待核 0/).waitFor();
    assert(!(await page.locator("body").innerText()).includes("old"));
  } finally {
    await browser.close();
  }
})().catch(e => { console.error(e); process.exitCode=1; });
