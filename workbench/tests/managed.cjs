const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const {base,x,content,sources,history} = JSON.parse(fs.readFileSync(0,"utf8"));

async function exercise(browser) {
  const page = await browser.newPage({viewport:{width:1280,height:900}});
  page.setDefaultTimeout(8000);
  const click = name => page.getByRole("button",{name,exact:true}).last().click();
  const receipts = [];
  await page.goto(base+"/workbench/");
  async function connect(token, purpose) {
    for (const [key,value] of Object.entries({domain:"A",purpose,token}))
      await page.locator('[name="'+key+'"]').fill(value);
    await click("进入工作台");
    await page.getByRole("button",{name:"切换身份或范围"}).waitFor();
  }
  await connect("viewer","use");
  const kind = page.getByLabel("目标类型");
  if (history) {
    await kind.selectOption("dataset");
    await page.getByLabel("有效时点").fill(history.valid);
    await page.getByLabel("获知截止").fill(history.cutoff);
    await page.locator('button[title="'+x+'"]').click();
    for (const value of ["B","C"]) {
      if (value === "C") {
        await page.getByLabel("获知截止").fill("");
        assert.equal(await page.locator("tbody").count(),0);
        await click("读取能力");
      }
      await click("运行查询");
      await page.locator('td[data-output="code"]').getByText(value,{exact:true}).waitFor();
      await page.getByText(value==="B"?"当时所知":"当前重述",{exact:true}).waitFor();
      for (const width of [1280,390]) {
        await page.setViewportSize({width,height:900});
        assert(await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth));
        if (process.env.P2C_CAPTURE && value==="B")
          await page.screenshot({path:process.env.P2C_CAPTURE+"/history-"+width+".png",fullPage:true});
      }
    }
    await click("查证交付");
    await click("交付查证");
    await page.getByText("原交接内容版",{exact:true}).waitFor();
    await click("切换身份或范围");
    await connect("viewer","govern");
    await page.getByLabel("起点").selectOption("submission");
    await page.getByLabel("提交引用").fill(history.seed);
    await page.locator('[name=position]').fill("0");
    await page.getByLabel("来源有效时点").fill(history.valid);
    await page.getByLabel("来源获知截止").fill(history.cutoff);
    await click("血缘追溯");
    await page.getByText(/来源修订 2 · 位置 0/).waitFor();
    return;
  }
  for (const [key,id] of [["dataset",x],["content",content]]) {
    await kind.selectOption(key);
    assert.equal(await page.locator("tbody").count(),0);
    await page.locator('button[title="'+id+'"]').click();
    if (key === "content") {
      const route = "/datasets/" + x + "/revisions/" + content;
      const fetched = page.waitForResponse(r => new URL(r.url()).pathname.endsWith(route));
      await click("核对固定版结构");
      const detail = await (await fetched).json();
      assert.deepEqual(detail.target, { kind: "content", dataset: x, ref: content });
      assert.equal(Object.hasOwn(detail.descriptor.fields, "gate"), false);
      await page.getByText("原固定版结构", { exact: true }).waitFor();
      assert.equal(await page.locator("tbody").count(), 0);
    }
    const sent = page.waitForResponse(r => r.url().endsWith("/queries"));
    await click("运行查询");
    const reply = await (await sent).json();
    receipts.push(reply.deliveryRef);
    assert.equal(reply.contents[0].content,content);
    await page.locator("tbody").waitFor();
    assert.deepEqual((await page.locator("tbody td[data-output]").allTextContents()).sort(),["a","b","b","d"]);
    assert(!(await page.locator("body").innerText()).includes("gate"));
    for (const width of [1280,390]) {
      await page.setViewportSize({width,height:900});
      assert(await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth));
      if(process.env.P2C_CAPTURE)
        await page.screenshot({path:process.env.P2C_CAPTURE+"/managed-"+width+".png",fullPage:true});
    }
  }
  await page.setViewportSize({width:1280,height:900});
  await click("查证交付");
  await click("交付查证");
  await page.getByText("平台已发 · 对方签收未知").waitFor();
  await click("切换身份或范围");
  await connect("viewer","govern");
  await page.getByRole("heading", { name: "追溯与治理", exact: true }).waitFor();
  assert.equal(await page.getByLabel("交付引用", { exact: true }).inputValue(), "");
  assert.equal(await page.locator("code").filter({hasText: receipts[0]}).count(), 0);
  await page.getByLabel("交付引用").fill(receipts[0]);
  await click("血缘追溯");
  await page.getByText("接收端 1 个 · 输入 1 项 · 来源贡献 2 条").waitFor();
  await page.getByText("版内位置 2、3 ← 来源位置 0、1").waitFor();
  await click("切换身份或范围");
  await connect("user","use");
  await click("模型与接入");
  await page.locator(".tabs").getByText("采用内容").click();
  await click("添加来源");
  for (const [i,ref] of sources.entries())
    await page.getByLabel("来源 "+(i+1)+" · 提交引用").fill(ref);
  await page.getByPlaceholder("[0, 1]").first().fill("[0, 1]");
  await click("预览实收差额");
  await page.getByText(/实收 3 · 有效 3 · 拟取 2 · 实收差额 1/).waitFor();
  await page.getByText(/实收 2 · 有效 2 · 拟取 2 · 实收差额 0/).waitFor();
  process.stdout.write(JSON.stringify(receipts));
}
(async()=>{
  const browser=await chromium.launch({headless:true});
  try { await exercise(browser); } finally { await browser.close(); }
})().catch(e=>{ console.error(e);process.exitCode=1; });
