const {chromium} = require("playwright");
const assert = require("node:assert/strict");
const {base, first, x, current} = JSON.parse(require("node:fs").readFileSync(0,"utf8"));

(async()=>{
  const browser = await chromium.launch({headless:true});
  try {
    const page = await browser.newPage({viewport:{width:1280,height:920}});
    const errors=[];
    page.on("pageerror",e=>errors.push(e.message));
    page.setDefaultTimeout(9000);
    const button=name=>page.getByRole("button",{name,exact:true});
    const field=name=>page.locator('[name="'+name+'"]');
    const text=()=>page.locator("body").innerText();
    async function login(token,purpose){
      await page.goto(base+"/workbench/");
      for (const [key,value] of Object.entries({domain:"A",purpose,token})) await field(key).fill(value);
      await button("进入工作台").click();
    }
    await login("viewer","use");
    await button("模型与接入").click();
    await button("质量决定").click();
    await field("content").fill(first.content);
    await field("requirement").fill(current.requirement);
    const submit=async name=>{
      const response=page.waitForResponse(r=>r.url().endsWith("/judgments"));
      await button(name).click();
      return (await response).json();
    };
    const checked=await submit("提交重核");
    await page.getByText(/仍需批准/).waitFor();
    await page.getByRole("combobox",{name:"操作"}).selectOption("approve");
    await field("prior").fill(checked.judgment);
    await field("basis").fill("review");
    const release=await submit("确认批准");
    await page.getByText(/已批准/).waitFor();
    assert(release.judgment);
    await login("user","use");
    await button("模型与接入").click();
    await button("采用内容").first().click();
    await field("mode").selectOption("old");
    for (const [key,value] of Object.entries({dataset:x, model:current.modelRevision, content:first.content,
        previous:first.selection, requirement:current.requirement, basis:"checked", approval:release.judgment}))
      await field(key).fill(value);
    await button("采用内容").last().click();
    await page.getByText("实际批准引用").waitFor();
    assert((await text()).includes(release.judgment));
    assert.equal(await page.locator(".quality-counts dd").allTextContents().then(a=>a.join(",")), "2,1,0,1,0");
    assert.equal(await button("核查采用依据").count(),0);
    await login("viewer","govern");
    await button("追溯与治理").click();
    await button("质量核查").click();
    await field("kind").selectOption("content");
    await field("ref").fill(first.content);
    await button("核查质量依据").click();
    await page.getByText("证据不足",{exact:true}).waitFor();
    assert(!(await text()).includes("private"));
    await button("查看实际批准").click();
    await button("查看批准所据判断").click();
    await button("查看原始观察").click();
    await page.getByText(first.judgment,{exact:true}).waitFor();
    assert((await text()).includes("沿用 0 · 重核 2"));
    await page.setViewportSize({width:390,height:844});
    assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
    await button("数据探索").click();
    await page.getByLabel("目标类型").selectOption("content");
    await page.getByLabel("所属数据集").fill(x);
    await page.getByLabel("固定内容版引用").fill(first.content);
    await button("读取能力").click();
    await button("核查版本质量").click();
    await page.getByText("证据不足",{exact:true}).waitFor();
    assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
    await button("切换身份或范围").click();
    assert(!(await text()).includes(first.judgment));
    await login("owner","govern");
    await button("追溯与治理").click();
    await button("质量核查").click();
    await field("ref").fill(first.judgment);
    await button("核查质量依据").click();
    await page.getByText(/仅可核查关系/).waitFor();
    assert.equal(await page.locator(".quality-counts").count(),0);
    assert.deepEqual(errors,[]);
  } finally { await browser.close(); }
})().catch(e=>{console.error(e);process.exitCode=1;});
