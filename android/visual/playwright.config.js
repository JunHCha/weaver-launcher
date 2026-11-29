import {defineConfig} from '@playwright/test';
export default defineConfig({
  testDir: '.', testMatch: 'approval.spec.js', workers: 1,
  // Missing or differing goldens always fail. No update script is offered.
  updateSnapshots: 'none',
  snapshotPathTemplate: '{testDir}/goldens/{arg}{ext}',
  use: {viewport: {width:412,height:190}, deviceScaleFactor:1, locale:'ko-KR', reducedMotion:'reduce'},
});
