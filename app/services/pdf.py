"""PDF simple para reportes y recibos (fuentes estándar, sin archivos externos)."""
import base64
import io

from fpdf import FPDF

_ACCENT = (67, 56, 202)


def text(value) -> str:
    """Las fuentes estándar no tienen todos los caracteres: los que faltan salen como '?'."""
    return str("" if value is None else value).encode("cp1252", "replace").decode("cp1252")


def money(value) -> str:
    return f"Bs {float(value or 0):,.2f}"


class Document(FPDF):
    def __init__(self, organization: str, title: str, subtitle: str = "", logo: str | None = None):
        super().__init__(format="A4")
        self.set_auto_page_break(True, margin=15)
        self.add_page()
        if logo and "," in logo:
            try:
                self.image(io.BytesIO(base64.b64decode(logo.split(",", 1)[1])), x=165, y=10, w=30, h=22,
                           keep_aspect_ratio=True)
            except Exception:  # un logo dañado no impide el documento
                pass
        self.set_font("helvetica", "B", 16)
        self.cell(150, 8, text(organization), new_x="LMARGIN", new_y="NEXT")
        self.set_font("helvetica", "B", 12)
        self.set_text_color(*_ACCENT)
        self.cell(150, 7, text(title), new_x="LMARGIN", new_y="NEXT")
        self.set_text_color(0)
        if subtitle:
            self.set_font("helvetica", "", 10)
            self.cell(150, 6, text(subtitle), new_x="LMARGIN", new_y="NEXT")
        self.ln(6)

    def footer(self):
        self.set_y(-12)
        self.set_font("helvetica", "", 8)
        self.set_text_color(130)
        self.cell(0, 6, f"Página {self.page_no()}", align="C")
        self.set_text_color(0)

    def section(self, title: str):
        self.ln(3)
        self.set_font("helvetica", "B", 11)
        self.set_text_color(*_ACCENT)
        self.cell(0, 7, text(title), new_x="LMARGIN", new_y="NEXT")
        self.set_text_color(0)

    def pairs(self, rows: list[tuple[str, object]]):
        self.set_font("helvetica", "", 10)
        for label, value in rows:
            self.cell(120, 6, text(label))
            self.cell(60, 6, text(value), align="R", new_x="LMARGIN", new_y="NEXT")

    def grid(self, header: list[str], rows: list[list], widths: list[int], empty: str = "Sin registros."):
        self.set_font("helvetica", "", 9)
        if not rows:
            self.cell(0, 6, text(empty), new_x="LMARGIN", new_y="NEXT")
            return
        with self.table(col_widths=tuple(widths), width=sum(widths), align="LEFT", line_height=5) as table:
            for values in [header, *rows]:
                row = table.row()
                for value in values:
                    row.cell(text(value))

    def paragraph(self, value: str):
        self.set_font("helvetica", "", 9)
        self.multi_cell(0, 5, text(value), new_x="LMARGIN", new_y="NEXT")

    def render(self) -> bytes:
        return bytes(self.output())
