"""
Generate bale barcodes for `bale_barcodes_master`: mobile-friendly Code 128 images
and MySQL rows. Reuses DB helpers from barcode_generator.py.
"""

from __future__ import annotations

import argparse
import csv
import os
import random
import sys
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Tuple

from barcode import Code128
from barcode.writer import ImageWriter
from mysql.connector import Error
from mysql.connector.errors import IntegrityError
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

try:
    from barcode_generator import get_db_connection, get_downloads_folder, to_base36
except ModuleNotFoundError:
    from b2b_barcode_generator import get_db_connection, get_downloads_folder, to_base36

# Match generate_unique_barcode() in barcode_generator.py for scan reliability.
IMAGE_WRITER_OPTIONS = {
    "module_width": 0.40,
    "module_height": 7.0,
    # Keep human-readable text only in PDF (drawCentredString), not inside PNG.
    "write_text": False,
    "font_size": 0,
    "quiet_zone": 6.0,
    "text_distance": 2.0,
}

PDF_PAGE_SIZE = A4
PDF_MARGIN = 36
PDF_COLUMNS = 3
PDF_IMAGE_WIDTH = 150
PDF_IMAGE_HEIGHT = 54
PDF_LABEL_GAP = 10
PDF_CELL_HEIGHT = 86


def build_barcode_value(
    value_prefix: str,
    serial_no: int,
    *,
    mode: str,
    serial_width: int,
) -> str:
    if mode == "serial":
        return f"{value_prefix}{serial_no:0{serial_width}d}"
    if mode == "token":
        unique_id = to_base36(random.randint(0, (36**5) - 1)).zfill(5)
        return f"{value_prefix}{unique_id}" if value_prefix else unique_id
    raise ValueError(f"Unknown value mode: {mode}")


def render_code128_png(barcode_value: str, output_dir: str) -> str:
    os.makedirs(output_dir, exist_ok=True)
    writer = ImageWriter()
    writer.set_options(IMAGE_WRITER_OPTIONS)
    code = Code128(barcode_value, writer=writer)
    base_name = f"bale_barcode_{barcode_value}"
    save_path = os.path.join(output_dir, base_name)
    if save_path.endswith(".png"):
        save_path = save_path[:-4]
    code.save(save_path)
    return save_path + ".png"


