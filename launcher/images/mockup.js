// Sets the screens drawn by ReadmeShotsTest into drawn phones, for the README.
//
//   ./gradlew testDebugUnitTest --tests '*ReadmeShotsTest*' -Dweaver.screenshotDir=/tmp/weaver-shots
//   node images/mockup.js /tmp/weaver-shots        (needs Playwright with Chromium)
//
// The phone is drawn here from its published measurements (Galaxy Z Fold8: 161.4 x 123.9 mm open, 81.9 x 123.9 mm
// folded). No picture of the maker's is used.
const fs = require('fs')
const path = require('path')
const { chromium } = require('playwright')

const shots = process.argv[2]
const out = __dirname
const font = (name) => fs.readFileSync(path.join(__dirname, '../app/src/main/res/font', name)).toString('base64')
const shot = (name) => `data:image/png;base64,${fs.readFileSync(path.join(shots, `readme-${name}.png`)).toString('base64')}`

const MM = 5 // CSS pixels per millimetre before a phone is scaled into its picture

// Size of the body and the panel in mm and of the panel in dp; the status bar above the shot and the camera cutout to its left, in dp, as read from the phone.
// The gesture bar below the shot is 15 dp.
const PANEL = {
  open: { mm: [161.4, 123.9], screen: [153.9, 116.2], dp: [933, 704], top: 30, left: 0 },
  upright: { mm: [123.9, 161.4], screen: [116.2, 153.9], dp: [704, 933], top: 30, left: 0 },
  cover: { mm: [81.9, 123.9], screen: [74.1, 117], dp: [475, 751], top: 42, left: 0 },
  desk: { mm: [123.9, 81.9], screen: [117, 74.1], dp: [751, 475], top: 30, left: 40 },
}
// Where the front cameras sit, as a share of the panel. The turned phones have their top edge on the left.
const HOLE = { open: [0.75, 0.024], upright: [0.024, 0.25], cover: [0.5, 0.028], desk: [0.028, 0.5] }

function screen(kind, name, dark) {
  const { dp, top, left } = PANEL[kind]
  const ink = dark ? '#F1EFE9' : '#151515'
  const [hx, hy] = HOLE[kind]
  const u = (n) => `calc(${n} * var(--dp))`
  return `<div class="screen" style="background:${dark ? '#131312' : '#F4F2EC'};color:${ink}">
    <div class="status" style="height:${u(top)};font-size:${u(12.5)};padding:0 ${u(kind === 'cover' || kind === 'desk' ? 26 : 30)}">
      <span>10:09</span>
      <svg viewBox="0 0 58 14" style="height:${u(11.5)}" fill="${ink}">
        <path d="M0 11h3v3H0zM5 8h3v6H5zM10 5h3v9h-3zM15 1h3v13h-3z"/>
        <path d="M31 14l-3.2-4a5 5 0 0 1 6.4 0zM24.6 6.2a10.2 10.2 0 0 1 12.8 0l-1.7 2.1a7.5 7.5 0 0 0-9.4 0z"/>
        <rect x="43" y="1.5" width="13" height="11" rx="3"/>
      </svg>
    </div>
    <img src="${shot(name)}" style="width:${u(dp[0] - left)};margin-left:${u(left)};display:block">
    <i class="pill" style="width:${u(108)};height:${u(3.5)};bottom:${u(6)};background:${ink}"></i>
    <i class="hole" style="left:${hx * 100}%;top:${hy * 100}%;width:${u(15)};height:${u(15)}"></i>
  </div>`
}

/** One flat phone. [fold] draws the soft line where the inner screen bends. */
function body(kind, name, dark) {
  const { mm, screen: s, dp } = PANEL[kind]
  const inner = kind === 'open' || kind === 'upright'
  const style = `width:${mm[0] * MM}px;height:${mm[1] * MM}px;--dp:${(s[0] * MM) / dp[0]}px;--bx:${((mm[0] - s[0]) / 2) * MM}px;--by:${((mm[1] - s[1]) / 2) * MM}px`
  const crease = inner ? `<b class="crease ${kind}"></b>` : `<b class="spine ${kind}"></b>`
  return `<div class="phone" style="${style}">${screen(kind, name, dark)}${crease}</div>`
}

