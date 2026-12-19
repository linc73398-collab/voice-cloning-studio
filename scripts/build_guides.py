"""Render the Markdown manuals as standalone HTML files for offline reading."""

import re
from html import escape
from pathlib import Path
from urllib.parse import unquote, urlsplit

from markdown_it import MarkdownIt

ROOT = Path(__file__).resolve().parents[1]
USER = "使用手册.html"
TECH = "技术与许可证.html"
PAGES = {
    USER: [
        ("readme", "导航", "README.md"),
        ("start", "安装与使用", "docs/声音克隆工作台使用教程.md"),
        ("hardware", "配置与算力", "docs/电脑配置与算力选择指南.md"),
        ("cloud", "云算力部署", "docs/云算力部署教程.md"),
        ("customer", "客户定制与交付", "docs/客户专属声音工作台定制与交付教程.md"),
        ("troubleshoot", "常见问题与故障排查", "docs/常见问题与故障排查.md"),
        ("legal", "商业使用与合规", "docs/商业使用授权与合规说明.md"),
        ("skill", "Codex 定制", "SKILL.md"),
        ("verification", "实际验收报告", "docs/实际验收报告.md"),
    ],
    TECH: [
        ("third-party", "第三方许可证", "licenses/第三方声明.md"),
        ("developer", "开发与复现", "developer/技术构成与复现.md"),
    ],
}
DOCUMENTS = {path: (page, anchor) for page, sections in PAGES.items()
             for anchor, _, path in sections}
CSS = """
:root{color-scheme:light;--ink:#172823;--muted:#4c6359;--accent:#08654f;--line:#d8e4dc;
font:16px/1.7 "Microsoft YaHei UI","Segoe UI",sans-serif;background:#f3f7f4;color:var(--ink)}
*{box-sizing:border-box}
body{margin:auto;padding:34px max(20px,4vw);max-width:1240px;display:grid;
grid-template-columns:245px minmax(0,1fr);gap:30px}
nav{position:sticky;top:26px;align-self:start;max-height:calc(100vh - 52px);overflow:auto;
padding:20px;background:#fff;border:1px solid var(--line);border-radius:14px}
nav strong{display:block;margin-bottom:10px}nav a{display:block;padding:5px 0}
main{min-width:0}
section{background:white;border:1px solid var(--line);border-radius:14px;
margin-bottom:22px;padding:22px clamp(16px,4vw,38px);scroll-margin-top:22px}
a{color:var(--accent);text-underline-offset:3px}a:focus-visible{outline:2px solid #08654f}
h1,h2,h3{line-height:1.3}h1,h2{font-size:clamp(23px,4vw,31px);margin-top:.3em}
h3{font-size:19px;margin-top:1.4em}pre{overflow:auto;padding:15px;background:#edf4ef;border-radius:8px}
code{font-family:Consolas,monospace;overflow-wrap:anywhere}
table{display:block;overflow-x:auto;border-collapse:collapse;max-width:100%}
th,td{min-width:115px;text-align:left;padding:7px 10px;border:1px solid var(--line)}
th{background:#edf4ef}li{margin:.24em 0}
@media(max-width:780px){body{display:block;padding:14px}nav{position:static;margin-bottom:14px;max-height:none}}
"""


def render_page(page, sections):
    parser = MarkdownIt("commonmark").enable("table")
    content = []
    for anchor, _, path in sections:
        source = (ROOT / path).read_text(encoding="utf-8-sig")
        if path == "SKILL.md":
            source = re.sub(r"\A---\n.*?\n---\n", "", source, count=1, flags=re.S)
        tokens = parser.parse(source)
        for block in tokens:
            if block.type in ("heading_open", "heading_close"):
                level = int(block.tag[1:])
                block.tag = f"h{min(6, level + (path != 'README.md'))}"
            for token in block.children or ():
                if token.type != "link_open":
                    continue
                original = token.attrGet("href")
                target = urlsplit(original)
                if target.scheme or target.netloc or not target.path:
                    continue
                absolute = (ROOT / path).parent / unquote(target.path)
                try:
                    relative = absolute.resolve().relative_to(ROOT).as_posix()
                except ValueError:
                    continue
                if relative in DOCUMENTS:
                    destination, bookmark = DOCUMENTS[relative]
                    token.attrSet("href", ("" if page == destination else destination) + "#" + bookmark)
        content.append(f'<section id="{anchor}">' + parser.renderer.render(tokens, parser.options, {}) + "</section>")
    title = "声音克隆工作台使用手册" if page == USER else "声音克隆工作台技术与许可证"
    links = "".join(f'<a href="#{anchor}">{escape(label)}</a>' for anchor, label, _ in sections)
    companion = f'<a href="{TECH}">技术与许可证</a>' if page == USER else f'<a href="{USER}">返回使用手册</a>'
    return (
        '<!doctype html>\n<html lang="zh-CN"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<title>{escape(title)}</title><style>{CSS}</style></head><body>'
        f'<nav aria-label="手册目录"><strong>{escape(title)}</strong>{links}{companion}</nav>'
        f"<main>{''.join(content)}</main></body></html>\n"
    )


if __name__ == "__main__":
    for name, chapters in PAGES.items():
        (ROOT / name).write_text(render_page(name, chapters), encoding="utf-8")
