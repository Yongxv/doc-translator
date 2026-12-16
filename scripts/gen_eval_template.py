"""
翻译模型评测打分模板 — 批量生成工具

用法:
  # 生成空白模板（1份）
  python gen_eval_template.py

  # 按姓名批量生成（每人一份，文件名自动带姓名）
  python gen_eval_template.py 张三 李四 王五

  # 按姓名文件批量生成（每行一个姓名）
  python gen_eval_template.py --file names.txt
"""
import sys
import argparse
from pathlib import Path
from datetime import datetime

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT / ".venv" / "Lib" / "site-packages"))

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side, Protection
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

# ── 评测维度定义 ──
DIMENSIONS = [
    ("准确性", "译文是否忠实原文，有无错译、漏译、多译（5=完全忠实，1=严重失实）"),
    ("术语准确性", "专业术语翻译是否准确、与行业惯例一致（5=全部准确，1=大量错误）"),
    ("流畅性", "译文是否通顺自然，符合中文表达习惯（5=非常通顺，1=晦涩难读）"),
    ("阅读便利性", "语句结构清晰、易于理解、排版易读（5=极易理解，1=难以理解）"),
    ("格式保留", "原文档排版、表格、段落等格式是否保留（5=完全保留，1=严重错乱）"),
]

# ── 待评文件清单（从 翻译结果对比 目录结构提取）──
FILES = [
    ("英语", "sample_en", "PDF"),
    ("英语", "sample_sow", "XLSX"),
    ("英语", "sample_en", "DOCX"),
    ("英语", "sample_feedback", "PPTX"),
    ("德语", "sample_de", "PDF"),
    ("日语", "sample_ja", "PDF"),
]

MODELS = ["GPT-120B", "Qwen 3.5-35B"]
DATA_START_ROW = 4  # 评分记录数据起始行
DATA_END_ROW = DATA_START_ROW + len(FILES) * len(MODELS) - 1  # 13

# ── 样式 ──
THIN = Side(border_style="thin", color="999999")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
HEADER_FILL = PatternFill("solid", fgColor="2E75B6")
HEADER_FONT = Font(name="微软雅黑", size=11, bold=True, color="FFFFFF")
LANG_FILL = PatternFill("solid", fgColor="DDEBF7")
LANG_FONT = Font(name="微软雅黑", size=11, bold=True, color="1F4E79")
CELL_FONT = Font(name="微软雅黑", size=10)
TITLE_FONT = Font(name="微软雅黑", size=16, bold=True, color="1F4E79")
SUB_FONT = Font(name="微软雅黑", size=11, color="666666")
SCORE_FILL = PatternFill("solid", fgColor="FFFFFF")  # 可编辑：白色
LOCKED_FILL = PatternFill("solid", fgColor="F2F2F2")  # 锁定：浅灰
FORMULA_FILL = PatternFill("solid", fgColor="FFF2CC")  # 公式：浅黄
WRAP_CENTER = Alignment(horizontal="center", vertical="center", wrap_text=True)
WRAP_LEFT = Alignment(horizontal="left", vertical="center", wrap_text=True)

UNLOCKED = Protection(locked=False, hidden=False)
LOCKED = Protection(locked=True, hidden=False)