/** An inner screen held not quite flat: the two halves lean toward the viewer from the fold, like an open book. */
function bent(kind, name, dark, lean) {
  const flat = body(kind, name, dark)
  const [w, h] = PANEL[kind].mm.map((n) => n * MM)
  const half = (at, turn, shift) => `<div class="half ${kind}" style="${at};transform:${turn}"><div style="position:absolute;${shift}">${flat}</div><s class="shade"></s></div>`
  const halves =
    kind === 'open'
      ? half(`left:0;top:0;width:${w / 2}px;height:${h}px;transform-origin:100% 50%`, `rotateY(${lean}deg)`, 'left:0;top:0') +
        half(`left:${w / 2}px;top:0;width:${w / 2}px;height:${h}px;transform-origin:0 50%`, `rotateY(${-lean}deg)`, `left:${-w / 2}px;top:0`)
      : half(`left:0;top:0;width:${w}px;height:${h / 2}px;transform-origin:50% 100%`, `rotateX(${-lean}deg)`, 'left:0;top:0') +
        half(`left:0;top:${h / 2}px;width:${w}px;height:${h / 2}px;transform-origin:50% 0`, `rotateX(${lean}deg)`, `left:0;top:${-h / 2}px`)
  return `<div class="bent" style="width:${w}px;height:${h}px"><u class="ground"></u>${halves}</div>`
}

const place = (html, x, y, scale, z = 1, extra = '') =>
  `<div class="place" style="left:${x}px;top:${y}px;z-index:${z};transform:scale(${scale}) ${extra}">${html}</div>`
const caption = (title, text, x, y, width = 320, dark = false) =>
  `<div class="caption${dark ? ' dark' : ''}" style="left:${x}px;top:${y}px;width:${width}px"><h2>${title}</h2><p>${text}</p></div>`

const css = `
@font-face{font-family:Grotesk;src:url(data:font/ttf;base64,${font('space_grotesk.ttf')});font-weight:300 700}
@font-face{font-family:Inter;src:url(data:font/ttf;base64,${font('inter.ttf')});font-weight:100 900}
*{margin:0;box-sizing:border-box}
body{position:relative;overflow:hidden;font-family:Inter;color:#151515;background:radial-gradient(120% 130% at 50% 0%,#E6E2D8 0%,#D6D1C5 100%)}
body.night{background:radial-gradient(120% 130% at 50% 0%,#3A3936 0%,#232220 100%);color:#F1EFE9}
.place{position:absolute;transform-origin:0 0}
.phone{position:relative;border-radius:${10.5 * MM}px;padding:var(--by) var(--bx);
  background:linear-gradient(#0B0B0B,#0B0B0B) padding-box,linear-gradient(135deg,#8E8C88,#4B4A48 28%,#77756F 52%,#3A3937 78%,#8A8883) border-box;
  border:3px solid transparent;background-clip:padding-box,border-box;
  box-shadow:0 0 0 1px #2B2A28,0 60px 90px -30px rgba(40,34,22,.5),0 24px 36px -14px rgba(40,34,22,.35)}
.phone .screen{position:absolute;left:calc(var(--bx) - 3px);right:calc(var(--bx) - 3px);top:calc(var(--by) - 3px);bottom:calc(var(--by) - 3px);border-radius:${7.4 * MM}px;overflow:hidden}
.status{display:flex;justify-content:space-between;align-items:center;font-family:Inter;font-weight:600}
.pill{position:absolute;left:50%;transform:translateX(-50%);border-radius:9px;opacity:.75}
.hole{position:absolute;border-radius:50%;transform:translate(-50%,-50%);background:radial-gradient(circle at 45% 40%,#23262B 0 22%,#060606 40%)}
.crease,.spine{position:absolute;pointer-events:none}
.crease.open{left:50%;top:0;bottom:0;width:26px;margin-left:-13px;background:linear-gradient(90deg,transparent,rgba(0,0,0,.035) 46%,rgba(255,255,255,.08) 54%,transparent)}
.crease.upright{top:50%;left:0;right:0;height:26px;margin-top:-13px;background:linear-gradient(transparent,rgba(0,0,0,.035) 46%,rgba(255,255,255,.08) 54%,transparent)}
.spine.cover{left:-3px;top:${9 * MM}px;bottom:${9 * MM}px;width:4px;background:linear-gradient(transparent,#A5A39E 12%,#8C8A85 88%,transparent)}
.spine.desk{bottom:-3px;left:${9 * MM}px;right:${9 * MM}px;height:4px;background:linear-gradient(90deg,transparent,#A5A39E 12%,#8C8A85 88%,transparent)}
.bent{position:relative;perspective:2600px}
.half{position:absolute;overflow:hidden}
.half .phone{box-shadow:none}
.ground{position:absolute;inset:3% 2.5% 0;border-radius:${11 * MM}px;box-shadow:0 60px 90px -20px rgba(40,34,22,.55),0 24px 40px -6px rgba(40,34,22,.35)}
.night .ground{box-shadow:0 60px 90px -20px rgba(0,0,0,.7)}
.shade{position:absolute;inset:0;pointer-events:none}
.half.open:nth-of-type(1) .shade{background:linear-gradient(90deg,transparent 60%,rgba(30,24,10,.055))}
.half.open:nth-of-type(2) .shade{background:linear-gradient(90deg,rgba(255,255,255,.05),transparent 25%)}
.half.upright:nth-of-type(1) .shade{background:linear-gradient(transparent 65%,rgba(30,24,10,.045))}
.half.upright:nth-of-type(2) .shade{background:linear-gradient(rgba(255,255,255,.05),transparent 25%)}
.caption{position:absolute}
.caption h2{font-family:Grotesk;font-weight:500;font-size:25px;letter-spacing:-.02em}
.caption p{margin-top:7px;font-size:15.5px;line-height:1.5;color:#5E5A50}
.night .caption p{color:#A8A49A}
h1{position:absolute;font-family:Grotesk;font-weight:500;letter-spacing:-.035em;font-size:58px;line-height:1.02}
h1 em{color:#F05A14;font-style:normal}
.tag{position:absolute;font-size:19px;color:#5E5A50}
`

