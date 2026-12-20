"""Gera o PDF a partir do Markdown nesta pasta.

Executar: python docIA/gerar_relatorio.py
Os comentários page iniciam uma secção numa nova página.
Os comentários meta, note e table-width definem a apresentação.
"""

import argparse
from html import escape
from pathlib import Path
import re

import pymupdf


DIRECTORY = Path(__file__).resolve().parent
SOURCE = DIRECTORY / "relatorio_ia.md"
OUTPUT = DIRECTORY / "Relatório_IA_ADInt_Parte2.pdf"
METADATA = {
    "title": "Relatório de utilização de inteligência artificial — ADInt Parte 2",
    "author": "Francisco António Lisboa Guarda; André Filipe Teigas Vaz",
    "subject": "Grupo 10",
}
BOOKMARKS = False
PAGE = pymupdf.Rect(0, 0, 595.28, 841.89)
CONTENT = pymupdf.Rect(42, 42, PAGE.width - 42, PAGE.height - 45)
RULE = (0.82, 0.86, 0.90)

CSS = """
body {font-family:sans-serif;font-size:11pt;line-height:1.35;color:#233344;}
h1 {font-size:23pt;line-height:1.15;color:#17324d;margin:0 0 9pt;}
h2 {font-size:13pt;color:#176b91;margin:11pt 0 4pt;}
p {margin:0 0 7pt;}
.meta {font-size:10pt;color:#526579;}
table {border-collapse:collapse;width:100%;margin:4pt 0 8pt;font-size:10pt;line-height:1.25;}
th {background-color:#e8eff5;color:#17324d;text-align:left;font-weight:bold;}
th,td {padding:3pt 5pt;border-bottom:0.6pt solid #d5dfe6;vertical-align:top;}
code {font-family:monospace;font-size:9.2pt;color:#17324d;}
.note {font-size:9pt;color:#526579;}
strong {color:#17324d;}
"""


def inline(text):
    """Converte negrito, código, links e quebras de linha."""
    pieces = re.split(r"(`[^`]+`|\*\*[^*]+\*\*|\[[^\]]+\]\([^)]+\))", text)
    result = []
    for piece in pieces:
        if piece.startswith("`") and piece.endswith("`"):
            result.append("<code>" + escape(piece[1:-1]).replace("&lt;br&gt;", "<br>") + "</code>")
        elif piece.startswith("**") and piece.endswith("**"):
            result.append("<strong>" + inline(piece[2:-2]) + "</strong>")
        elif match := re.fullmatch(r"\[([^\]]+)\]\(([^)]+)\)", piece):
            result.append(f'<a href="{escape(match[2], quote=True)}">{escape(match[1])}</a>')
        else:
            result.append(escape(piece).replace("&lt;br&gt;", "<br>"))
    return "".join(result)


def render_table(lines, first_width=None):
    rows = []
    for line in lines:
        cells = [cell.strip().replace(r"\|", "|") for cell in re.split(r"(?<!\\)\|", line.strip().strip("|"))]
        if not all(re.fullmatch(r":?-+:?", cell) for cell in cells):
            rows.append(cells)
    widths = [first_width, 100 - first_width] if first_width is not None else []
    result = ["<table>"]
    for index, row in enumerate(rows):
        tag = "th" if index == 0 else "td"
        result.append("<tr>")
        for column, cell in enumerate(row):
            attributes = ""
            if len(widths) == len(row):
                attributes = f' width="{widths[column]}%" style="width:{widths[column]}%"'
            result.append(f"<{tag}{attributes}>{inline(cell)}</{tag}>")
        result.append("</tr>")
    result.append("</table>")
    return "".join(result)


def render_markdown(source):
    output = []
    for block in re.split(r"\n\s*\n", source.strip()):
        lines = block.splitlines()
        style = ""
        width = None
        if lines[0] in ("<!-- meta -->", "<!-- note -->"):
            style = f' class="{lines.pop(0).split()[1]}"'
        elif match := re.fullmatch(r"<!-- table-width: (\d+) -->", lines[0]):
            width = int(match[1])
            lines.pop(0)
        if not lines:
            continue
        if lines[0].startswith("|"):
            output.append(render_table(lines, width))
        elif match := re.fullmatch(r"(#{1,6})\s+(.+)", lines[0]):
            level = len(match[1])
            output.append(f"<h{level}>{inline(match[2])}</h{level}>")
            if len(lines) > 1:
                output.append("<p>" + inline(" ".join(lines[1:])) + "</p>")
        elif all(line.startswith("- ") for line in lines):
            output.append("<ul>" + "".join(f"<li>{inline(line[2:])}</li>" for line in lines) + "</ul>")
        elif lines[0].startswith("```") and lines[-1].startswith("```"):
            output.append("<pre><code>" + escape("\n".join(lines[1:-1])) + "</code></pre>")
        elif not lines[0].startswith("<!--"):
            output.append(f"<p{style}>{inline(' '.join(lines))}</p>")
    return "\n".join(output)


def sections(source):
    parts = re.split(r"^<!-- page: (.+?) -->\s*$", source, flags=re.MULTILINE)
    if parts[0].strip():
        yield METADATA["title"], parts[0]
    for index in range(1, len(parts), 2):
        yield parts[index], parts[index + 1]


def draw_rules(page):
    page.draw_line((42, 30), (PAGE.width - 42, 30), color=RULE, width=0.7)
    page.draw_line((42, PAGE.height - 36), (PAGE.width - 42, PAGE.height - 36),
                   color=RULE, width=0.7)


def main(source=SOURCE, output=OUTPUT):
    toc = []
    with pymupdf.open() as document:
        for title, content in sections(source.read_text(encoding="utf-8-sig")):
            body = render_markdown(content)
            toc.append([1, title, len(document) + 1])
            page = document.new_page(width=PAGE.width, height=PAGE.height)
            spare, _ = page.insert_htmlbox(CONTENT, body, css=CSS, scale_low=0.75)
            if spare >= 0:
                continue
            # Uma secção mais extensa pode ocupar várias páginas.
            document.delete_page(-1)
            story = pymupdf.Story(html=body, user_css=CSS)
            with story.write_with_links(lambda number, filled: (PAGE, CONTENT, None)) as extra:
                document.insert_pdf(extra)
        for page in document:
            draw_rules(page)
        document.set_metadata(METADATA)
        if BOOKMARKS:
            document.set_toc(toc)
        document.save(output, garbage=4, deflate=True)
    print(f"PDF gerado: {output}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=SOURCE)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    main(args.source, args.output)
