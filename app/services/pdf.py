"""Dependency-free A4 PDF generator for immutable Restamp invoices."""
from __future__ import annotations

from datetime import datetime
from typing import Iterable


def _pdf_escape(text: str) -> str:
    # Normalize non-Latin-1 glyphs (e.g. Rupee sign) into WinAnsi-safe ASCII for built-in Type1 Helvetica.
    safe = (
        str(text or "")
        .replace("\u20b9", "INR ")
        .replace("\u2014", "-")
        .replace("\u2013", "-")
        .replace("\u2212", "-")
        .encode("latin-1", "replace")
        .decode("latin-1")
    )
    return safe.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _hex_to_rgb01(hex_color: str) -> tuple[float, float, float]:
    raw = (hex_color or "").strip().lstrip("#")
    if len(raw) == 6:
        try:
            r = int(raw[0:2], 16) / 255.0
            g = int(raw[2:4], 16) / 255.0
            b = int(raw[4:6], 16) / 255.0
            return (r, g, b)
        except ValueError:
            pass
    return (0.067, 0.067, 0.067)


def _money_inr(paise: int) -> str:
    rupees = (int(paise or 0)) / 100.0
    return f"INR {rupees:,.2f}"


def _fmt_dt(value: object) -> str:
    if isinstance(value, datetime):
        return value.strftime("%d %b %Y, %H:%M UTC")
    if isinstance(value, str) and value:
        return value[:19].replace("T", " ")
    return "-"


def _wrap_text(text: str, width: int = 86) -> list[str]:
    out: list[str] = []
    for para in str(text or "").splitlines():
        words = para.split()
        if not words:
            out.append("")
            continue
        cur = words[0]
        for w in words[1:]:
            if len(cur) + 1 + len(w) <= width:
                cur += " " + w
            else:
                out.append(cur)
                cur = w
        out.append(cur)
    return out


