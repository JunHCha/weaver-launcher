/* The APK panel preserves the approved folded/expanded approval hierarchy, and treats original
 * text as inert data. These Chromium goldens complement Kotlin contracts; device review is required.
 */
import {test, expect} from '@playwright/test';
import {readFile} from 'node:fs/promises';
import {resolve} from 'node:path';
import {fileURLToPath} from 'node:url';
const root = resolve(fileURLToPath(new URL('../..', import.meta.url)));
const assets = resolve(root,'android/app/src/main/assets/approvals');
const origin = 'https://appassets.androidplatform.net';
const fixture = {stateVersion:1,generation:'test-generation',rows:[
  {packageId:'a1',revision:1,title:'다라설비 UPS 정기점검 방문',meta:'가온 · 통화 · 11/18',badge:null,readable:true},
  {packageId:'a2',revision:2,title:'가상은행 펌뱅킹 1호기 원복',meta:'공유 메모 · 11/19',badge:'다시 확인',readable:true},
]};
async function bundled(page, snapshot = fixture) {
  await page.route('**/*', async route => {
    const url = new URL(route.request().url());
    if (url.origin !== origin || !url.pathname.startsWith('/assets/approvals/')) return route.abort();
    const path = resolve(assets,url.pathname.slice('/assets/approvals/'.length));
    await route.fulfill({path});
  });
  await page.addInitScript(snapshot => {
    window.sent = [];
    window.ApprovalNative = {postMessage(raw) {
      const m = JSON.parse(raw); window.sent.push(m);
      queueMicrotask(() => window.ApprovalNative.onmessage({data:JSON.stringify({...m,ok:true,payload:snapshot})}));
    }};
  },snapshot);
  await page.goto(`${origin}/assets/approvals/index.html#screen-test`);
  await page.evaluate(() => document.fonts.ready);
}
for (const [mode,width] of [['folded',412],['expanded',342]]) {
  test(`${mode} matches approved panel golden`, async ({page}) => {
    await page.setViewportSize({width,height:190});
    await bundled(page);
    await expect(page).toHaveScreenshot(`approval-${mode}.png`,{maxDiffPixels:0,animations:'disabled'});
  });
}
test('original text never becomes active HTML', async ({page}) => {
  const malicious = '<img src=x onerror="window.compromised=true"> & <script>bad()</script>';
  await bundled(page,{...fixture,rows:[{...fixture.rows[0],title:malicious,meta:malicious,badge:malicious}]});
  await expect(page.locator('.t')).toHaveText(malicious);
  await expect(page.locator('#panel img, #panel script')).toHaveCount(0);
  expect(await page.evaluate(() => window.compromised)).toBeUndefined();
});
test('tap sends revision checked review command', async ({page}) => {
  await bundled(page); await page.locator('.ap').first().click();
  expect(await page.evaluate(() => window.sent.at(-1))).toMatchObject({type:'openReview',payload:{packageId:'a1',expectedRevision:1}});
});
test('older state cannot resurrect dismissed content', async ({page}) => {
  await bundled(page);
  await page.evaluate(() => window.approvalPanel.receive({type:'approvalsChanged',payload:{stateVersion:0,generation:'test-generation',rows:[]}}));
  await expect(page.locator('.ap')).toHaveCount(2);
});
test('bridge failure remains visible without crashing the panel', async ({page}) => {
  await bundled(page);
  await page.evaluate(() => { window.ApprovalNative.postMessage = () => {throw new Error('native unavailable');}; });
  await page.locator('.ap').first().click();
  await expect(page.locator('#status')).toHaveText('패널 연결을 확인해 주세요');
  await expect(page.locator('.ap')).toHaveCount(2);
});
test('restores focus and scroll from native state after a viewport change', async ({page}) => {
  const rows = Array.from({length:20}, (_, i) => ({...fixture.rows[0], packageId:`row-${i}`}));
  await page.setViewportSize({width:412,height:190});
  await bundled(page, {...fixture, rows, uiState:{scrollAnchor:'500',focusTarget:'row-8'}});
  await expect(page.locator('[data-package-id="row-8"]')).toBeFocused();
  expect(await page.evaluate(() => window.scrollY)).toBe(500);
  await page.setViewportSize({width:342,height:190});
  await expect(page.locator('[data-package-id="row-8"]')).toBeFocused();
  await expect.poll(() => page.evaluate(() => window.sent.some(m => m.type === 'saveUiState' && m.payload.focusTarget === 'row-8'))).toBe(true);
});

test('reported height contains every approval row', async ({page}) => {
  const rows = Array.from({length:39}, (_, i) => ({...fixture.rows[0], packageId:`row-${i}`, title:`Approval ${i + 1}`}));
  await bundled(page, {...fixture, rows});
  await expect(page.locator('.ap')).toHaveCount(39);
  await expect.poll(() => page.evaluate(() => window.sent.filter(m => m.type === 'reportHeight').at(-1)?.payload.height || 0)).toBeGreaterThan(190);
  const height = await page.evaluate(() => window.sent.filter(m => m.type === 'reportHeight').at(-1).payload.height);
  await page.setViewportSize({width:412, height});
  const last = page.locator('[data-package-id="row-38"]');
  await expect(last).toBeInViewport();
  expect(await last.evaluate(el => el.getBoundingClientRect().bottom)).toBeLessThanOrEqual(height);
});