def create_barcode_pdf(
    records: List[dict],
    output_dir: str,
    pdf_filename: Optional[str] = None,
) -> str:
    if not records:
        raise ValueError("No barcode records available for PDF generation.")

    if pdf_filename is None:
        timestamp = datetime.now().strftime("%y%m%d_%H%M%S")
        pdf_filename = f"bale_barcodes_{timestamp}.pdf"

    pdf_path = os.path.join(output_dir, pdf_filename)
    page_width, page_height = PDF_PAGE_SIZE
    usable_width = page_width - (2 * PDF_MARGIN)
    column_width = usable_width / PDF_COLUMNS

    pdf = canvas.Canvas(pdf_path, pagesize=PDF_PAGE_SIZE)
    row_top = page_height - PDF_MARGIN

    for index, record in enumerate(records):
        column = index % PDF_COLUMNS
        row = (index // PDF_COLUMNS)
        items_per_page = int((page_height - (2 * PDF_MARGIN)) // PDF_CELL_HEIGHT) * PDF_COLUMNS

        if index > 0 and index % items_per_page == 0:
            pdf.showPage()
            row_top = page_height - PDF_MARGIN
            row = 0

        x = PDF_MARGIN + (column * column_width) + ((column_width - PDF_IMAGE_WIDTH) / 2)
        y_top = row_top - ((row % (items_per_page // PDF_COLUMNS)) * PDF_CELL_HEIGHT)
        image_y = y_top - PDF_IMAGE_HEIGHT

        pdf.drawImage(
            ImageReader(record["png_path"]),
            x,
            image_y,
            width=PDF_IMAGE_WIDTH,
            height=PDF_IMAGE_HEIGHT,
            preserveAspectRatio=True,
            anchor="n",
        )
        # Intentionally skip PDF label text; barcode image should be the only visual.

    pdf.save()
    return pdf_path


def get_next_serial_start(cursor, barcode_prefix: str) -> int:
    cursor.execute(
        """
        SELECT COALESCE(MAX(serial_no), 0)
        FROM bale_barcodes_master
        WHERE barcode_prefix = %s
        FOR UPDATE
        """,
        (barcode_prefix,),
    )
    row = cursor.fetchone()
    max_serial = int(row[0]) if row and row[0] is not None else 0
    return max_serial + 1


def insert_bale_row(
    cursor,
    *,
    barcode_value: str,
    barcode_prefix: str,
    serial_no: int,
    generated_by: str,
) -> int:
    insert_sql = """
        INSERT INTO bale_barcodes_master
        (barcode_value, barcode_prefix, serial_no, barcode_status,
         generated_at, generated_by, used_at, used_in_ledger_id, remarks)
        VALUES (%s, %s, %s, 'AVAILABLE', NOW(), %s, NULL, NULL, NULL)
    """
    cursor.execute(
        insert_sql,
        (barcode_value, barcode_prefix, serial_no, generated_by),
    )
    return cursor.lastrowid


def generate_bale_barcodes(
    *,
    count: int,
    barcode_prefix: str,
    value_prefix: str,
    value_mode: str,
    serial_width: int,
    generated_by: str,
    output_dir: str,
    dry_run: bool,
    dry_run_images: bool,
    write_pdf: bool,
    pdf_filename: Optional[str],
    write_csv: bool,
) -> Tuple[List[dict], List[str]]:
    """
    Insert `count` rows and write PNGs. Returns (records, png_paths).
    Each record: barcode_id (if known), serial_no, barcode_value, png_path.
    """
    records: List[dict] = []
    png_paths: List[str] = []

    connection = None
    cursor = None
    try:
        connection = get_db_connection()
        cursor = connection.cursor()

        if dry_run:
            cursor.execute(
                """
                SELECT COALESCE(MAX(serial_no), 0)
                FROM bale_barcodes_master
                WHERE barcode_prefix = %s
                """,
                (barcode_prefix,),
            )
            row = cursor.fetchone()
            max_serial = int(row[0]) if row and row[0] is not None else 0
            start_serial = max_serial + 1
            cursor.close()
            cursor = None
            connection.close()
            connection = None

            for i in range(count):
                serial_no = start_serial + i
                if value_mode == "token":
                    barcode_value = build_barcode_value(
                        value_prefix, serial_no, mode="token", serial_width=serial_width
                    )
                else:
                    barcode_value = build_barcode_value(
                        value_prefix, serial_no, mode="serial", serial_width=serial_width
                    )
                path = ""
                if dry_run_images:
                    path = render_code128_png(barcode_value, output_dir)
                    png_paths.append(path)
                records.append(
                    {
                        "barcode_id": "",
                        "serial_no": serial_no,
                        "barcode_value": barcode_value,
                        "png_path": path,
                    }
                )
                print(f"[dry-run] would insert serial={serial_no} value={barcode_value}")
            if write_pdf and dry_run_images:
                pdf_path = create_barcode_pdf(records, output_dir, pdf_filename)
                print(f"Wrote PDF sheet: {pdf_path}")
            return records, png_paths

        connection.start_transaction()
        start_serial = get_next_serial_start(cursor, barcode_prefix)

        for i in range(count):
            max_attempts = 15
            attempt = 0
            inserted_id: Optional[int] = None
            serial_no = start_serial + i
            while attempt < max_attempts:
                attempt += 1
                if value_mode == "token":
                    barcode_value = build_barcode_value(
                        value_prefix, serial_no, mode="token", serial_width=serial_width
                    )
                else:
                    barcode_value = build_barcode_value(
                        value_prefix, serial_no, mode="serial", serial_width=serial_width
                    )
                try:
                    inserted_id = insert_bale_row(
                        cursor,
                        barcode_value=barcode_value,
                        barcode_prefix=barcode_prefix,
                        serial_no=serial_no,
                        generated_by=generated_by,
                    )
                    break
                except IntegrityError:
                    if value_mode != "token":
                        raise
                    # Rare collision on barcode_value for token mode; regenerate token.
                    continue

            if inserted_id is None:
                raise RuntimeError(
                    "Could not insert bale barcode after retries (duplicate barcode_value)."
                )

            path = render_code128_png(barcode_value, output_dir)
            png_paths.append(path)
            records.append(
                {
                    "barcode_id": str(inserted_id),
                    "serial_no": serial_no,
                    "barcode_value": barcode_value,
                    "png_path": path,
                }
            )
            print(f"Inserted id={inserted_id} serial={serial_no} value={barcode_value}")

        connection.commit()

        if write_csv and records:
            ts = datetime.now().strftime("%y%m%d_%H%M%S")
            csv_path = os.path.join(output_dir, f"bale_barcodes_{ts}.csv")
            fieldnames = ["barcode_id", "serial_no", "barcode_value", "png_path"]
            with open(csv_path, "w", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=fieldnames)
                w.writeheader()
                for r in records:
                    w.writerow(
                        {
                            "barcode_id": r["barcode_id"],
                            "serial_no": r["serial_no"],
                            "barcode_value": r["barcode_value"],
                            "png_path": r["png_path"],
                        }
                    )
            print(f"Wrote mapping CSV: {csv_path}")

        if write_pdf and records:
            pdf_path = create_barcode_pdf(records, output_dir, pdf_filename)
            print(f"Wrote PDF sheet: {pdf_path}")

        return records, png_paths

    except Error as e:
        if connection:
            connection.rollback()
        print(f"Database error: {e}", file=sys.stderr)
        raise
    finally:
        if cursor:
            cursor.close()
        if connection and connection.is_connected():
            connection.close()


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Generate bale barcodes (Code 128) and optional DB rows in bale_barcodes_master."
    )
    p.add_argument("--count", type=int, default=1, help="Number of barcodes to generate.")
    p.add_argument(
        "--barcode-prefix",
        default="BAL",
        help="DB column barcode_prefix (e.g. BAL).",
    )
    p.add_argument(
        "--value-prefix",
        default="OSG",
        help="Prefix encoded in barcode_value (e.g. OSG).",
    )
    p.add_argument(
        "--value-mode",
        choices=("serial", "token"),
        default="serial",
        help="serial: value_prefix + zero-padded serial; token: value_prefix + random base36 (unique scan payload).",
    )
    p.add_argument(
        "--serial-width",
        type=int,
        default=6,
        help="Zero-pad width for serial mode (default 6).",
    )
    p.add_argument(
        "--generated-by",
        default="system",
        help="Value for generated_by column.",
    )
    p.add_argument(
        "--output-dir",
        default=None,
        help="Directory for PNG (and CSV). Defaults to Downloads.",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Do not INSERT; still reads next serial from DB and prints planned rows.",
    )
    p.add_argument(
        "--dry-run-images",
        action="store_true",
        help="With --dry-run, also write PNG previews (default dry-run is print-only).",
    )
    p.add_argument(
        "--csv",
        action="store_true",
        help="Write bale_barcodes_<timestamp>.csv mapping in output dir (skipped in dry-run).",
    )
    p.add_argument(
        "--pdf",
        action="store_true",
        help="Write a PDF sheet with 3 barcodes per row.",
    )
    p.add_argument(
        "--pdf-filename",
        default=None,
        help="Optional custom PDF filename.",
    )
    return p.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    if args.count < 1:
        print("--count must be >= 1", file=sys.stderr)
        return 2

    output_dir = args.output_dir or get_downloads_folder()
    Path(output_dir).mkdir(parents=True, exist_ok=True)

    dry_run_images = bool(args.dry_run_images)
    if dry_run_images and not args.dry_run:
        print(
            "Warning: --dry-run-images only applies with --dry-run; ignoring.",
            file=sys.stderr,
        )
        dry_run_images = False

    if args.pdf and args.dry_run and not dry_run_images:
        print(
            "Warning: --pdf with --dry-run needs --dry-run-images; enabling preview images.",
            file=sys.stderr,
        )
        dry_run_images = True

    generate_bale_barcodes(
        count=args.count,
        barcode_prefix=args.barcode_prefix,
        value_prefix=args.value_prefix,
        value_mode=args.value_mode,
        serial_width=args.serial_width,
        generated_by=args.generated_by,
        output_dir=output_dir,
        dry_run=args.dry_run,
        dry_run_images=dry_run_images,
        write_pdf=args.pdf,
        pdf_filename=args.pdf_filename,
        write_csv=args.csv,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
