from fpdf import FPDF
import pandas as pd
from datetime import datetime
import io

class InspectionPDF(FPDF):
    def __init__(self, title, subtitle, team_info="RBSK Mobile Health Team - Visavadar, Dist. Junagadh", orientation="L"):
        super().__init__(orientation=orientation, unit="mm", format="A4")
        self.report_title = title
        self.report_subtitle = subtitle
        self.team_info = team_info
        self.set_auto_page_break(auto=True, margin=14)

    def header(self):
        # Top Official Header
        self.set_font("Helvetica", "B", 13)
        self.set_text_color(20, 45, 85)  # Deep Navy
        self.cell(0, 6, self.report_title.upper(), ln=True, align="L")

        self.set_font("Helvetica", "", 9)
        self.set_text_color(80, 80, 80)
        self.cell(0, 5, f"{self.team_info}  |  {self.report_subtitle}", ln=True, align="L")

        # Divider Line
        self.set_draw_color(20, 45, 85)
        self.set_line_width(0.5)
        self.line(self.l_margin, self.get_y() + 1, self.w - self.r_margin, self.get_y() + 1)
        self.ln(4)

    def footer(self):
        self.set_y(-11)
        self.set_font("Helvetica", "I", 8)
        self.set_text_color(110, 110, 110)
        gen_time = datetime.now().strftime("%d-%b-%Y %I:%M %p")
        self.cell(0, 6, f"Generated via Ferrari RBSK EMR on {gen_time}", align="L")
        self.cell(0, 6, f"Page {self.page_no()} of {{nb}}", align="R")


def _clean_text(val):
    """Sanitize text so standard PDF fonts never crash on special characters."""
    if pd.isna(val) or val is None:
        return "-"
    s = str(val).strip()
    # Replace common problematic symbols while keeping ASCII readable
    return s.encode("latin-1", "replace").decode("latin-1")


