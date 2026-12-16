"""
翻译模型评测结果 — 合并汇总工具

用法:
  python merge_eval_results.py 评测包/
  python merge_eval_results.py 评测包/ -o 汇总报告.xlsx
"""
import sys
import argparse
from pathlib import Path
from datetime import datetime

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT / ".venv" / "Lib" / "site-packages"))

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter
from openpyxl.chart import BarChart, Reference
from openpyxl.chart.label import DataLabelList

# ── 常量 ──
DIMENSIONS = ["准确性", "术语准确性", "流畅性", "阅读便利性", "格式保留"]
MODELS = ["GPT-120B", "Qwen 3.5-35B"]
DATA_START = 4
DATA_END = DATA_START + 6 * 2 - 1  # 6文件 × 2模型 = 12条，末行=15

# ── 样式 ──
THIN = Side(border_style="thin", color="999999")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
HEADER_FILL = PatternFill("solid", fgColor="2E75B6")
HEADER_FONT = Font(name="微软雅黑", size=11, bold=True, color="FFFFFF")
TITLE_FONT = Font(name="微软雅黑", size=16, bold=True, color="1F4E79")
SUB_FONT = Font(name="微软雅黑", size=11, color="666666")
LANG_FILL = PatternFill("solid", fgColor="DDEBF7")
LANG_FONT = Font(name="微软雅黑", size=11, bold=True, color="1F4E79")
CELL_FONT = Font(name="微软雅黑", size=10)
HIGHLIGHT_FILL = PatternFill("solid", fgColor="FFF2CC")
BEST_FONT = Font(name="微软雅黑", size=11, bold=True, color="008000")
WRAP_CENTER = Alignment(horizontal="center", vertical="center", wrap_text=True)
WRAP_LEFT = Alignment(horizontal="left", vertical="center", wrap_text=True)

# 文件清单（与模板一致）
FILES = [
    ("英语", "sample_en", "PDF"),
    ("英语", "sample_sow", "XLSX"),
    ("英语", "sample_en", "DOCX"),
    ("英语", "sample_feedback", "PPTX"),
    ("德语", "sample_de", "PDF"),
    ("日语", "sample_ja", "PDF"),
]


def extract_evaluator_name(wb):
    """从工作簿的说明页提取评测人姓名"""
    ws = wb["说明"]
    text = ws["B4"].value or ""
    # 格式: "评测人：张三    日期：..."
    if "评测人：" in text:
        part = text.split("评测人：")[1]
        name = part.split("    ")[0].split("  ")[0].strip()
        if name and name != "__________":
            return name
    # 从评分记录页 A2 提取
    ws2 = wb["评分记录"]
    text2 = ws2["A2"].value or ""
    if "评测人：" in text2:
        part = text2.split("评测人：")[1]
        name = part.split("    ")[0].split("  ")[0].strip()
        if name and name != "__________":
            return name
    return "未知"


def extract_scores(wb):
    """从评分记录页提取所有评分数据
    返回: list of dict {语言, 文件, 模型, 5个维度分, 综合分, 备注, 推荐}
    """
    ws = wb["评分记录"]
    results = []
    for row in range(DATA_START, DATA_END + 1):
        record = {
            "语言": ws.cell(row=row, column=2).value,
            "文件": ws.cell(row=row, column=3).value,
            "模型": ws.cell(row=row, column=4).value,
            "准确性": ws.cell(row=row, column=5).value,
            "术语准确性": ws.cell(row=row, column=6).value,
            "流畅性": ws.cell(row=row, column=7).value,
            "阅读便利性": ws.cell(row=row, column=8).value,
            "格式保留": ws.cell(row=row, column=9).value,
            "综合得分": ws.cell(row=row, column=10).value,
            "备注": ws.cell(row=row, column=11).value,
            "推荐": ws.cell(row=row, column=12).value,
        }
        results.append(record)
    return results


