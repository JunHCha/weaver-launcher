#!/usr/bin/env python3
"""Inject tokens and a subset of IBM Plex Sans KR (SIL OFL 1.1) into fold-adjusted-v4.html.

Run after `pnpm --dir web install`: python3 design/mockups/embed_assets.py
Only the unicode-range slices that contain characters used by the page are embedded,
so the HTML opens on its own with no network access.
"""
import base64
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HTML = ROOT / "design/mockups/fold-adjusted-v4.html"
FONT = ROOT / "web/node_modules/@fontsource/ibm-plex-sans-kr"
WEIGHTS = (400, 500, 600, 700)


def ranges(spec):
    out = []
    for part in spec.split(","):
        part = part.strip().removeprefix("U+")
        lo, _, hi = part.partition("-")
        out.append((int(lo, 16), int(hi or lo, 16)))
    return out


def inject(text, name, body):
    pattern = re.compile(rf"(/\* {name}:BEGIN[^\n]*\*/\n).*?(/\* {name}:END \*/)", re.S)
    return pattern.sub(lambda m: m.group(1) + body + m.group(2), text)


text = HTML.read_text()
tokens = (ROOT / "web/src/styles/tokens.css").read_text()
text = inject(text, "TOKENS", tokens.replace("/* Generated", "/* Copied from web/src/styles/tokens.css. Generated") + "\n")
used = {ord(c) for c in text if ord(c) > 0x7F or c.isalnum() or c in " .,:;/-+%()[]·"}
faces = []
for weight in WEIGHTS:
    css = (FONT / "index.css").read_text()
    for block in re.findall(r"@font-face\s*\{.*?\}", css, re.S):
        if f"font-weight: {weight};" not in block:
            continue
        spec = re.search(r"unicode-range:\s*([^;]+);", block).group(1)
        if not any(lo <= cp <= hi for cp in used for lo, hi in ranges(spec)):
            continue
        name = re.search(r"url\(\./files/([^)]+\.woff2)\)", block).group(1)
        data = base64.b64encode((FONT / "files" / name).read_bytes()).decode()
        faces.append(
            "@font-face{font-family:'IBM Plex Sans KR';font-style:normal;font-display:swap;"
            f"font-weight:{weight};src:url(data:font/woff2;base64,{data}) format('woff2');"
            f"unicode-range:{spec}}}\n")
notice = ("/* IBM Plex Sans KR subset, Copyright 2018 IBM Corp., SIL Open Font License 1.1, "
          "full text: design/mockups/OFL-IBM-Plex-Sans-KR.txt */\n")
text = inject(text, "FONTS", notice + "".join(faces))
HTML.write_text(text)
print(f"embedded {len(faces)} font slices, {HTML.stat().st_size // 1024} KiB")