def render_invoice_pdf(invoice_data: dict) -> bytes:
    """Render one frozen invoice dictionary to deterministic A4 PDF bytes."""
    tpl = invoice_data.get("template_snapshot") or {}
    payload = invoice_data.get("snapshot_payload") or {}
    accent = _hex_to_rgb01(str(tpl.get("accent_color") or "#111111"))
    is_gst = bool(invoice_data.get("is_gst_invoice"))
    gstin = str(tpl.get("gstin") or "").strip()

    doc_title = str(invoice_data.get("document_title") or tpl.get("title") or "Invoice")
    if not is_gst and "tax invoice" in doc_title.lower():
        doc_title = "Invoice"

    brand = str(tpl.get("brand_name") or "RESTAMP")
    legal = str(tpl.get("legal_name") or brand)
    address = str(tpl.get("address") or "")
    email = str(tpl.get("email") or "")
    phone = str(tpl.get("phone") or "")
    show_txn = bool(tpl.get("show_transaction_id", True))
    show_pay = bool(tpl.get("show_payment_details", True))
    notes = str(tpl.get("notes") or "").strip()
    footer = str(tpl.get("footer_text") or "").strip()

    ops: list[str] = []
    y = 790.0

    def draw_line(x1: float, y1: float, x2: float, y2: float, color=(0.86, 0.88, 0.92), width: float = 0.8) -> None:
        ops.append(f"{color[0]:.3f} {color[1]:.3f} {color[2]:.3f} RG {width:.2f} w {x1:.1f} {y1:.1f} m {x2:.1f} {y2:.1f} l S")

    def draw_text(x: float, y_pos: float, txt: str, *, size: int = 10, bold: bool = False, color=(0.09, 0.11, 0.16)) -> None:
        font = "F2" if bold else "F1"
        ops.append(
            f"BT /{font} {size} Tf {color[0]:.3f} {color[1]:.3f} {color[2]:.3f} rg "
            f"1 0 0 1 {x:.1f} {y_pos:.1f} Tm ({_pdf_escape(txt)}) Tj ET"
        )

    def step(pts: float = 15.0) -> None:
        nonlocal y
        y -= pts

    # Header bar
    draw_text(48, y, doc_title, size=22, bold=True, color=accent)
    draw_text(410, y + 4, brand, size=14, bold=True, color=accent)
    step(20)
    draw_line(48, y, 547, y, color=accent, width=1.6)
    step(22)

    # Document metadata
    draw_text(48, y, f"Invoice Number: {invoice_data.get('invoice_number', '')}", size=10, bold=True)
    draw_text(320, y, f"Issued Date: {_fmt_dt(invoice_data.get('issued_at'))}", size=10)
    step(15)
    if show_txn and invoice_data.get("transaction_id"):
        draw_text(48, y, f"Transaction ID: {invoice_data['transaction_id']}", size=10)
    draw_text(320, y, f"Template Version: v{invoice_data.get('template_version', 1)}", size=10)
    step(15)
    if is_gst and gstin:
        draw_text(48, y, f"GSTIN: {gstin}", size=10, bold=True)
        step(15)
    else:
        draw_text(48, y, "GST Status: Not a GST Tax Invoice (GSTIN not configured)", size=9, color=(0.35, 0.4, 0.48))
        step(15)

    draw_line(48, y, 547, y)
    step(20)

    # Seller & Buyer columns
    y_col_top = y
    draw_text(48, y, "FROM", size=8, bold=True, color=(0.45, 0.5, 0.58))
    step(14)
    draw_text(48, y, legal, size=10, bold=True)
    step(14)
    for line in _wrap_text(address, 42):
        draw_text(48, y, line, size=9)
        step(13)
    if email:
        draw_text(48, y, email, size=9)
        step(13)
    if phone:
        draw_text(48, y, phone, size=9)
        step(13)
    y_left_end = y

    y = y_col_top
    draw_text(320, y, "BILL TO", size=8, bold=True, color=(0.45, 0.5, 0.58))
    step(14)
    draw_text(320, y, str(invoice_data.get("customer_name") or f"User #{invoice_data.get('user_id')}"), size=10, bold=True)
    step(14)
    draw_text(320, y, f"User ID: #{invoice_data.get('user_id')}", size=9)
    step(13)
    plan_role = str(payload.get("plan_role") or "").upper()
    role_label = {"BUYER": "Buyer", "OWNER": "Owner", "BROKER": "Dealer"}.get(plan_role)
    if role_label:
        draw_text(320, y, f"Account Role: {role_label}", size=9)
        step(13)
    if invoice_data.get("customer_phone"):
        draw_text(320, y, f"Phone: {invoice_data['customer_phone']}", size=9)
        step(13)
    if invoice_data.get("customer_email"):
        draw_text(320, y, f"Email: {invoice_data['customer_email']}", size=9)
        step(13)

    y = min(y_left_end, y) - 10
    draw_line(48, y, 547, y)
    step(20)

    # Line items header
    draw_text(48, y, "DESCRIPTION", size=9, bold=True, color=accent)
    draw_text(360, y, "TAX RATE", size=9, bold=True, color=accent)
    draw_text(455, y, "AMOUNT", size=9, bold=True, color=accent)
    step(10)
    draw_line(48, y, 547, y, color=accent, width=1.0)
    step(16)

    plan_label = str(invoice_data.get("plan_name") or invoice_data.get("plan_code") or "Subscription Plan")
    cgst_rate = float(invoice_data.get("cgst_rate") or 0)
    sgst_rate = float(invoice_data.get("sgst_rate") or 0)
    draw_text(48, y, plan_label, size=10, bold=True)
    draw_text(360, y, f"{cgst_rate + sgst_rate:.2f}% (incl.)", size=9)
    draw_text(455, y, _money_inr(int(invoice_data.get("total_paise") or 0)), size=10, bold=True)
    step(14)
    if invoice_data.get("plan_description"):
        for line in _wrap_text(str(invoice_data["plan_description"]), 60)[:2]:
            draw_text(48, y, line, size=9, color=(0.35, 0.4, 0.48))
            step(13)
    if payload.get("period_start") or payload.get("period_end"):
        p_start = _fmt_dt(payload.get("period_start"))[:11]
        p_end = _fmt_dt(payload.get("period_end"))[:11]
        draw_text(48, y, f"Period: {p_start} to {p_end}", size=9, color=(0.35, 0.4, 0.48))
        step(13)

    step(8)
    draw_line(300, y, 547, y)
    step(16)

    # GST-inclusive totals breakdown (always sums to actual paid amount_paise)
    summary_rows: Iterable[tuple[str, str, bool]] = [
        ("Taxable Amount (excl. GST)", _money_inr(int(invoice_data.get("taxable_paise") or 0)), False),
        (f"CGST ({cgst_rate:.2f}%)", _money_inr(int(invoice_data.get("cgst_paise") or 0)), False),
        (f"SGST ({sgst_rate:.2f}%)", _money_inr(int(invoice_data.get("sgst_paise") or 0)), False),
        ("Total Amount Paid (GST-inclusive)", _money_inr(int(invoice_data.get("total_paise") or 0)), True),
    ]
    for label, val, is_bold in summary_rows:
        draw_text(300, y, label, size=10 if is_bold else 9, bold=is_bold)
        draw_text(455, y, val, size=10 if is_bold else 9, bold=is_bold)
        step(15)

    step(8)
    draw_line(48, y, 547, y)
    step(18)

    if show_pay:
        draw_text(48, y, "PAYMENT DETAILS", size=8, bold=True, color=(0.45, 0.5, 0.58))
        step(14)
        draw_text(48, y, f"Gateway: {invoice_data.get('provider', '-')}", size=9)
        if invoice_data.get("subscription_id"):
            draw_text(320, y, f"Subscription ID: #{invoice_data['subscription_id']}", size=9)
        step(14)

    if notes:
        step(6)
        draw_text(48, y, "NOTES", size=8, bold=True, color=(0.45, 0.5, 0.58))
        step(13)
        for line in _wrap_text(notes, 84)[:4]:
            draw_text(48, y, line, size=9)
            step(12)

    footer_msg = footer or (
        "All amounts are GST-inclusive matching the verified payment amount. Computer-generated invoice."
    )
    draw_line(48, 72, 547, 72)
    draw_text(48, 56, footer_msg[:110], size=8, color=(0.42, 0.47, 0.55))

    content_bytes = ("\n".join(ops) + "\n").encode("latin-1", "replace")

    # Assemble valid PDF-1.4 with Type1 Helvetica & Helvetica-Bold (WinAnsiEncoding)
    objects: list[bytes] = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 4 0 R /F2 5 0 R >> >> /Contents 6 0 R >>\nendobj\n",
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>\nendobj\n",
        b"5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>\nendobj\n",
        f"6 0 obj\n<< /Length {len(content_bytes)} >>\nstream\n".encode("ascii") + content_bytes + b"endstream\nendobj\n",
    ]

    buf = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: list[int] = [0]
    for obj in objects:
        offsets.append(len(buf))
        buf.extend(obj)
    xref_pos = len(buf)
    buf.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.extend(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii"))
    return bytes(buf)