def build_all_scores_sheet(wb, all_data):
    """全部评分明细页"""
    ws = wb.active
    ws.title = "全部评分"
    ws.sheet_view.showGridLines = False

    ws["A1"] = "翻译模型评测 — 全部评分汇总"
    ws["A1"].font = TITLE_FONT
    ws.merge_cells("A1:N1")
    ws["A1"].alignment = WRAP_LEFT

    ws["A2"] = f"评测人数：{len(all_data)}    生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M')}"
    ws["A2"].font = SUB_FONT
    ws.merge_cells("A2:N2")

    headers = [
        "序号", "评测人", "语言", "文件名称", "模型",
        "准确性", "术语准确性", "流畅性", "阅读便利性", "格式保留",
        "综合得分", "具体问题与备注", "是否推荐", "有效评分数"
    ]
    for col, h in enumerate(headers):
        c = ws.cell(row=4, column=1 + col, value=h)
        c.font = HEADER_FONT; c.fill = HEADER_FILL
        c.alignment = WRAP_CENTER; c.border = BORDER
    ws.row_dimensions[4].height = 32

    row = 5
    seq = 1
    for evaluator, scores in all_data:
        for s in scores:
            ws.cell(row=row, column=1, value=seq).font = CELL_FONT
            ws.cell(row=row, column=2, value=evaluator).font = CELL_FONT
            ws.cell(row=row, column=3, value=s["语言"]).font = CELL_FONT
            ws.cell(row=row, column=4, value=s["文件"]).font = CELL_FONT
            ws.cell(row=row, column=5, value=s["模型"]).font = CELL_FONT

            dims = ["准确性", "术语准确性", "流畅性", "阅读便利性", "格式保留"]
            valid_count = 0
            for i, dim in enumerate(dims):
                val = s[dim]
                c = ws.cell(row=row, column=6 + i, value=val)
                c.font = CELL_FONT; c.alignment = WRAP_CENTER; c.border = BORDER
                if val is not None:
                    valid_count += 1

            # 综合得分
            if valid_count > 0:
                avg = round(sum(s[d] for d in dims if s[d] is not None) / valid_count, 2)
            else:
                avg = ""
            c = ws.cell(row=row, column=11, value=avg)
            c.font = Font(name="微软雅黑", size=10, bold=True, color="C00000")
            c.fill = HIGHLIGHT_FILL; c.alignment = WRAP_CENTER; c.border = BORDER

            # 备注 + 推荐
            c = ws.cell(row=row, column=12, value=s["备注"])
            c.font = CELL_FONT; c.alignment = WRAP_LEFT; c.border = BORDER
            c = ws.cell(row=row, column=13, value=s["推荐"])
            c.font = CELL_FONT; c.alignment = WRAP_CENTER; c.border = BORDER

            # 有效评分数
            c = ws.cell(row=row, column=14, value=valid_count)
            c.font = CELL_FONT; c.alignment = WRAP_CENTER; c.border = BORDER

            for col in range(1, 15):
                cell = ws.cell(row=row, column=col)
                cell.border = BORDER
                if col <= 5:
                    cell.alignment = WRAP_CENTER

            ws.row_dimensions[row].height = 30
            row += 1
            seq += 1

    widths = [6, 12, 8, 42, 16, 10, 12, 10, 12, 10, 12, 40, 10, 10]
    for i, w in enumerate(widths):
        ws.column_dimensions[get_column_letter(1 + i)].width = w

    ws.freeze_panes = "A5"
    ws.auto_filter.ref = f"A4:N{row-1}"


