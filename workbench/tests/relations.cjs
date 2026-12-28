const {chromium} = require("playwright");
const assert = require("node:assert/strict");
const {base,mapping,pair,validAt,knownAt,order} = JSON.parse(require("node:fs").readFileSync(0,"utf8"));

(async()=>{
  const browser = await chromium.launch({headless:true});
  try {
    const page = await browser.newPage({viewport:{width:1280,height:920}});
    const errors=[];
    page.on("pageerror",e=>errors.push(e.message));
    page.setDefaultTimeout(9000);
    const button=name=>page.getByRole("button",{name,exact:true});
    const field=name=>page.locator('[name="'+name+'"]');
    const visible=text=>page.getByText(text,{exact:true}).first().waitFor();
    const trace=async name=>{
      const sent=page.waitForRequest(r=>r.method()==="POST" && new URL(r.url()).pathname.endsWith("/api/v1/lineage-queries"));
      await button(name).click();
      return (await sent).postDataJSON();
    };
    const capture=async name=>{
      assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
      if(process.env.P2C_CAPTURE) await page.screenshot({path:process.env.P2C_CAPTURE+"/"+name+".png",fullPage:true});
    };
    await page.goto(base+"/workbench/");
    for(const [k,v] of Object.entries({domain:"A",purpose:"govern",token:"viewer"})) await field(k).fill(v);
    for(const name of ["进入工作台","追溯与治理","关系核查"]) await button(name).click();
    const kind=page.getByLabel("核查对象");
    await kind.selectOption("identity");
    await field("validAt").fill(validAt);
    await field("knownAt").fill(knownAt);
    await kind.selectOption("mapping");
    await field("mapping").fill(mapping);
    const relation=await trace("核查组合依据");
    assert.equal(relation.granularity,"relation");
    assert.equal(relation.start.target.ref,mapping);
    assert(!("grant" in relation) && !("identityDecision" in relation));
    await visible("历史准入 1 笔 · 未决 1 笔");
    assert(!(await page.locator("body").innerText()).includes("关联计算尚未启用"));
    await visible("原身份决定已被接替");
    await visible("A · model 原许可已关闭");
    await visible("尚缺 实体确认、关联计算能力");
    assert(!(await page.locator("body").innerText()).includes("evidence-confirm"));
    await capture("relation-summary");
    await field("grant").fill(mapping);
    await field("identityDecision").fill(order);
    await kind.selectOption("identity");
    assert.equal(await field("validAt").inputValue(),"");
    assert.equal(await field("knownAt").inputValue(),"");
    for(const side of ["left","right"]) {
      const e=pair[side];
      await field(side+"Domain").fill(e.domain);
      await field(side+"Submission").fill(e.submission);
      await field(side+"Position").fill(String(e.position));
    }
    await field("scopeKey").fill(pair.scopeKey);
    await field("validAt").fill(validAt);
    const identity=await trace("核查实体关系");
    assert.equal(identity.granularity,"identity");
    assert.equal(identity.validAt,validAt);
    assert(!("knownAt" in identity));
    await visible("关系已解除");
    await field("knownAt").fill(knownAt);
    await button("核查实体关系").click();
    await visible("已确认同一实体");
    await page.setViewportSize({width:390,height:844});
    await capture("relation-mobile");
    await button("撤回清查").first().click();
    await page.getByLabel("撤回引用").fill(order);
    await button("撤回清查").last().click();
    await visible("组合禁令与清查范围");
    await visible("历史准入 1 笔 · 未决 1 笔");
    assert.deepEqual(errors,[]);
  } finally { await browser.close(); }
})().catch(e=>{console.error(e);process.exitCode=1});
