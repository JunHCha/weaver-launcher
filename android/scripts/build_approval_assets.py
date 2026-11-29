"""Build the approved panel CSS and its WOFF2 subset without updating goldens.

Requires uv. Characters outside the approved mockup and panel UI use system fallback.
"""
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEST = ROOT / "android/app/src/main/assets/approvals"
html = (ROOT / "design/mockups/fold-adjusted-v4.html").read_text()
css = re.search(r"<style>(.*?)</style>", html, re.S)[1]
css = re.sub(r"/\* FONTS:BEGIN.*?/\* FONTS:END \*/", "", css, flags=re.S)
text = re.sub(r"/\* FONTS:BEGIN.*?/\* FONTS:END \*/", "", html, flags=re.S)
text += (DEST / "panel.js").read_text()
fonts = DEST / "fonts"
shutil.rmtree(fonts, ignore_errors=True)
fonts.mkdir(parents=True)
with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as chars:
    chars.write("".join(sorted(set(text))))
    chars.flush()
    subprocess.run([
        "uvx", "--from", "fonttools[woff]==4.60.1", "pyftsubset",
        str(ROOT / "android/app/src/main/res/font/ibm_plex_sans_kr_regular.ttf"),
        f"--text-file={chars.name}", "--flavor=woff2", f"--output-file={fonts / 'ibm-plex-sans-kr-subset.woff2'}",
    ], check=True)
font_css = """@font-face{font-family:'IBM Plex Sans KR';font-style:normal;font-weight:400;
src:url('./fonts/ibm-plex-sans-kr-subset.woff2') format('woff2');font-display:swap}
"""
(DEST / "panel.css").write_text(css + font_css + "\nbody{padding:0;background:var(--bg)}\n.ap .t{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}\n")
shutil.copyfile(ROOT / "design/mockups/OFL-IBM-Plex-Sans-KR.txt", DEST / "OFL-IBM-Plex-Sans-KR.txt")
