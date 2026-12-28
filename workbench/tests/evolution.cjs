const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const {base,writer,reader,retire} = JSON.parse(require("node:fs").readFileSync(0,"utf8"));

(async () => {
  const browser = await chromium.launch({headless:true});
  try {
    const page = await browser.newPage();
    page.setDefaultTimeout(8000);
    const click = name => page.getByRole("button",{name,exact:true}).click();
    await page.goto(base+"/workbench/");
    for (const [key,value] of Object.entries({domain:"A",purpose:"govern",token:"viewer"}))
      await page.locator('[name="'+key+'"]').fill(value);
    await click("进入工作台");
    await click("模型与接入");
    await page.getByLabel("修订引用",{exact:true}).fill(writer);
    await page.getByLabel("读取方修订").fill(reader);
    if (retire) {
      await click("比较读取兼容性");
      await page.getByText("read · v · type · 冲突").waitFor();
      await page.getByLabel("决定原因").fill("reviewed");
      await click("确认停止新增采用");
      await page.getByText("决定已登记").waitFor();
      await page.getByLabel("停止与退役").selectOption("retire");
      await click("复核并退役");
      await page.getByText("存在未迁依赖，未退役").waitFor();
      await click("查看修订");
      await page.getByText("停止新增采用 · 全部范围 · 已生效",{exact:false}).waitFor();
      for (const width of [1280,390]) {
        await page.setViewportSize({width,height:900});
        assert(await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth));
      }
      return;
    }
    await page.getByLabel("影响定位方向").selectOption("reader");
    await click("查看使用影响");
    await page.getByText("已登记及实际使用范围").waitFor();
    await page.getByText("复核绑定",{exact:false}).first().waitFor();
    await click("本页已截断，查看下一页");
    await page.getByText("接收批次",{exact:true}).first().waitFor();
    await page.getByLabel("读取方修订").fill(writer);
    assert.equal(await page.getByText("已登记及实际使用范围").count(),0);
  } finally {
    await browser.close();
  }
})().catch(e=>{ console.error(e); process.exitCode=1; });