def build_model_comparison(wb, all_data):
    """模型对比汇总页 — 含总体对比 + 各模型×各语言细分"""
    ws = wb.create_sheet("模型对比")
    ws.sheet_view.showGridLines = False

    LANGS = ["英语", "德语", "日语"]

    # ════════════ 第一部分：总体对比 ════════════
    ws["A1"] = "模型综合对比"
    ws["A1"].font = TITLE_FONT
    ws.merge_cells("A1:I1")
    ws["A1"].alignment = WRAP_LEFT

    ws["A2"] = f"评测人数：{len(all_data)}    满分：5.00"
    ws["A2"].font = SUB_FONT
    ws.merge_cells("A2:I2")

    headers = ["模型"] + DIMENSIONS + ["总均分", "推荐率", "参评人数"]
    for col, h in enumerate(headers):
        c = ws.cell(row=4, column=1 + col, value=h)
        c.font = HEADER_FONT; c.fill = HEADER_FILL
        c.alignment = WRAP_CENTER; c.border = BORDER
    ws.row_dimensions[4].height = 32

    for row_idx, model in enumerate(MODELS):
        r = 5 + row_idx
        ws.cell(row=r, column=1, value=model).font = LANG_FONT
        ws.cell(row=r, column=1).fill = LANG_FILL

        model_scores = {d: [] for d in DIMENSIONS}
        recommend_count = 0
        total_count = 0
        evaluator_set = set()

        for evaluator, scores in all_data:
            for s in scores:
                if s["模型"] == model:
                    evaluator_set.add(evaluator)
                    total_count += 1
                    if s["推荐"] == "推荐":
                        recommend_count += 1
                    for dim in DIMENSIONS:
                        if s[dim] is not None:
                            model_scores[dim].append(s[dim])

        for col_idx, dim in enumerate(DIMENSIONS):
            vals = model_scores[dim]
            avg = round(sum(vals) / len(vals), 2) if vals else ""
            c = ws.cell(row=r, column=2 + col_idx, value=avg)
            c.font = CELL_FONT; c.alignment = WRAP_CENTER; c.border = BORDER

        all_vals = [v for d in DIMENSIONS for v in model_scores[d]]
        total_avg = round(sum(all_vals) / len(all_vals), 2) if all_vals else ""
        c = ws.cell(row=r, column=7, value=total_avg)
        c.font = Font(name="微软雅黑", size=11, bold=True, color="C00000")
        c.fill = HIGHLIGHT_FILL; c.alignment = WRAP_CENTER; c.border = BORDER

        rec_rate = f"{round(recommend_count / total_count * 100, 1)}%" if total_count else ""
        c = ws.cell(row=r, column=8, value=rec_rate)
        c.font = CELL_FONT; c.alignment = WRAP_CENTER; c.border = BORDER

        c = ws.cell(row=r, column=9, value=len(evaluator_set))
        c.font = CELL_FONT; c.alignment = WRAP_CENTER; c.border = BORDER

        ws.row_dimensions[r].height = 28

    # 标记总体最佳模型
    if len(MODELS) == 2:
        r1, r2 = 5, 6
        v1 = ws.cell(row=r1, column=7).value
        v2 = ws.cell(row=r2, column=7).value
        if isinstance(v1, (int, float)) and isinstance(v2, (int, float)):
            if v1 > v2:
                ws.cell(row=r1, column=7).font = BEST_FONT
            elif v2 > v1:
                ws.cell(row=r2, column=7).font = BEST_FONT

    # 总体柱状图
    chart = BarChart()
    chart.type = "col"
    chart.title = "模型各维度总体对比"
    chart.y_axis.title = "均分"
    chart.x_axis.title = "维度"
    data = Reference(ws, min_col=2, max_col=6, min_row=4, max_row=6)
    cats = Reference(ws, min_col=1, min_row=5, max_row=6)
    chart.add_data(data, titles_from_data=True)
    chart.set_categories(cats)
    chart.height = 10
    chart.width = 20
    chart.dataLabels = DataLabelList()
    chart.dataLabels.showVal = True
    ws.add_chart(chart, "A9")

    # ════════════ 第二部分：各模型×各语言细分 ════════════
    start_row = 30
    ws.cell(row=start_row, column=1, value="各模型 × 各语言 细分对比").font = TITLE_FONT
    ws.merge_cells(start_row=start_row, start_column=1, end_row=start_row, end_column=9)
    ws.cell(row=start_row, column=1).alignment = WRAP_LEFT

    ws.cell(row=start_row + 1, column=1, value="（按语言分组，展示每个模型在各语言下的各维度均分与总均分）").font = SUB_FONT
    ws.merge_cells(start_row=start_row + 1, start_column=1, end_row=start_row + 1, end_column=9)

    # 表头
    sub_headers = ["语言", "模型"] + DIMENSIONS + ["总均分", "推荐率"]
    header_row = start_row + 3
    for col, h in enumerate(sub_headers):
        c = ws.cell(row=header_row, column=1 + col, value=h)
        c.font = HEADER_FONT; c.fill = HEADER_FILL
        c.alignment = WRAP_CENTER; c.border = BORDER
    ws.row_dimensions[header_row].height = 32

    # 按语言分组写入数据
    data_row = header_row + 1
    chart_data_start = data_row  # 记录图表数据起始行
    for lang_idx, lang in enumerate(LANGS):
        lang_row_start = data_row
        for model in MODELS:
            ws.cell(row=data_row, column=1, value=lang if model == MODELS[0] else "").font = LANG_FONT
            ws.cell(row=data_row, column=1).fill = LANG_FILL

            ws.cell(row=data_row, column=2, value=model).font = CELL_FONT

            # 收集该语言+模型的评分
            lang_model_scores = {d: [] for d in DIMENSIONS}
            rec_count = 0
            total = 0
            for evaluator, scores in all_data:
                for s in scores:
                    if s["模型"] == model and s["语言"] == lang:
                        total += 1
                        if s["推荐"] == "推荐":
                            rec_count += 1
                        for dim in DIMENSIONS:
                            if s[dim] is not None:
                                lang_model_scores[dim].append(s[dim])

            for col_idx, dim in enumerate(DIMENSIONS):
                vals = lang_model_scores[dim]
                avg = round(sum(vals) / len(vals), 2) if vals else ""
                c = ws.cell(row=data_row, column=3 + col_idx, value=avg)
                c.font = CELL_FONT; c.alignment = WRAP_CENTER; c.border = BORDER

            all_vals = [v for d in DIMENSIONS for v in lang_model_scores[d]]
            total_avg = round(sum(all_vals) / len(all_vals), 2) if all_vals else ""
            c = ws.cell(row=data_row, column=8, value=total_avg)
            c.font = Font(name="微软雅黑", size=10, bold=True, color="C00000")
            c.fill = HIGHLIGHT_FILL; c.alignment = WRAP_CENTER; c.border = BORDER

            rec_rate = f"{round(rec_count / total * 100, 1)}%" if total else ""
            c = ws.cell(row=data_row, column=9, value=rec_rate)
            c.font = CELL_FONT; c.alignment = WRAP_CENTER; c.border = BORDER

            # 边框
            for col in range(1, 10):
                ws.cell(row=data_row, column=col).border = BORDER
                if col <= 2:
                    ws.cell(row=data_row, column=col).alignment = WRAP_CENTER

            ws.row_dimensions[data_row].height = 26
            data_row += 1

        # 合并语言单元格
        if data_row - 1 > lang_row_start:
            ws.merge_cells(start_row=lang_row_start, start_column=1, end_row=data_row - 1, end_column=1)
            ws.cell(row=lang_row_start, column=1).alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    chart_data_end = data_row - 1

    # 各语言细分柱状图
    chart2 = BarChart()
    chart2.type = "col"
    chart2.title = "各模型 × 各语言 总均分对比"
    chart2.y_axis.title = "总均分"
    chart2.x_axis.title = "语言×模型"
    # 总均分列（第8列=H列）
    data2 = Reference(ws, min_col=8, min_row=header_row, max_row=chart_data_end)
    cats2 = Reference(ws, min_col=2, min_row=chart_data_start, max_row=chart_data_end)
    chart2.add_data(data2, titles_from_data=True)
    chart2.set_categories(cats2)
    chart2.height = 12
    chart2.width = 24
    chart2.dataLabels = DataLabelList()
    chart2.dataLabels.showVal = True
    ws.add_chart(chart2, f"A{data_row + 2}")

    # ════════════ 第三部分：语言维度交叉对比 ════════════
    cross_start = data_row + 30
    ws.cell(row=cross_start, column=1, value="语言 × 模型 交叉对比矩阵（总均分）").font = TITLE_FONT
    ws.merge_cells(start_row=cross_start, start_column=1, end_row=cross_start, end_column=8)
    ws.cell(row=cross_start, column=1).alignment = WRAP_LEFT

    # 表头：语言 × 模型
    cross_header_row = cross_start + 2
    ws.cell(row=cross_header_row, column=1, value="语言 \\ 模型").font = HEADER_FONT
    ws.cell(row=cross_header_row, column=1).fill = HEADER_FILL
    ws.cell(row=cross_header_row, column=1).alignment = WRAP_CENTER
    ws.cell(row=cross_header_row, column=1).border = BORDER
    for col_idx, model in enumerate(MODELS):
        c = ws.cell(row=cross_header_row, column=2 + col_idx, value=model)
        c.font = HEADER_FONT; c.fill = HEADER_FILL
        c.alignment = WRAP_CENTER; c.border = BORDER
    # 差值列
    c = ws.cell(row=cross_header_row, column=2 + len(MODELS), value="差值(最佳-最差)")
    c.font = HEADER_FONT; c.fill = HEADER_FILL
    c.alignment = WRAP_CENTER; c.border = BORDER
    c = ws.cell(row=cross_header_row, column=3 + len(MODELS), value="推荐模型")
    c.font = HEADER_FONT; c.fill = HEADER_FILL
    c.alignment = WRAP_CENTER; c.border = BORDER
    ws.row_dimensions[cross_header_row].height = 32

    for lang_idx, lang in enumerate(LANGS):
        r = cross_header_row + 1 + lang_idx
        ws.cell(row=r, column=1, value=lang).font = LANG_FONT
        ws.cell(row=r, column=1).fill = LANG_FILL
        ws.cell(row=r, column=1).alignment = WRAP_CENTER
        ws.cell(row=r, column=1).border = BORDER

        avgs = []
        for col_idx, model in enumerate(MODELS):
            vals = []
            for evaluator, scores in all_data:
                for s in scores:
                    if s["模型"] == model and s["语言"] == lang:
                        for dim in DIMENSIONS:
                            if s[dim] is not None:
                                vals.append(s[dim])
            avg = round(sum(vals) / len(vals), 2) if vals else ""
            avgs.append(avg)
            c = ws.cell(row=r, column=2 + col_idx, value=avg)
            c.font = CELL_FONT; c.alignment = WRAP_CENTER; c.border = BORDER

        # 差值
        numeric = [v for v in avgs if isinstance(v, (int, float))]
        if len(numeric) == len(avgs) and len(numeric) >= 2:
            diff = round(max(numeric) - min(numeric), 2)
            c = ws.cell(row=r, column=2 + len(MODELS), value=diff)
            c.font = Font(name="微软雅黑", size=10, bold=True, color="C00000")
            c.fill = HIGHLIGHT_FILL; c.alignment = WRAP_CENTER; c.border = BORDER

            # 推荐模型
            best_idx = avgs.index(max(numeric))
            best_model = MODELS[best_idx]
            c = ws.cell(row=r, column=3 + len(MODELS), value=best_model)
            c.font = BEST_FONT; c.alignment = WRAP_CENTER; c.border = BORDER
        else:
            c = ws.cell(row=r, column=2 + len(MODELS), value="")
            c.border = BORDER
            c = ws.cell(row=r, column=3 + len(MODELS), value="")
            c.border = BORDER

        ws.row_dimensions[r].height = 28

    # 列宽
    widths = [14, 14, 12, 14, 10, 14, 12, 12, 12]
    for i, w in enumerate(widths):
        ws.column_dimensions[get_column_letter(1 + i)].width = w


