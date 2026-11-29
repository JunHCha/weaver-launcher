// Independently renders ONLY the approved mockup. Outputs candidates, never overwrites goldens.
// Review candidates before explicitly copying into goldens/. Not invoked by tests.
import {chromium} from '@playwright/test';
import {mkdir} from 'node:fs/promises';
import {resolve} from 'node:path';
import {fileURLToPath} from 'node:url';
const root = resolve(fileURLToPath(new URL('../..',import.meta.url)));
const browser = await chromium.launch();
await mkdir(new URL('./reference-candidates/',import.meta.url),{recursive:true});
for (const [mode,width] of [['folded',412],['expanded',342]]) {
  const page = await browser.newPage({viewport:{width,height:190},deviceScaleFactor:1,locale:'ko-KR',reducedMotion:'reduce'});
  await page.route('**/*',route => route.request().url().startsWith('file:') ? route.continue() : route.abort());
  await page.goto(`file://${root}/design/mockups/fold-adjusted-v4.html`);
  await page.evaluate(() => {
    const list = document.querySelector('.app .list');
    const heading = list.querySelector('.sh');
    const main = document.createElement('main');
    main.append(heading.cloneNode(true));
    for (const row of list.querySelectorAll('.swipe')) main.append(row.cloneNode(true));
    document.body.replaceChildren(main);
    const style = document.createElement('style');
    style.textContent = 'body{padding:0;background:var(--bg)}*{animation:none!important}';
    document.head.append(style);
  });
  await page.evaluate(() => document.fonts.ready);
  await page.screenshot({path:fileURLToPath(new URL(`./reference-candidates/approval-${mode}.png`,import.meta.url)),animations:'disabled'});
  await page.close();
}
await browser.close();
