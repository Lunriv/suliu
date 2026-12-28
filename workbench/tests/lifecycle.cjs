const {chromium}=require("playwright");
const assert=require("node:assert/strict");
const {base,order}=JSON.parse(require("node:fs").readFileSync(0,"utf8"));

async function exercise(browser) {
  const page=await browser.newPage({viewport:{width:1280,height:900}});
  page.setDefaultTimeout(12000);
  const click=name=>page.getByRole("button",{name,exact:true}).last().click();
  const field=(label,value)=>page.getByLabel(label,{exact:true}).fill(value);
  const errors=[];
  page.on("pageerror",e=>errors.push(e.message));
  await page.goto(base+"/workbench/");
  async function enter(token,purpose="use") {
    for(const [key,value] of Object.entries({token,domain:"A",purpose}))
      await page.locator('[name="'+key+'"]').fill(value);
    await click("进入工作台");
  }
  await enter("owner","govern");
  await click("追溯与治理");
  await click("副本处置");
  await field("定位引用",order);
  await click("定位副本");
  await page.getByText(/已阻断 · 共 1 项/).waitFor();
  await field("处置依据","reviewed");
  await page.getByRole("checkbox").check();
  await click("确认隔离指定位置");
  await page.getByText(/已隔离 1/).waitFor();
  await click("核验本地凭证");
  await page.getByText("核验决定",{exact:true}).waitFor();
  await click("撤回清查");
  await field("撤回引用",order);
  // 分别模拟已证端与位置不明的端并存、已证卷另有未确认传输。随后仍按真实清查核验。
  for (const correspondence of [true,false]) {
    await page.route(url=>url.pathname.endsWith("/withdrawals/"+order),async route=>{
      const response=await route.fetch();
      const json=await response.json();
      json.unconfirmed=json.pendingTransmission=1;
      const row=json.items[0];
      row.observation="partial";
      row.authorizedMembers=correspondence?null:2;
      row.providedMembers=1;
      row.missing.push("volumes",correspondence?"member_correspondence":"transmission_confirmation");
      row.file={volumeCount:2,confirmed:[0],missing:[1],pending:correspondence?[]:[1],continuousMembers:1};
      await route.fulfill({response,json});
    },{times:1});
    await click("撤回清查");
    await page.getByText(correspondence?"部分卷已发，所查成员与这些卷的对应关系待核。":"发送待核卷号 1").waitFor();
    await page.getByText("平台部分已发 · 对方签收未知").waitFor();
    if(correspondence) await page.getByText("获准条数待核 · 已证实发 1 条").waitFor();
    await page.getByText("核验外部处置材料").click();
    const choices=page.getByLabel("处置结果");
    assert(await choices.locator('[value="erased"]').isDisabled());
    assert(await choices.locator('[value="partial"]').isEnabled());
  }
  await click("撤回清查");
  await page.getByText("已阻断 · 外部处置未证 1 笔").waitFor();
  await page.getByText("核验外部处置材料").click();
  await field("材料引用","verified-material");
  const t=new Date();
  await field("材料所证时间（本地）",new Date(t.getTime()-t.getTimezoneOffset()*60000).toISOString().slice(0,-1));
  await page.getByLabel("处置结果").selectOption("erased");
  await page.getByRole("checkbox").check();
  await click("记录外部核验");
  await page.getByText("已阻断 · 外部处置未证 0 笔").waitFor();
  await page.getByText("外部核验决定",{exact:true}).waitFor();
  assert.deepEqual(errors,[]);
}
(async()=>{
  const browser=await chromium.launch({headless:true});
  try {await exercise(browser)} finally {await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
