"""
B2C barcode generator.

Generates OSG + 5-character alphanumeric barcode IDs, stores them in
barcode_master_table, and creates an A4 PDF for printing.
"""

from __future__ import annotations

import os
import random
import uuid
from datetime import datetime
from pathlib import Path
from typing import List

import mysql.connector
from mysql.connector import Error
from reportlab.graphics import renderPDF
from reportlab.graphics.barcode import qr
from reportlab.graphics.shapes import Drawing
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas


def load_env_file(env_filename: str = ".env") -> None:
    """
    Load key=value pairs from .env into process environment if not set.
    """
    env_path = Path(__file__).resolve().parent / env_filename
    if not env_path.exists():
        return

    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


load_env_file()


DB_CONFIG = {
    "host": os.getenv("MYSQL_HOST", "172.31.0.27"),
    "user": os.getenv("MYSQL_USER", "OSGCORER"),
    "password": os.getenv("MYSQL_PASSWORD", "OSG@9123"),
    "database": os.getenv("MYSQL_DB", "osg_database_testing"),
    "port": int(os.getenv("MYSQL_PORT", 3306)),
    "charset": "utf8mb4",
    "collation": "utf8mb4_unicode_ci",
}

PDF_PAGE_SIZE = A4
PDF_MARGIN_X = 24
PDF_MARGIN_Y = 24
PDF_COLUMNS = 3
PDF_QR_SIZE = 90
PDF_SINGLE_QR_SIZE = 180
PDF_LABEL_GAP = 10
PDF_CELL_HEIGHT = 120


def to_base36(number: int) -> str:
    if number == 0:
        return "0"
    alphabet = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    digits = []
    while number > 0:
        number, remainder = divmod(number, 36)
        digits.append(alphabet[remainder])
    return "".join(reversed(digits))


def get_db_connection():
    return mysql.connector.connect(**DB_CONFIG)


def get_downloads_folder() -> str:
    return str(Path.home() / "Downloads")


def resolve_insert_definition(cursor) -> tuple[str, List[str]]:
    """
    Build a safe INSERT query based on actual table columns in this DB.
    """
    cursor.execute("SHOW COLUMNS FROM barcode_master_table")
    available_columns = {row[0] for row in cursor.fetchall()}

    columns: List[str] = ["barcode_id", "bagtype", "is_active"]

    # Some environments may use a different name for "in_use".
    in_use_candidates = ["in_use", "is_in_use", "inuse"]
    selected_in_use = next((col for col in in_use_candidates if col in available_columns), None)
    if selected_in_use:
        columns.append(selected_in_use)
    else:
        print("[B2C] Warning: no in_use-like column found; skipping usage flag column.")

    if "current_cycle_id" in available_columns:
        columns.append("current_cycle_id")
    if "created_at" in available_columns:
        columns.append("created_at")

    placeholders = ", ".join(["%s"] * len(columns))
    query = f"INSERT INTO barcode_master_table ({', '.join(columns)}) VALUES ({placeholders})"
    return query, columns


def _draw_qr_with_label(
    pdf: canvas.Canvas,
    barcode_value: str,
    x: float,
    qr_y: float,
    qr_size: float,
) -> None:
    qr_code = qr.QrCodeWidget(barcode_value)
    bounds = qr_code.getBounds()
    width = bounds[2] - bounds[0]
    height = bounds[3] - bounds[1]
    drawing = Drawing(
        qr_size,
        qr_size,
        transform=[qr_size / width, 0, 0, qr_size / height, 0, 0],
    )
    drawing.add(qr_code)
    renderPDF.draw(drawing, pdf, x, qr_y)
    pdf.setFont("Helvetica", 11)
    pdf.drawCentredString(x + (qr_size / 2), qr_y - PDF_LABEL_GAP, barcode_value)


