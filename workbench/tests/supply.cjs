const {chromium}=require("playwright");
const assert=require("node:assert/strict");
const {base,x,content,domain,expected,selection,fieldPath}=JSON.parse(require("node:fs").readFileSync(0,"utf8"));

async function exercise(browser) {
  const page=await browser.newPage({viewport:{width:1280,height:900}});
  page.setDefaultTimeout(12000);
  const click=name=>page.getByRole("button",{name,exact:true}).last().click();
  const field=(label,value)=>page.getByLabel(label,{exact:true}).fill(value);
  const errors=[];
  page.on("pageerror",e=>errors.push(e.message));
  await page.goto(base+"/workbench/");
  async function enter(token,purpose="use") {
    for(const [key,value] of Object.entries({token,domain,purpose}))
      await page.locator('[name="'+key+'"]').fill(value);
    await click("进入工作台");
  }
  let basis;
  if (!selection) {
    await enter("viewer");
    await click("发布核查");
    await field("服务范围键","main");
    await field("接收方","owner");
    await field("数据集引用",x);
    await field("确定内容版",content);
    await click("准备发布候选");
    await page.getByText(/准备时无缺项/).waitFor();
    await field("核准依据","verified");
    const selected=page.waitForResponse(r=>r.url().endsWith("/selections"));
    await click("确认供应选择");
    basis=await (await selected).json();
    await page.getByText("已记录供应选择",{exact:true}).waitFor();
    await click("核查原选择");
    await page.getByText("已记录供应选择",{exact:true}).waitFor();
    await click("切换身份或范围");
  }
  await enter("owner");
  await click("正式供应");
  await page.locator('button[title="'+x+'"]').click();
  await click("加入 dataset");
  await click("增加投影");
  await click("加入 dataset");
  await page.getByLabel("输入角色").last().fill("peer");
  if (fieldPath) {
    const choices=page.getByRole("combobox",{name:"投影字段"});
    assert.equal(await choices.count(),3);
    for (const field of await choices.all()) await field.selectOption(JSON.stringify(fieldPath));
  }
  const response=page.waitForResponse(r=>r.url().endsWith("/queries"));
  await click("运行查询");
  const data=await (await response).json();
  assert.equal(data.outputs.length,2);
  for (const key of ["out1","out2","out3"]) {
    const cells=page.locator('[data-output="'+key+'"]');
    await cells.first().waitFor();
    assert.deepEqual((await cells.allTextContents()).sort(),[...expected].sort());
  }
  assert(!(await page.locator("body").innerText()).includes(content));
  await click("查证交付");
  await click("交付查证");
  await page.getByText("交接时供应选择",{exact:true}).waitFor();
  await page.getByText(/平台已发/).waitFor();
  await click("切换身份或范围");
  assert.equal(await page.locator("[data-output]").count(),0);
  if (selection) {
    assert(data.resolvedInputs.every(i=>i.selection===selection));
    assert.deepEqual(errors,[]);
    console.log(data.deliveryRef);
    return;
  }
  await enter("viewer");
  await click("数据探索");
  await click("供应退出");
  await field("服务范围键","main");
  await field("接收方","owner");
  await field("发布清单引用",basis.manifest.release);
  await field("当前供应选择引用",basis.selection);
  await page.getByLabel("已登记的在途交接").selectOption("stop");
  await field("退出原因","term");
  await page.getByRole("checkbox").check();
  await click("确认结束供应");
  await page.getByText("已结束指定供应",{exact:true}).waitFor();
  await click("切换身份或范围");
  await enter("viewer","govern");
  await click("追溯与治理");
  await click("退出清查");
  await field("清查引用",basis.selection);
  await click("查供应与共享引用");
  await page.getByText(/已停供 · main/).waitFor();
  await page.getByText(/已发 1 · 未发 0/).waitFor();
  assert.deepEqual(errors,[]);
  console.log(data.deliveryRef);
}
(async()=>{
  const browser=await chromium.launch({headless:true});
  try {await exercise(browser)} finally {await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