def generate_inspection_pdf(
    df: pd.DataFrame,
    module_title: str,
    subtitle: str,
    kpi_dict: dict,
    print_cols: list = None,
    team_info: str = "RBSK Mobile Health Team - Visavadar, Dist. Junagadh"
) -> bytes:
    """
    Generates a print-ready A4 PDF containing:
      1. Executive Numerical Summary Grid (kpi_dict)
      2. Clean, auto-scaled Line List table (df)
    """
    # Filter to essential print columns if provided
    if print_cols:
        valid_cols = [c for c in print_cols if c in df.columns]
        work_df = df[valid_cols].copy()
    else:
        work_df = df.copy()

    # Auto-select Portrait (<= 6 cols) vs Landscape (> 6 cols)
    orientation = "P" if len(work_df.columns) <= 6 else "L"
    pdf = InspectionPDF(title=module_title, subtitle=subtitle, team_info=team_info, orientation=orientation)
    pdf.alias_nb_pages()
    pdf.add_page()

    usable_width = pdf.w - pdf.l_margin - pdf.r_margin

    # --- SECTION 1: EXECUTIVE NUMERICAL SUMMARY CARDS ---
    if kpi_dict:
        pdf.set_font("Helvetica", "B", 9.5)
        pdf.set_text_color(20, 45, 85)
        pdf.cell(0, 6, "1. EXECUTIVE NUMERICAL SUMMARY", ln=True)

        items = list(kpi_dict.items())
        cols_per_row = min(4, len(items))
        card_w = (usable_width - (cols_per_row - 1) * 3) / cols_per_row
        card_h = 14

        for i in range(0, len(items), cols_per_row):
            chunk = items[i:i + cols_per_row]
            start_y = pdf.get_y()
            for idx, (label, val) in enumerate(chunk):
                x = pdf.l_margin + idx * (card_w + 3)
                pdf.set_fill_color(242, 246, 252)
                pdf.set_draw_color(190, 205, 225)
                pdf.rect(x, start_y, card_w, card_h, style="DF")

                # Metric Label
                pdf.set_xy(x + 2, start_y + 1.5)
                pdf.set_font("Helvetica", "", 7.5)
                pdf.set_text_color(90, 95, 105)
                pdf.cell(card_w - 4, 4, _clean_text(label).upper(), ln=True)

                # Metric Value
                pdf.set_xy(x + 2, start_y + 6.5)
                pdf.set_font("Helvetica", "B", 11)
                pdf.set_text_color(15, 35, 70)
                pdf.cell(card_w - 4, 6, _clean_text(val))

            pdf.set_y(start_y + card_h + 3)
        pdf.ln(2)

    # --- SECTION 2: BENEFICIARY LINE LIST ---
    pdf.set_font("Helvetica", "B", 9.5)
    pdf.set_text_color(20, 45, 85)
    pdf.cell(0, 6, f"2. BENEFICIARY LINE LIST (Total Records: {len(work_df)})", ln=True)

    if work_df.empty:
        pdf.set_font("Helvetica", "I", 9)
        pdf.set_text_color(100, 100, 100)
        pdf.cell(0, 8, "No records match the selected inspection filter.", ln=True)
        return bytes(pdf.output())

    # Add Serial Number column automatically for physical inspection verification
    work_df.insert(0, "Sr.", range(1, len(work_df) + 1))
    cols = list(work_df.columns)

    # Smart Proportional Column Width Calculation
    weights = []
    for col in cols:
        if col == "Sr.":
            weights.append(5)
        else:
            max_data_len = work_df[col].astype(str).map(len).max() if len(work_df) > 0 else 10
            effective_len = min(max(len(str(col)), max_data_len, 8), 28)
            weights.append(effective_len)

    total_weight = sum(weights)
    col_widths = [(w / total_weight) * usable_width for w in weights]

    # Dynamic Font Size based on column count so text never cramps
    font_size = 8.5 if len(cols) <= 8 else (7.5 if len(cols) <= 11 else 6.5)
    row_height = 6.2

    def draw_table_header():
        pdf.set_font("Helvetica", "B", font_size)
        pdf.set_fill_color(24, 54, 96)
        pdf.set_text_color(255, 255, 255)
        pdf.set_draw_color(24, 54, 96)
        for col_name, w in zip(cols, col_widths):
            # Truncate header cleanly if super long
            hdr = _clean_text(col_name)
            while pdf.get_string_width(hdr) > (w - 2) and len(hdr) > 3:
                hdr = hdr[:-1]
            pdf.cell(w, row_height + 1, hdr, border=1, align="C" if col_name == "Sr." else "L", fill=True)
        pdf.ln()

    draw_table_header()

    # Render Data Rows
    pdf.set_font("Helvetica", "", font_size)
    pdf.set_draw_color(210, 215, 222)

    for row_idx, (_, row) in enumerate(work_df.iterrows()):
        # Check page break manually so we can redraw the table header on the new page
        if pdf.get_y() + row_height > (pdf.h - pdf.b_margin):
            pdf.add_page()
            draw_table_header()
            pdf.set_font("Helvetica", "", font_size)
            pdf.set_draw_color(210, 215, 222)

        # Zebra Striping
        if row_idx % 2 == 1:
            pdf.set_fill_color(246, 248, 251)
            fill = True
        else:
            pdf.set_fill_color(255, 255, 255)
            fill = False

        pdf.set_text_color(30, 30, 30)
        for col_name, w in zip(cols, col_widths):
            cell_txt = _clean_text(row[col_name])
            # Fit text cleanly inside cell width without awkward wrapping
            if pdf.get_string_width(cell_txt) > (w - 2):
                while pdf.get_string_width(cell_txt + "..") > (w - 2) and len(cell_txt) > 1:
                    cell_txt = cell_txt[:-1]
                cell_txt += ".."
            align = "C" if col_name == "Sr." else "L"
            pdf.cell(w, row_height, cell_txt, border=1, align=align, fill=fill)
        pdf.ln()

    return bytes(pdf.output())