def build_evaluator_comparison(wb, all_data):
    """评测人对比页"""
    ws = wb.create_sheet("评测人对比")
    ws.sheet_view.showGridLines = False

    ws["A1"] = "各评测人评分对比"
    ws["A1"].font = TITLE_FONT
    ws.merge_cells("A1:H1")
    ws["A1"].alignment = WRAP_LEFT

    # 表头
    headers = ["评测人"] + [f"{m} 总分" for m in MODELS] + ["平均分", "推荐GPT-120B", "推荐Qwen3.5", "总评条数"]
    for col, h in enumerate(headers):
        c = ws.cell(row=3, column=1 + col, value=h)
        c.font = HEADER_FONT; c.fill = HEADER_FILL
        c.alignment = WRAP_CENTER; c.border = BORDER
    ws.row_dimensions[3].height = 32

    for row_idx, (evaluator, scores) in enumerate(all_data):
        r = 4 + row_idx
        ws.cell(row=r, column=1, value=evaluator).font = LANG_FONT
        ws.cell(row=r, column=1).fill = LANG_FILL

        model_avgs = {}
        model_recs = {}
        for model in MODELS:
            model_scores = scores
            ms = [s for s in model_scores if s["模型"] == model]
            all_vals = [s[d] for s in ms for d in DIMENSIONS if s[d] is not None]
            avg = round(sum(all_vals) / len(all_vals), 2) if all_vals else ""
            model_avgs[model] = avg
            recs = sum(1 for s in ms if s["推荐"] == "推荐")
            model_recs[model] = f"{recs}/{len(ms)}"

        for col_idx, model in enumerate(MODELS):
            c = ws.cell(row=r, column=2 + col_idx, value=model_avgs[model])
            c.font = CELL_FONT; c.alignment = WRAP_CENTER; c.border = BORDER

        # 平均分
        vals = [v for v in model_avgs.values() if isinstance(v, (int, float))]
        overall = round(sum(vals) / len(vals), 2) if vals else ""
        c = ws.cell(row=r, column=2 + len(MODELS), value=overall)
        c.font = Font(name="微软雅黑", size=10, bold=True, color="C00000")
        c.fill = HIGHLIGHT_FILL; c.alignment = WRAP_CENTER; c.border = BORDER

        # 推荐数
        for col_idx, model in enumerate(MODELS):
            c = ws.cell(row=r, column=3 + len(MODELS) + col_idx, value=model_recs[model])
            c.font = CELL_FONT; c.alignment = WRAP_CENTER; c.border = BORDER

        # 总评条数
        c = ws.cell(row=r, column=3 + len(MODELS) + len(MODELS), value=len(scores))
        c.font = CELL_FONT; c.alignment = WRAP_CENTER; c.border = BORDER

        ws.row_dimensions[r].height = 28

    widths = [12, 14, 16, 12, 14, 14, 10]
    for i, w in enumerate(widths):
        ws.column_dimensions[get_column_letter(1 + i)].width = w

    ws.freeze_panes = "A4"


