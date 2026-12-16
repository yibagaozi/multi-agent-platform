import fs from 'node:fs/promises';
import assert from 'node:assert/strict';
import {fileURLToPath} from 'node:url';
const {chromium}=await import(process.env.PLAYWRIGHT_MODULE || 'playwright');
const root=fileURLToPath(new URL('../',import.meta.url));
await fs.mkdir(root+'/.evaluation',{recursive:true});
const browser=await chromium.launch({...(process.env.CHROME_PATH ? {executablePath:process.env.CHROME_PATH} : {}),headless:true,args:['--disable-background-networking']});
try {
 const page=await browser.newPage({viewport:{width:1440,height:1000},deviceScaleFactor:1});
 const errors=[];page.on('pageerror',e=>errors.push(String(e)));
 await page.addInitScript(()=>{window.EventSource=class{addEventListener(){}close(){}};});
 await page.route('**/*',async route=>{
  const url=new URL(route.request().url());
  const staticFiles={'/':'index.html','/style.css':'style.css','/app.js':'app.js','/markdown.js':'markdown.js'};
  if(staticFiles[url.pathname])return route.fulfill({body:await fs.readFile(root+'/evaluation/web_static/'+staticFiles[url.pathname]),contentType:url.pathname.endsWith('.js')?'text/javascript':url.pathname.endsWith('.css')?'text/css':'text/html'});
  if(url.pathname==='/api/config')return route.fulfill({json:{scenarios:[{id:'Newsroom',tasks:[]}]}});
  if(url.pathname.endsWith('/files')||url.pathname==='/api/sessions')return route.fulfill({json:[]});
  throw new Error('Unexpected browser request: '+url);
 });
 await page.goto('http://127.0.0.1:8879');await page.waitForFunction(()=>window.ChatMarkdown&&document.querySelector('.theme-toggle'));
 await page.evaluate(async()=>{await connect('chat-preview','idle');});
 const sample='## Draft ready\n\n**Main result:** a news article and channel summaries are saved.\n\n### Deliverables\n- `article.html` — browser-ready article\n- `article.md` — editable source\n- `channel_pack.md` — email and social copy\n\n**Check:** files generated. **Open item:** source claims are still unverified.\n\n程序交付摘要\n执行正常结束；验收另行评定。\n- lead/article.html\n- lead/article.md\n工具检查：成功 3 次，失败 0 次。';
 await page.evaluate(text=>event({type:'message',speaker:'lead',text}),sample);
 assert.equal(await page.locator('.message.assistant h3').first().textContent(),'Draft ready');
 assert.equal(await page.locator('.message.assistant strong').first().textContent(),'Main result:');
 assert.equal(await page.locator('.message.assistant details[open]').count(),0);
 await page.evaluate(()=>event({type:'task_complete',records:[{kind:'goal',task_id:'demo-1',execution_ok:true,acceptance_status:'unjudged'}]}));
 await page.screenshot({path:root+'/.evaluation/chat-output-preview.png',fullPage:true});
 // Tables render as native HTML and all model-supplied HTML stays inert.
 await page.evaluate(()=>{const t=document.createElement('div');t.id='test-render';document.body.append(t);ChatMarkdown.render(t,'### Test\n\n| File | State |\n| --- | --- |\n| `a.md` | **Ready** |\n\n<script>window.PWNED=1</script>\n\n[x](javascript:alert(1))\n\n```html\n<img src=x onerror="window.PWNED=2">\n```');});
 assert.equal(await page.locator('#test-render table tbody tr').count(),1);
 assert.equal(await page.locator('#test-render script,#test-render img').count(),0);
 assert.equal(await page.locator('#test-render a').count(),0);
 assert.equal(await page.evaluate(()=>window.PWNED),undefined);
 await page.evaluate(()=>document.querySelector('#test-render').remove());
 // Stream chunks must preserve Markdown source and not create a duplicate final reply.
 await page.evaluate(()=>{event({type:'stream_start',stream_id:'s1',agent_id:'reviewer'});event({type:'delta',stream_id:'s1',agent_id:'reviewer',text:'## Check\n\n**Re'});event({type:'delta',stream_id:'s1',agent_id:'reviewer',text:'ady**.'});event({type:'stream_end',stream_id:'s1'});event({type:'message',speaker:'reviewer',text:'## Check\n\n**Ready**.'});});
 assert.equal(await page.locator('.message.assistant').count(),2);
 assert.equal(await page.locator('.message.assistant').last().locator('strong').textContent(),'Ready');
 await page.evaluate(()=>event({type:'message',speaker:'writer',text:'## Summary\n\n'+('Long detail. '.repeat(400))+'\n\nLimitations: UNVERIFIED-END'}));
 const long=page.locator('.message.assistant').last();
 assert.equal(await long.locator('.full-response').count(),1);
 assert.equal(await long.locator('.full-response[open]').count(),0);
 assert.equal(await long.locator('.response-caveat').count(),1);
 await long.locator('.full-response summary').click();
 assert((await long.locator('.full-response').textContent()).includes('UNVERIFIED-END'));
 await page.locator('.theme-toggle').click();
 assert.equal(await page.evaluate(()=>document.documentElement.dataset.theme),'light');
 await page.setViewportSize({width:390,height:844});
 assert(await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth));
 assert.deepEqual(errors,[]);
 console.log('PASS: Markdown, tables, inert HTML/URLs, stream dedup, details, warnings, themes, mobile.');
} finally {await browser.close();}