def build_instructions(ws, tester_name=""):
    """说明页"""
    ws.column_dimensions["A"].width = 3
    ws.column_dimensions["B"].width = 100

    ws["B2"] = "翻译模型评测打分说明"
    ws["B2"].font = TITLE_FONT
    ws["B2"].alignment = WRAP_LEFT

    today = datetime.now().strftime("%Y-%m-%d")
    ws["B4"] = f"评测人：{tester_name if tester_name else '__________'}    日期：{today}"
    ws["B4"].font = Font(name="微软雅黑", size=12, bold=True, color="C00000")

    ws["B6"] = "一、评测对象"
    ws["B6"].font = Font(name="微软雅黑", size=12, bold=True, color="1F4E79")
    lines_obj = [
        "  • 本地模型 1：GPT-120B",
        "  • 本地模型 2：Qwen 3.5-35B",
        "  • 语言：英语、德语、日语",
        "  • 文件格式：PDF、DOCX、XLSX",
    ]
    for i, line in enumerate(lines_obj):
        ws.cell(row=7 + i, column=2, value=line).font = CELL_FONT

    ws["B12"] = "二、评分维度与标准（1~5 分制）"
    ws["B12"].font = Font(name="微软雅黑", size=12, bold=True, color="1F4E79")
    for i, (name, desc) in enumerate(DIMENSIONS):
        r = 13 + i
        ws.cell(row=r, column=2, value=f"  {i+1}. {name}：{desc}").font = CELL_FONT
        ws.cell(row=r, column=2).alignment = WRAP_LEFT

    start = 13 + len(DIMENSIONS) + 1
    ws.cell(row=start, column=2, value="三、评分参考").font = Font(
        name="微软雅黑", size=12, bold=True, color="1F4E79"
    )
    ref_lines = [
        "  5 分 = 优秀：无需修改，可直接使用",
        "  4 分 = 良好：有微小瑕疵，稍加修改即可",
        "  3 分 = 合格：有明显问题，但可以理解大意",
        "  2 分 = 较差：多处错误，需要大量修改",
        "  1 分 = 极差：无法使用",
    ]
    for i, line in enumerate(ref_lines):
        ws.cell(row=start + 1 + i, column=2, value=line).font = CELL_FONT

    start2 = start + len(ref_lines) + 2
    ws.cell(row=start2, column=2, value="四、操作说明").font = Font(
        name="微软雅黑", size=12, bold=True, color="1F4E79"
    )
    ops = [
        "  1. 打开「评分记录」工作表（蓝色表头已锁定，仅分数/备注/推荐列可编辑）",
        "  2. 在「翻译结果对比」文件夹中找到对应的原始文件和两个模型的译文",
        "  3. 对照原文与译文逐段阅读，在 E~I 列打分（1~5 整数）",
        "  4. 「综合得分」列自动计算，无需手动填写",
        "  5. 在「具体问题与备注」列简要描述问题（如：第3段术语翻译错误）",
        "  6. 在「是否推荐」列选择推荐/不推荐/待定",
        "  7. 全部完成后保存文件，交回给技术负责人",
    ]
    for i, line in enumerate(ops):
        ws.cell(row=start2 + 1 + i, column=2, value=line).font = CELL_FONT
        ws.cell(row=start2 + 1 + i, column=2).alignment = WRAP_LEFT

    ws.sheet_view.showGridLines = False
    ws.protection.sheet = False  # 说明页不保护