const pictures = {
  hero: [1280, 830, '', () =>
    `<h1 style="left:72px;top:58px">Weaver Launcher<em>.</em></h1><div class="tag" style="left:76px;top:130px">A quiet home screen. Recommended on Galaxy Z Fold8.</div>` +
    place(bent('open', 'unfolded', false, 9), 72, 194, 0.93) + place(body('cover', 'cover', false), 874, 262, 0.82, 2)],
  turned: [1280, 760, '', () =>
    place(bent('upright', 'upright', false, 7), 84, 52, 0.8) + place(body('desk', 'desk', false), 652, 118, 0.88) +
    caption('Upright', 'Month above, apps below.', 652, 566, 250) + caption('On the desk', 'Folded and turned: a month, a large clock and the switches.', 922, 566, 280)],
  details: [1280, 760, '', () =>
    [['letters', 'Rub the edge', 'The list runs to the letter under your thumb.'], ['switches', 'Five rockers', 'Tap, slide up or slide down: fifteen apps in one bar.'], ['cover', 'AirPods at a glance', 'Left, right and case, beside the clock.']]
      .map(([n, t, d], i) => place(body('cover', n, false), 80 + i * 392, 56, 0.86) + caption(t, d, 84 + i * 392, 628, 330)).join('')],
  night: [1280, 700, 'night', () =>
    place(bent('open', 'unfolded-dark', true, 9), 60, 62, 0.94) + place(body('cover', 'cover-dark', true), 872, 82, 0.86, 2)],
  calendar: [1280, 720, '', () =>
    place(bent('open', 'editor', false, 6), 60, 54, 1) +
    caption('Edit in place', 'Tap a day to add, tap an event to change it. Swipe for the next month. Every calendar has its own color.', 912, 280, 300)],
}

;(async () => {
  const browser = await chromium.launch()
  const only = process.argv.slice(3)
  for (const [name, [width, height, mood, html]] of Object.entries(pictures)) {
    if (only.length && !only.includes(name)) continue
    const page = await browser.newPage({ viewport: { width, height }, deviceScaleFactor: 1.5 })
    await page.setContent(`<style>${css}body{width:${width}px;height:${height}px}</style><body class="${mood}">${html()}`)
    await page.evaluate(() => Promise.all([document.fonts.ready, ...[...document.images].map((i) => i.decode())]))
    await page.screenshot({ path: path.join(out, `${name}.jpg`), type: 'jpeg', quality: 90 })
    await page.close()
  }
  await browser.close()
})()