def create_a4_barcode_pdf(
    barcode_values: List[str],
    pdf_filename: str | None = None,
    title: str | None = None,
    one_per_page: bool = False,
) -> str:
    downloads_folder = get_downloads_folder()
    if pdf_filename is None:
        timestamp = datetime.now().strftime("%y%m%d_%H%M%S")
        pdf_filename = f"barcodes_b2c_{timestamp}.pdf"

    pdf_path = os.path.join(downloads_folder, pdf_filename)
    page_width, page_height = PDF_PAGE_SIZE

    if one_per_page:
        pdf = canvas.Canvas(pdf_path, pagesize=PDF_PAGE_SIZE)
        qr_size = PDF_SINGLE_QR_SIZE
        label_block = 16 + PDF_LABEL_GAP
        block_height = qr_size + label_block

        for index, barcode_value in enumerate(barcode_values):
            if index > 0:
                pdf.showPage()

            x = (page_width - qr_size) / 2
            qr_y = (page_height + block_height) / 2 - label_block
            _draw_qr_with_label(pdf, barcode_value, x, qr_y, qr_size)

        pdf.save()
        return pdf_path
    usable_width = page_width - (2 * PDF_MARGIN_X)
    column_width = usable_width / PDF_COLUMNS
    rows_per_page = max(1, int((page_height - (2 * PDF_MARGIN_Y)) // PDF_CELL_HEIGHT))
    cells_per_page = rows_per_page * PDF_COLUMNS

    pdf = canvas.Canvas(pdf_path, pagesize=PDF_PAGE_SIZE)

    if title:
        pdf.setFont("Helvetica-Bold", 11)
        pdf.drawString(PDF_MARGIN_X, page_height - PDF_MARGIN_Y + 4, title)

    for index, barcode_value in enumerate(barcode_values):
        if index > 0 and index % cells_per_page == 0:
            pdf.showPage()
            if title:
                pdf.setFont("Helvetica-Bold", 11)
                pdf.drawString(PDF_MARGIN_X, page_height - PDF_MARGIN_Y + 4, title)

        page_index = index % cells_per_page
        column = page_index % PDF_COLUMNS
        row = page_index // PDF_COLUMNS
        x = PDF_MARGIN_X + (column * column_width) + ((column_width - PDF_QR_SIZE) / 2)
        y_top = page_height - PDF_MARGIN_Y - (row * PDF_CELL_HEIGHT)
        qr_y = y_top - PDF_QR_SIZE

        _draw_qr_with_label(pdf, barcode_value, x, qr_y, PDF_QR_SIZE)

    pdf.save()
    return pdf_path


def generate_b2c_records(count: int, use_timestamp: bool = True, chunk_size: int = 100) -> List[str]:
    if count <= 0:
        return []

    generated_values: List[str] = []
    in_batch_seen = set()
    pending_inserts = 0

    connection = None
    cursor = None
    try:
        connection = get_db_connection()
        cursor = connection.cursor()

        insert_query, insert_columns = resolve_insert_definition(cursor)

        while len(generated_values) < count:
            if use_timestamp:
                unique_id = to_base36(random.randint(0, (36 ** 5) - 1)).zfill(5)
            else:
                unique_id = to_base36(uuid.uuid4().int % (36 ** 5)).zfill(5)

            barcode_id = f"OSG{unique_id}"
            if barcode_id in in_batch_seen:
                continue

            try:
                insert_values = []
                for column in insert_columns:
                    if column == "barcode_id":
                        insert_values.append(barcode_id)
                    elif column == "bagtype":
                        insert_values.append("B2C")
                    elif column == "is_active":
                        insert_values.append(1)
                    elif column in {"in_use", "is_in_use", "inuse"}:
                        insert_values.append(0)
                    elif column == "current_cycle_id":
                        insert_values.append(None)
                    elif column == "created_at":
                        insert_values.append(datetime.now())
                    else:
                        insert_values.append(None)

                cursor.execute(insert_query, tuple(insert_values))
                pending_inserts += 1
            except Error as db_error:
                db_message = str(db_error).lower()
                if "duplicate" in db_message or "1062" in db_message:
                    continue
                raise

            in_batch_seen.add(barcode_id)
            generated_values.append(barcode_id)

            if pending_inserts >= chunk_size:
                connection.commit()
                pending_inserts = 0

            if len(generated_values) % 25 == 0 or len(generated_values) == count:
                print(f"[B2C] Generated {len(generated_values)}/{count} barcodes...")

        if pending_inserts > 0:
            connection.commit()

        return generated_values
    except Error as error:
        if connection:
            connection.rollback()
        raise RuntimeError(f"Database operation failed: {error}") from error
    finally:
        if cursor:
            cursor.close()
        if connection and connection.is_connected():
            connection.close()


def run_b2c_generation(count: int = 15, one_per_page: bool = False) -> tuple[List[str], str]:
    timestamp = datetime.now().strftime("%y%m%d_%H%M%S")
    batch_id = f"B2C_BATCH_{timestamp}"
    print(f"Starting B2C generation: {batch_id}")
    print(f"DB target: {DB_CONFIG['database']} @ {DB_CONFIG['host']}:{DB_CONFIG['port']}")
    print("=" * 60)

    barcode_values = generate_b2c_records(count=count, use_timestamp=True, chunk_size=100)
    layout = "single" if one_per_page else "grid"
    pdf_filename = f"barcodes_b2c_{count}_{layout}_{timestamp}.pdf"
    pdf_path = create_a4_barcode_pdf(
        barcode_values,
        pdf_filename=pdf_filename,
        title=None,
        one_per_page=one_per_page,
    )

    print("=" * 60)
    print(f"B2C generation complete: {batch_id}")
    print(f"Total inserted records: {len(barcode_values)}")
    print(f"PDF generated: {pdf_path}")
    return barcode_values, pdf_path


if __name__ == "__main__":
    run_b2c_generation(count=15)