def build_summary(ws):
    """汇总对比页 — 含总体对比 + 各模型×各语言细分"""
    ws.sheet_view.showGridLines = False
    LANGS = ["英语", "德语", "日语"]

    # ════════════ 第一部分：总体对比 ════════════
    ws["B2"] = "模型综合评分汇总"
    ws["B2"].font = TITLE_FONT
    ws["B2"].alignment = WRAP_LEFT
    ws["B4"] = "（各维度均分，自动从「评分记录」页汇总，填写分数后即时更新）"
    ws["B4"].font = SUB_FONT

    headers = ["模型", "准确性", "术语准确性", "流畅性", "阅读便利性", "格式保留", "总均分"]
    for col, h in enumerate(headers):
        c = ws.cell(row=6, column=2 + col, value=h)
        c.font = HEADER_FONT
        c.fill = HEADER_FILL
        c.alignment = WRAP_CENTER
        c.border = BORDER
    ws.row_dimensions[6].height = 30

    for row_idx, model in enumerate(MODELS):
        r = 7 + row_idx
        ws.cell(row=r, column=2, value=model).font = LANG_FONT
        ws.cell(row=r, column=2).fill = LANG_FILL
        ws.cell(row=r, column=2).border = BORDER
        for col_idx in range(5):
            col_letter = get_column_letter(4 + col_idx)
            formula = f'=IFERROR(ROUND(AVERAGEIF(评分记录!D:D,"{model}",评分记录!{col_letter}:{col_letter}),2),"")'
            c = ws.cell(row=r, column=3 + col_idx, value=formula)
            c.font = CELL_FONT
            c.alignment = WRAP_CENTER
            c.border = BORDER
        avg_formula = f'=IFERROR(ROUND(AVERAGE(C{r}:G{r}),2),"")'
        c = ws.cell(row=r, column=8, value=avg_formula)
        c.font = Font(name="微软雅黑", size=11, bold=True, color="C00000")
        c.alignment = WRAP_CENTER
        c.border = BORDER
        c.fill = FORMULA_FILL
        ws.row_dimensions[r].height = 28

    # ════════════ 第二部分：各模型 × 各语言细分 ════════════
    sub_start = 11
    ws.cell(row=sub_start, column=2, value="各模型 × 各语言 细分对比").font = TITLE_FONT
    ws.cell(row=sub_start, column=2).alignment = WRAP_LEFT

    ws.cell(row=sub_start + 1, column=2, value="（按语言分组，展示每个模型在各语言下的总均分）").font = SUB_FONT

    sub_headers = ["语言", "模型", "准确性", "术语准确性", "流畅性", "阅读便利性", "格式保留", "总均分"]
    sub_header_row = sub_start + 3
    for col, h in enumerate(sub_headers):
        c = ws.cell(row=sub_header_row, column=2 + col, value=h)
        c.font = HEADER_FONT
        c.fill = HEADER_FILL
        c.alignment = WRAP_CENTER
        c.border = BORDER
    ws.row_dimensions[sub_header_row].height = 30

    # 评分记录中：B列=语言，D列=模型，E~I=5个维度
    data_row = sub_header_row + 1
    for lang_idx, lang in enumerate(LANGS):
        lang_start = data_row
        for model in MODELS:
            # 语言列（仅每组首行显示，后合并）
            if model == MODELS[0]:
                c = ws.cell(row=data_row, column=2, value=lang)
                c.font = LANG_FONT
                c.fill = LANG_FILL
                c.alignment = WRAP_CENTER
                c.border = BORDER

            # 模型列
            c = ws.cell(row=data_row, column=3, value=model)
            c.font = CELL_FONT
            c.alignment = WRAP_CENTER
            c.border = BORDER

            # 5个维度均分：AVERAGEIFS(评分记录!E:E, 评分记录!B:B, "英语", 评分记录!D:D, "GPT-120B")
            for col_idx in range(5):
                col_letter = get_column_letter(5 + col_idx)  # E~I
                formula = (
                    f'=IFERROR(ROUND(AVERAGEIFS(评分记录!{col_letter}:{col_letter},'
                    f'评分记录!B:B,"{lang}",评分记录!D:D,"{model}"),2),"")'
                )
                c = ws.cell(row=data_row, column=4 + col_idx, value=formula)
                c.font = CELL_FONT
                c.alignment = WRAP_CENTER
                c.border = BORDER

            # 总均分 = AVERAGE(D:G of this row)
            total_col = get_column_letter(4 + 5)  # I列 = 第9列
            avg_formula = f'=IFERROR(ROUND(AVERAGE(D{data_row}:H{data_row}),2),"")'
            c = ws.cell(row=data_row, column=9, value=avg_formula)
            c.font = Font(name="微软雅黑", size=10, bold=True, color="C00000")
            c.fill = FORMULA_FILL
            c.alignment = WRAP_CENTER
            c.border = BORDER

            ws.row_dimensions[data_row].height = 26
            data_row += 1

        # 合并语言单元格
        if data_row - 1 > lang_start:
            ws.merge_cells(start_row=lang_start, start_column=2, end_row=data_row - 1, end_column=2)

    # ════════════ 第三部分：语言×模型交叉矩阵 ════════════
    matrix_start = data_row + 2
    ws.cell(row=matrix_start, column=2, value="语言 × 模型 交叉对比矩阵（总均分）").font = TITLE_FONT
    ws.cell(row=matrix_start, column=2).alignment = WRAP_LEFT

    matrix_header_row = matrix_start + 2
    c = ws.cell(row=matrix_header_row, column=2, value="语言 \\ 模型")
    c.font = HEADER_FONT; c.fill = HEADER_FILL; c.alignment = WRAP_CENTER; c.border = BORDER
    for col_idx, model in enumerate(MODELS):
        c = ws.cell(row=matrix_header_row, column=3 + col_idx, value=model)
        c.font = HEADER_FONT; c.fill = HEADER_FILL; c.alignment = WRAP_CENTER; c.border = BORDER
    c = ws.cell(row=matrix_header_row, column=3 + len(MODELS), value="差值")
    c.font = HEADER_FONT; c.fill = HEADER_FILL; c.alignment = WRAP_CENTER; c.border = BORDER
    c = ws.cell(row=matrix_header_row, column=4 + len(MODELS), value="推荐模型")
    c.font = HEADER_FONT; c.fill = HEADER_FILL; c.alignment = WRAP_CENTER; c.border = BORDER
    ws.row_dimensions[matrix_header_row].height = 30

    for lang_idx, lang in enumerate(LANGS):
        r = matrix_header_row + 1 + lang_idx
        c = ws.cell(row=r, column=2, value=lang)
        c.font = LANG_FONT; c.fill = LANG_FILL; c.alignment = WRAP_CENTER; c.border = BORDER

        # 每个模型的总均分公式（SUMIFS/COUNTIFS 组合计算5个维度总和的平均）
        avg_cols = []
        for col_idx, model in enumerate(MODELS):
            col_letter = get_column_letter(3 + col_idx)
            formula = (
                f'=IFERROR(ROUND('
                f'(SUMIFS(评分记录!E:E,评分记录!B:B,"{lang}",评分记录!D:D,"{model}")'
                f'+SUMIFS(评分记录!F:F,评分记录!B:B,"{lang}",评分记录!D:D,"{model}")'
                f'+SUMIFS(评分记录!G:G,评分记录!B:B,"{lang}",评分记录!D:D,"{model}")'
                f'+SUMIFS(评分记录!H:H,评分记录!B:B,"{lang}",评分记录!D:D,"{model}")'
                f'+SUMIFS(评分记录!I:I,评分记录!B:B,"{lang}",评分记录!D:D,"{model}"))'
                f'/(5*COUNTIFS(评分记录!B:B,"{lang}",评分记录!D:D,"{model}")),2),"")'
            )
            c = ws.cell(row=r, column=3 + col_idx, value=formula)
            c.font = CELL_FONT; c.alignment = WRAP_CENTER; c.border = BORDER
            avg_cols.append(get_column_letter(3 + col_idx))

        # 差值
        first_col = avg_cols[0]
        last_col = avg_cols[-1]
        diff_formula = f'=IFERROR(ROUND(MAX({first_col}{r}:{last_col}{r})-MIN({first_col}{r}:{last_col}{r}),2),"")'
        c = ws.cell(row=r, column=3 + len(MODELS), value=diff_formula)
        c.font = Font(name="微软雅黑", size=10, bold=True, color="C00000")
        c.fill = FORMULA_FILL; c.alignment = WRAP_CENTER; c.border = BORDER

        # 推荐模型
        rec_formula = f'=IFERROR(IF({first_col}{r}>{last_col}{r},"{MODELS[0]}",IF({last_col}{r}>{first_col}{r},"{MODELS[1]}","持平")),"")'
        c = ws.cell(row=r, column=4 + len(MODELS), value=rec_formula)
        c.font = Font(name="微软雅黑", size=10, bold=True, color="008000")
        c.alignment = WRAP_CENTER; c.border = BORDER

        ws.row_dimensions[r].height = 28

    # 列宽
    widths = [2, 18, 16, 12, 14, 10, 14, 12, 12]
    for i, w in enumerate(widths):
        ws.column_dimensions[get_column_letter(1 + i)].width = w

    ws.protection.sheet = False  # 汇总页不保护