def build_issues_sheet(wb, all_data):
    """问题汇总页 — 只列出有备注的条目"""
    ws = wb.create_sheet("问题汇总")
    ws.sheet_view.showGridLines = False

    ws["A1"] = "评测问题汇总"
    ws["A1"].font = TITLE_FONT
    ws.merge_cells("A1:F1")
    ws["A1"].alignment = WRAP_LEFT

    headers = ["序号", "评测人", "文件", "模型", "具体问题与备注", "是否推荐"]
    for col, h in enumerate(headers):
        c = ws.cell(row=3, column=1 + col, value=h)
        c.font = HEADER_FONT; c.fill = HEADER_FILL
        c.alignment = WRAP_CENTER; c.border = BORDER

    row = 4
    seq = 1
    for evaluator, scores in all_data:
        for s in scores:
            note = s["备注"]
            if note and str(note).strip():
                ws.cell(row=row, column=1, value=seq).font = CELL_FONT
                ws.cell(row=row, column=2, value=evaluator).font = CELL_FONT
                ws.cell(row=row, column=3, value=s["文件"]).font = CELL_FONT
                ws.cell(row=row, column=4, value=s["模型"]).font = CELL_FONT
                c = ws.cell(row=row, column=5, value=note)
                c.font = CELL_FONT; c.alignment = WRAP_LEFT; c.border = BORDER
                c = ws.cell(row=row, column=6, value=s["推荐"])
                c.font = CELL_FONT; c.alignment = WRAP_CENTER; c.border = BORDER

                for col in range(1, 7):
                    ws.cell(row=row, column=col).border = BORDER
                    if col <= 4:
                        ws.cell(row=row, column=col).alignment = WRAP_CENTER

                ws.row_dimensions[row].height = 30
                row += 1
                seq += 1

    widths = [6, 12, 42, 16, 50, 10]
    for i, w in enumerate(widths):
        ws.column_dimensions[get_column_letter(1 + i)].width = w

    ws.freeze_panes = "A4"
    if row > 4:
        ws.auto_filter.ref = f"A3:F{row-1}"


