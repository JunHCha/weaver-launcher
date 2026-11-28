"""Extract approved panel styles; bundle all Korean slices for arbitrary user text.

Run after the locked web install. This does not write or update any golden.
"""
import re
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEST = ROOT / "android/app/src/main/assets/approvals"
DEST.mkdir(parents=True, exist_ok=True)
html = (ROOT / "design/mockups/fold-adjusted-v4.html").read_text()
css = re.search(r"<style>(.*?)</style>", html, re.S)[1]
css = re.sub(r"/\* FONTS:BEGIN.*?/\* FONTS:END \*/", "", css, flags=re.S)
font = ROOT / "web/node_modules/@fontsource/ibm-plex-sans-kr"
font_css = ""
for weight in (400,):
    source = (font / f"{weight}.css").read_text()
    for name in re.findall(r"url\(\./files/(.*?\.woff2)\)", source):
        (DEST / "fonts").mkdir(exist_ok=True)
        shutil.copyfile(font / "files" / name, DEST / "fonts" / name)
    font_css += re.sub(r", url\(\./files/[^)]*\.woff\) format\('woff'\)", "", source).replace("./files/", "./fonts/")
(DEST / "panel.css").write_text(css + font_css + "\nbody{padding:0;background:var(--bg)}\n.ap .t{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}\n")
shutil.copyfile(ROOT / "design/mockups/OFL-IBM-Plex-Sans-KR.txt", DEST / "OFL-IBM-Plex-Sans-KR.txt")