def build_scoring(ws, tester_name=""):
    """主评分记录页"""
    ws.sheet_view.showGridLines = False
    ws["A1"] = "翻译模型评测 — 评分记录表"
    ws["A1"].font = TITLE_FONT
    ws.merge_cells("A1:L1")
    ws["A1"].alignment = WRAP_LEFT

    today = datetime.now().strftime("%Y-%m-%d")
    info_text = f"评测人：{tester_name if tester_name else '__________'}    日期：{today}    共 {len(FILES)} 文件 × {len(MODELS)} 模型 = {len(FILES)*len(MODELS)} 条"
    ws["A2"] = info_text
    ws["A2"].font = SUB_FONT
    ws.merge_cells("A2:L2")

    # 表头（第3行）
    headers = [
        "序号", "语言", "文件名称", "模型",
        "准确性", "术语准确性", "流畅性", "阅读便利性", "格式保留",
        "综合得分", "具体问题与备注", "是否推荐"
    ]
    for col, h in enumerate(headers):
        c = ws.cell(row=3, column=1 + col, value=h)
        c.font = HEADER_FONT
        c.fill = HEADER_FILL
        c.alignment = WRAP_CENTER
        c.border = BORDER
    ws.row_dimensions[3].height = 32

    # 数据行
    row = DATA_START_ROW
    seq = 1
    score_dv = DataValidation(
        type="whole", operator="between",
        formula1="1", formula2="5", allow_blank=True,
        error="请输入 1~5 的整数", errorTitle="无效分数",
        prompt="输入 1~5 分", promptTitle="打分",
    )
    rec_dv = DataValidation(
        type="list", formula1='"推荐,不推荐,待定"', allow_blank=True,
    )

    for lang, fname, fmt in FILES:
        for model in MODELS:
            # A: 序号（锁定）
            c = ws.cell(row=row, column=1, value=seq)
            c.font = CELL_FONT; c.alignment = WRAP_CENTER; c.border = BORDER
            c.fill = LOCKED_FILL; c.protection = LOCKED

            # B: 语言（锁定）
            c = ws.cell(row=row, column=2, value=lang)
            c.font = LANG_FONT; c.fill = LANG_FILL; c.alignment = WRAP_CENTER; c.border = BORDER
            c.protection = LOCKED

            # C: 文件名称（锁定）
            c = ws.cell(row=row, column=3, value=f"{fname} ({fmt})")
            c.font = CELL_FONT; c.alignment = WRAP_LEFT; c.border = BORDER
            c.fill = LOCKED_FILL; c.protection = LOCKED

            # D: 模型（锁定）
            c = ws.cell(row=row, column=4, value=model)
            c.font = CELL_FONT; c.alignment = WRAP_CENTER; c.border = BORDER
            c.fill = LOCKED_FILL; c.protection = LOCKED

            # E~I: 五个评分维度（可编辑）
            for col in range(5, 10):
                c = ws.cell(row=row, column=col)
                c.font = CELL_FONT; c.alignment = WRAP_CENTER; c.border = BORDER
                c.fill = SCORE_FILL; c.protection = UNLOCKED
                score_dv.add(c)

            # J: 综合得分（公式，锁定）
            j_formula = f'=IFERROR(ROUND(AVERAGE(E{row}:I{row}),2),"")'
            c = ws.cell(row=row, column=10, value=j_formula)
            c.font = Font(name="微软雅黑", size=10, bold=True, color="C00000")
            c.fill = FORMULA_FILL; c.alignment = WRAP_CENTER; c.border = BORDER
            c.protection = LOCKED

            # K: 备注（可编辑）
            c = ws.cell(row=row, column=11, value="")
            c.font = CELL_FONT; c.alignment = WRAP_LEFT; c.border = BORDER
            c.fill = SCORE_FILL; c.protection = UNLOCKED

            # L: 是否推荐（可编辑，下拉）
            c = ws.cell(row=row, column=12, value="")
            c.font = CELL_FONT; c.alignment = WRAP_CENTER; c.border = BORDER
            c.fill = SCORE_FILL; c.protection = UNLOCKED
            rec_dv.add(c)

            ws.row_dimensions[row].height = 38
            row += 1
            seq += 1

    ws.add_data_validation(score_dv)
    ws.add_data_validation(rec_dv)

    # 列宽
    widths = [6, 8, 42, 16, 10, 12, 10, 12, 10, 12, 40, 10]
    for i, w in enumerate(widths):
        ws.column_dimensions[get_column_letter(1 + i)].width = w

    # 冻结表头
    ws.freeze_panes = "A4"

    # 工作表保护：仅允许编辑未锁定单元格
    ws.protection.sheet = True
    ws.protection.password = "评测模板密码"
    ws.protection.allow_format_columns = True
    ws.protection.allow_format_rows = True


