const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const {base, model, target, requirement, submissions, migration} = JSON.parse(fs.readFileSync(0,"utf8"));

async function exercise(browser) {
  const page = await browser.newPage({viewport:{width:1280,height:900}});
  page.setDefaultTimeout(6000);
  const fill = (name, value) => page.locator('[name="'+name+'"]').fill(value);
  const click = name => page.getByRole("button",{name,exact:true}).last().click();
  await page.goto(base+"/workbench/");
  await fill("domain","A");
  await fill("purpose","use");
  await fill("token","user");
  await click("进入工作台");
  await page.getByRole("button",{name:"切换身份或范围"}).waitFor();
  await click("模型与接入");
  if (migration) {
    await click("采用内容");
    await page.locator('[name="mode"]').selectOption("migration");
    for (const [name,value] of Object.entries({dataset:target,requirement,model,previous:migration.selection,
      migration:migration.content,basis:"checked",readers:JSON.stringify(migration.readers)}))
      await fill(name,value);
    await click("采用内容");
    await page.getByText("已采用 2 项",{exact:false}).waitFor();
    await page.setViewportSize({width:390,height:900});
    assert(await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth));
    process.stdout.write(JSON.stringify(await page.locator(".notice code").allTextContents()));
    return;
  }
  await page.locator(".tabs").getByText("登记数据集").click();
  await fill("namespace","ui");
  await fill("key","created");
  await fill("model",model);
  await click("登记数据集");
  await page.getByText("数据集要求已登记").waitFor();
  await click("采用内容");
  await fill("dataset",target);
  await fill("requirement",requirement);
  await fill("model",model);
  await fill("basis","batch acceptance");
  await click("添加来源");
  for (const [i,ref] of submissions.entries())
    await page.getByLabel("来源 "+(i+1)+" · 提交引用").fill(ref);
  await page.getByPlaceholder("[0, 1]").first().fill("[0, 1]");
  await click("采用内容");
  await page.getByText("已采用 4 项",{exact:false}).waitFor();
  const refs = await page.locator(".notice code").allTextContents();
  for (const width of [1280,390]) {
    await page.setViewportSize({width,height:900});
    assert(await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth));
    if(process.env.P2_CAPTURE)
      await page.screenshot({path:process.env.P2_CAPTURE+"/adopt-"+width+".png",fullPage:true});
  }
  await fill("basis","edited");
  assert.equal(await page.locator(".notice").count(),0);
  process.stdout.write(JSON.stringify(refs));
}
(async()=>{
  const browser=await chromium.launch({headless:true});
  try { await exercise(browser); } finally { await browser.close(); }
})().catch(e=>{ console.error(e);process.exitCode=1; });