def main():
    parser = argparse.ArgumentParser(description="合并翻译评测结果")
    parser.add_argument("input_dir", help="包含评测Excel文件的目录")
    parser.add_argument("--output", "-o", default="评测汇总报告.xlsx", help="输出文件名")
    args = parser.parse_args()

    input_dir = Path(args.input_dir)
    if not input_dir.exists():
        print(f"❌ 目录不存在: {input_dir}")
        sys.exit(1)

    # 扫描所有 xlsx 文件（排除汇总报告自身）
    xlsx_files = sorted([
        f for f in input_dir.glob("*.xlsx")
        if not f.name.startswith("~$") and f.name != args.output
    ])

    if not xlsx_files:
        print(f"❌ 未在 {input_dir} 找到评测文件")
        sys.exit(1)

    print(f"📁 扫描目录: {input_dir}")
    print(f"📄 找到 {len(xlsx_files)} 个评测文件\n")

    all_data = []
    for f in xlsx_files:
        try:
            # 解除工作表保护
            wb = load_workbook(f, data_only=True)
            for ws in wb.worksheets:
                if ws.protection.sheet:
                    ws.protection.sheet = False

            name = extract_evaluator_name(wb)
            scores = extract_scores(wb)

            # 统计有效数据
            valid = sum(1 for s in scores if any(s[d] is not None for d in DIMENSIONS))
            print(f"  ✅ {f.name} → 评测人: {name}, 有效评分: {valid}/{len(scores)} 条")

            if valid > 0:
                all_data.append((name, scores))
            else:
                print(f"     ⚠️  无有效评分数据，已跳过")

        except Exception as e:
            print(f"  ❌ {f.name}: {e}")

    if not all_data:
        print("\n❌ 没有有效的评测数据")
        sys.exit(1)

    print(f"\n📊 汇总 {len(all_data)} 位评测人的数据...")

    # 生成汇总报告
    out_wb = Workbook()
    build_all_scores_sheet(out_wb, all_data)
    build_model_comparison(out_wb, all_data)
    build_evaluator_comparison(out_wb, all_data)
    build_issues_sheet(out_wb, all_data)

    out_path = PROJECT_ROOT / args.output
    out_wb.save(out_path)
    print(f"\n✅ 汇总报告已生成: {out_path}")
    print(f"   工作表: 全部评分 / 模型对比(含柱状图) / 评测人对比 / 问题汇总")


if __name__ == "__main__":
    main()