def generate_one(tester_name="", output_dir=None):
    """生成一份评测文件"""
    wb = Workbook()

    ws1 = wb.active
    ws1.title = "说明"
    build_instructions(ws1, tester_name)

    ws2 = wb.create_sheet("评分记录")
    build_scoring(ws2, tester_name)

    ws3 = wb.create_sheet("汇总对比")
    build_summary(ws3)

    if output_dir:
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
    else:
        output_dir = PROJECT_ROOT

    if tester_name:
        filename = f"翻译评测_{tester_name}.xlsx"
    else:
        filename = "翻译模型评测打分模板.xlsx"

    out = output_dir / filename
    wb.save(out)
    return out


def main():
    parser = argparse.ArgumentParser(description="翻译模型评测打分模板批量生成")
    parser.add_argument("names", nargs="*", help="评测人姓名列表（空格分隔）")
    parser.add_argument("--file", "-f", help="从文本文件读取姓名（每行一个）")
    parser.add_argument("--outdir", "-o", default="评测包", help="输出目录（默认：评测包/）")
    args = parser.parse_args()

    # 收集姓名
    names = list(args.names)
    if args.file:
        p = Path(args.file)
        if p.exists():
            names += [line.strip() for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]

    outdir = PROJECT_ROOT / args.outdir

    if not names:
        # 无姓名：生成一份空白模板
        out = generate_one("", PROJECT_ROOT)
        print(f"✅ 空白模板: {out}")
        print(f"   提示: 如需批量生成，运行 python gen_eval_template.py 张三 李四 王五")
        return

    # 批量生成
    print(f"📦 共 {len(names)} 位评测人，输出到: {outdir}/")
    for name in names:
        out = generate_one(name, outdir)
        print(f"  ✅ {name}: {out.name}")
    print(f"\n📋 下一步: 将 {outdir}/ 中的文件分发给对应评测人")
    print(f"   回收后运行: python merge_eval_results.py {outdir}/")


if __name__ == "__main__":
    main()
