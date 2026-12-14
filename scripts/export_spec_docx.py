"""把需求模块导出的规格 Markdown 转为供阅读的 Word 文件。"""
from __future__ import annotations

import argparse
from pathlib import Path
import re


def export(source: Path, destination: Path) -> None:
    from docx import Document
    from docx.oxml.ns import qn
    from docx.shared import Pt

    content = source.read_text(encoding="utf-8-sig").split("\n<!-- ideaflow-spec:v1\n", 1)[0]
    document = Document()
    for name in ("Normal", "Title", "Heading 1", "Heading 2"):
        font = document.styles[name].font
        font.name = "Times New Roman"
        document.styles[name].element.get_or_add_rPr().rFonts.set(qn("w:eastAsia"), "宋体")
    document.styles["Normal"].font.size = Pt(12)

    def plain(line):
        return line.replace("**", "").replace("`", "").strip()

    lines = content.splitlines()
    index = 0
    while index < len(lines):
        line = lines[index].strip()
        index += 1
        if not line:
            continue
        if (line.startswith("|") and index < len(lines)
                and re.fullmatch(r"\|[\s:|\-]+\|", lines[index].strip())):
            header = [plain(cell) for cell in line.strip("|").split("|")]
            table = document.add_table(rows=1, cols=len(header))
            table.style = "Light Shading Accent 1"
            for cell, value in zip(table.rows[0].cells, header):
                cell.text = value
            index += 1
            while index < len(lines) and lines[index].strip().startswith("|"):
                values = lines[index].strip().strip("|").split("|")
                cells = table.add_row().cells
                for cell, value in zip(cells, values):
                    cell.text = plain(value)
                index += 1
        elif match := re.fullmatch(r"(#{1,6})\s+(.+)", line):
            document.add_heading(plain(match[2]), level=min(len(match[1]) - 1, 2))
        elif line.startswith("- "):
            document.add_paragraph(plain(line[2:]), style="List Bullet")
        else:
            document.add_paragraph(plain(line.removeprefix(">")))
    document.save(destination)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("markdown", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    if args.output.suffix.lower() != ".docx":
        parser.error("输出路径必须使用 .docx 后缀")
    try:
        export(args.markdown, args.output)
    except ModuleNotFoundError as error:
        if error.name != "docx":
            raise
        parser.error("Word 导出需要可选依赖 python-docx")


if __name__ == "__main__":
    main()
