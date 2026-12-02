"""
Simple Barcode Generator using python-barcode library.

This module provides functionality to generate unique barcodes with OSG prefix.
"""

from barcode import Code128
from barcode.writer import ImageWriter
import os
import uuid
import random
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Optional, List
import csv
import mysql.connector
from mysql.connector import Error
from reportlab.graphics import renderPDF
from reportlab.graphics.barcode import qr
from reportlab.graphics.shapes import Drawing
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas


def load_env_file(env_filename: str = ".env") -> None:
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

# Database Configuration - Use environment variables for security
DB_CONFIG = {
    'host': os.getenv('MYSQL_HOST', '1.7.139.173'),
    'user': os.getenv('MYSQL_USER', 'OSGCORER'),
    'password': os.getenv('MYSQL_PASSWORD', 'OSG@9123'),
    'database': os.getenv('MYSQL_DB', 'osg_database_testing'),
    'port': int(os.getenv('MYSQL_PORT', 3306)),
    'charset': 'utf8mb4',
    'collation': 'utf8mb4_unicode_ci'
}

PDF_PAGE_SIZE = A4
PDF_MARGIN_X = 24
PDF_MARGIN_Y = 24
PDF_COLUMNS = 3
PDF_QR_SIZE = 90
PDF_LABEL_GAP = 10
PDF_CELL_HEIGHT = 120


def to_base36(number: int) -> str:
    """
    Convert integer to uppercase base36 string.
    """
    if number == 0:
        return "0"
    alphabet = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    digits = []
    while number > 0:
        number, remainder = divmod(number, 36)
        digits.append(alphabet[remainder])
    return "".join(reversed(digits))


def get_db_connection():
    """
    Create and return a MySQL database connection.

    Returns:
        mysql.connector.connection.MySQLConnection: Database connection object.

    Raises:
        Error: If connection fails.
    """
    try:
        connection = mysql.connector.connect(**DB_CONFIG)
        return connection
    except Error as e:
        print(f"Error connecting to MySQL: {e}")
        raise


def resolve_insert_definition(cursor) -> tuple[str, List[str]]:
    cursor.execute("SHOW COLUMNS FROM barcode_master_table")
    available_columns = {row[0] for row in cursor.fetchall()}

    columns: List[str] = ["barcode_id", "bagtype", "is_active"]

    in_use_candidates = ["in_use", "is_in_use", "inuse"]
    selected_in_use = next((col for col in in_use_candidates if col in available_columns), None)
    if selected_in_use:
        columns.append(selected_in_use)

    if "current_cycle_id" in available_columns:
        columns.append("current_cycle_id")
    if "created_at" in available_columns:
        columns.append("created_at")

    placeholders = ", ".join(["%s"] * len(columns))
    query = f"INSERT INTO barcode_master_table ({', '.join(columns)}) VALUES ({placeholders})"
    return query, columns


def build_insert_values(
    insert_columns: List[str],
    barcode_id: str,
    bagtype: str,
) -> tuple:
    values = []
    for column in insert_columns:
        if column == "barcode_id":
            values.append(barcode_id)
        elif column == "bagtype":
            values.append(bagtype)
        elif column == "is_active":
            values.append(1)
        elif column in {"in_use", "is_in_use", "inuse"}:
            values.append(0)
        elif column == "current_cycle_id":
            values.append(None)
        elif column == "created_at":
            values.append(datetime.now())
        else:
            values.append(None)
    return tuple(values)


def save_barcode_to_db(
    barcode_id: str,
    bagtype: str,
    is_active: int = 1,
    in_use: int = 0,
    current_cycle_id: Optional[int] = None,
) -> Optional[int]:
    """
    Save a generated barcode to the barcode_master_table.

    Args:
        barcode_id: The generated barcode identifier (varchar(64)).
        bagtype: The bag type identifier (varchar(50)). Must be one of: "B2B", "B2C", "BAIL".
        is_active: Active status (1 for active, 0 for inactive). Default is 1.
        in_use: Whether barcode is currently in use (1/0). Default is 0.
        current_cycle_id: Current cycle reference or None.

    Returns:
        Optional[int]: The ID of the inserted record, or None if insertion fails.
    """
    connection = None
    cursor = None
    try:
        # Validate bagtype
        valid_bagtypes = ["B2B", "B2C", "BAIL"]
        if bagtype not in valid_bagtypes:
            raise ValueError(f"bagtype must be one of {valid_bagtypes}, got: {bagtype}")

        connection = get_db_connection()
        cursor = connection.cursor()

        insert_query, insert_columns = resolve_insert_definition(cursor)
        insert_values = list(build_insert_values(insert_columns, barcode_id, bagtype))
        for index, column in enumerate(insert_columns):
            if column == "is_active":
                insert_values[index] = is_active
            elif column in {"in_use", "is_in_use", "inuse"}:
                insert_values[index] = in_use
            elif column == "current_cycle_id":
                insert_values[index] = current_cycle_id

        cursor.execute(insert_query, tuple(insert_values))
        connection.commit()

        # Get the inserted record ID
        record_id = cursor.lastrowid
        print(f"Saved barcode '{barcode_id}' to database with ID: {record_id}")

        return record_id

    except Error as e:
        print(f"Error saving barcode to database: {e}")
        if connection:
            connection.rollback()
        return None

    finally:
        if cursor:
            cursor.close()
        if connection and connection.is_connected():
            connection.close()


def get_downloads_folder() -> str:
    """
    Get the Downloads folder path for the current user.

    Returns:
        str: Path to the Downloads folder.
    """
    home = Path.home()
    downloads = home / "Downloads"
    return str(downloads)


def generate_unique_barcode(
    prefix: str = "OSG",
    output_dir: Optional[str] = None,
    use_timestamp: bool = True,
    bagtype: str = "B2B",
    save_to_db: bool = True,
) -> tuple[str, str]:
    """
    Generate a unique barcode with automatic unique identifier.

    Args:
        prefix: Prefix for the barcode data. Default is "Nit".
               Set to empty string "" to disable prefix.
        output_dir: Directory to save the barcode image. 
                   If None, defaults to Downloads folder.
        use_timestamp: If True, uses timestamp for uniqueness. If False, uses UUID.
        bagtype: Bag type for database record. Must be one of: "B2B", "B2C", "BAIL". Default is "B2B".
        save_to_db: If True, saves barcode to database. Default is True.

    Returns:
        tuple[str, str]: A tuple containing (barcode_data, output_path).

    Example:
        >>> data, path = generate_unique_barcode(bagtype="B2C")
        >>> print(f"Generated barcode: {data} at {path}")
    """
    # Use Downloads folder by default
    if output_dir is None:
        output_dir = get_downloads_folder()
    
    os.makedirs(output_dir, exist_ok=True)

    # Generate unique token and retry on DB uniqueness conflicts.
    max_attempts = 10
    attempt = 0
    barcode_data = ""
    db_saved = not save_to_db
    while attempt < max_attempts:
        attempt += 1

        # Generate a fixed 5-character base36 identifier for compact tokens.
        # Final format with default prefix becomes OSGXXXXX (8 chars total).
        if use_timestamp:
            unique_id = to_base36(random.randint(0, (36 ** 5) - 1)).zfill(5)
        else:
            unique_id = to_base36(uuid.uuid4().int % (36 ** 5)).zfill(5)

        # Create barcode data
        barcode_data = f"{prefix}{unique_id}" if prefix else unique_id

        if not save_to_db:
            break

        insert_id = save_barcode_to_db(barcode_data, bagtype=bagtype, is_active=1)
        if insert_id is not None:
            db_saved = True
            break

    if not db_saved:
        raise RuntimeError("Could not generate a unique barcode token after multiple attempts.")

    # Generate barcode with lower density for better scanner reliability.
    writer = ImageWriter()
    writer.set_options({
        'module_width': 0.30,   # wider bars -> easier decoding
        'module_height': 14.0,  # taller bars improve scan angle tolerance
        # Keep human-readable text only in PDF, avoid duplicate labels.
        'write_text': False,
        'font_size': 0,
        'quiet_zone': 6.0,      # larger margins required by many scanners
        'text_distance': 2.0,
    })
    code = Code128(barcode_data, writer=writer)
    output_path = os.path.join(output_dir, f"barcode_{barcode_data}.png")
    
    # Remove extension from path (save method automatically adds .png)
    save_path = output_path
    if save_path.endswith(".png"):
        save_path = save_path[:-4]
    
    # Generate and save barcode
    code.save(os.path.join(output_dir, os.path.basename(save_path)))
    
    # Return the full path with extension
    final_path = os.path.join(output_dir, os.path.basename(save_path) + ".png")

    return barcode_data, final_path


def generate_unique_barcode_value(
    prefix: str = "OSG",
    use_timestamp: bool = True,
    bagtype: str = "B2B",
    save_to_db: bool = True,
) -> str:
    """
    Generate only the unique barcode value without writing a PNG file.
    """
    max_attempts = 10
    attempt = 0
    barcode_data = ""
    db_saved = not save_to_db

    while attempt < max_attempts:
        attempt += 1
        if use_timestamp:
            unique_id = to_base36(random.randint(0, (36 ** 5) - 1)).zfill(5)
        else:
            unique_id = to_base36(uuid.uuid4().int % (36 ** 5)).zfill(5)

        barcode_data = f"{prefix}{unique_id}" if prefix else unique_id

        if not save_to_db:
            return barcode_data

        insert_id = save_barcode_to_db(barcode_data, bagtype=bagtype, is_active=1)
        if insert_id is not None:
            db_saved = True
            break

    if not db_saved:
        raise RuntimeError("Could not generate a unique barcode token after multiple attempts.")

    return barcode_data


def get_a4_barcode_capacity() -> int:
    """
    Return how many QR cells fit on one A4 page.
    """
    _, page_height = PDF_PAGE_SIZE
    usable_height = page_height - (2 * PDF_MARGIN_Y)
    rows = max(1, int(usable_height // PDF_CELL_HEIGHT))
    return rows * PDF_COLUMNS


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
    pdf_filename: Optional[str] = None,
    title: Optional[str] = None,
) -> str:
    """
    Create a multi-page A4 PDF with QR codes laid out in a 3-column grid.
    """
    downloads_folder = get_downloads_folder()
    if pdf_filename is None:
        timestamp = datetime.now().strftime("%y%m%d_%H%M%S")
        pdf_filename = f"barcodes_b2b_{timestamp}.pdf"

    pdf_path = os.path.join(downloads_folder, pdf_filename)
    page_width, page_height = PDF_PAGE_SIZE
    usable_width = page_width - (2 * PDF_MARGIN_X)
    column_width = usable_width / PDF_COLUMNS
    rows_per_page = max(1, int((page_height - (2 * PDF_MARGIN_Y)) // PDF_CELL_HEIGHT))

    pdf = canvas.Canvas(pdf_path, pagesize=PDF_PAGE_SIZE)

    if title:
        pdf.setFont("Helvetica-Bold", 11)
        pdf.drawString(PDF_MARGIN_X, page_height - PDF_MARGIN_Y + 4, title)

    cells_per_page = rows_per_page * PDF_COLUMNS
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


def create_barcodes_zip(barcode_paths: List[str], zip_filename: Optional[str] = None) -> str:
    """
    Create a ZIP file containing all barcode PNG files.

    Args:
        barcode_paths: List of file paths to barcode PNG files.
        zip_filename: Name of the ZIP file. If None, generates a timestamped name.

    Returns:
        str: Path to the created ZIP file.
    """
    downloads_folder = get_downloads_folder()
    
    # Generate ZIP filename if not provided
    if zip_filename is None:
        timestamp = datetime.now().strftime("%y%m%d_%H%M%S")
        zip_filename = f"barcodes_{timestamp}.zip"
    
    zip_path = os.path.join(downloads_folder, zip_filename)
    
    # Create ZIP file and add all barcode images
    with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zipf:
        for barcode_path in barcode_paths:
            if os.path.exists(barcode_path):
                # Add file to ZIP with just the filename (not full path)
                zipf.write(barcode_path, os.path.basename(barcode_path))
    
    return zip_path


def generate_long_alphanumeric(length: int = 40) -> str:
    """
    Generate a long alphanumeric value for business/reference data.

    Args:
        length: Length of the generated string.

    Returns:
        str: Random uppercase alphanumeric string.
    """
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    return "".join(random.choice(alphabet) for _ in range(length))


def save_barcode_mapping_csv(
    records: List[dict],
    csv_filename: Optional[str] = None,
) -> str:
    """
    Save barcode-token to long-data mappings in a CSV file.

    Args:
        records: List of dicts with token mapping data.
        csv_filename: Optional custom filename.

    Returns:
        str: Path of generated CSV file.
    """
    downloads_folder = get_downloads_folder()

    if csv_filename is None:
        timestamp = datetime.now().strftime("%y%m%d_%H%M%S")
        csv_filename = f"barcode_mapping_{timestamp}.csv"

    csv_path = os.path.join(downloads_folder, csv_filename)
    fieldnames = [
        "batch_id",
        "generated_at",
        "category_label",
        "prefix",
        "bagtype",
        "barcode_token",
        "long_alphanumeric_data",
    ]

    with open(csv_path, "w", newline="", encoding="utf-8") as csv_file:
        writer = csv.DictWriter(csv_file, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(records)

    return csv_path


def generate_batch_records(
    label: str,
    prefix: str,
    bagtype: str,
    count: int,
    batch_id: str,
    save_to_db: bool = True,
    chunk_size: int = 100,
    use_timestamp: bool = True,
) -> List[dict]:
    """
    Generate barcode records in batch and insert to DB in commit chunks.
    """
    if count <= 0:
        return []

    valid_bagtypes = ["B2B", "B2C", "BAIL"]
    if bagtype not in valid_bagtypes:
        raise ValueError(f"bagtype must be one of {valid_bagtypes}, got: {bagtype}")

    records: List[dict] = []
    generated_tokens = set()
    generated_at = datetime.now().isoformat(timespec="seconds")
    pending_inserts = 0

    connection = None
    cursor = None
    insert_query = None
    insert_columns: List[str] = []
    if save_to_db:
        connection = get_db_connection()
        cursor = connection.cursor()
        insert_query, insert_columns = resolve_insert_definition(cursor)

    try:
        while len(records) < count:
            if use_timestamp:
                unique_id = to_base36(random.randint(0, (36 ** 5) - 1)).zfill(5)
            else:
                unique_id = to_base36(uuid.uuid4().int % (36 ** 5)).zfill(5)
            token = f"{prefix}{unique_id}" if prefix else unique_id

            if token in generated_tokens:
                print(f"[{label}] Collision in current batch for token {token}; retrying.")
                continue

            if save_to_db and cursor is not None and insert_query is not None:
                try:
                    cursor.execute(
                        insert_query,
                        build_insert_values(insert_columns, token, bagtype),
                    )
                    pending_inserts += 1
                    if pending_inserts >= chunk_size and connection is not None:
                        connection.commit()
                        pending_inserts = 0
                except Error as db_error:
                    db_message = str(db_error).lower()
                    if "duplicate" in db_message or "1062" in db_message:
                        print(f"[{label}] DB duplicate for token {token}; regenerating.")
                        continue
                    print(f"[{label}] DB insert failed for token {token}: {db_error}. Retrying with a new token.")
                    continue

            generated_tokens.add(token)
            records.append(
                {
                    "batch_id": batch_id,
                    "generated_at": generated_at,
                    "category_label": label,
                    "prefix": prefix,
                    "bagtype": bagtype,
                    "barcode_token": token,
                    "long_alphanumeric_data": generate_long_alphanumeric(length=40),
                }
            )

            if len(records) % 25 == 0 or len(records) == count:
                print(f"[{label}] Generated {len(records)}/{count} barcodes...")

        if save_to_db and connection is not None and pending_inserts > 0:
            connection.commit()

        return records
    finally:
        if cursor:
            cursor.close()
        if connection and connection.is_connected():
            connection.close()


if __name__ == "__main__":
    # Explicit category mapping so business labels stay decoupled from DB values.
    # Bale currently maps to bagtype=BAIL by convention.
    category_plan = [
        {"label": "OSG", "prefix": "OSG", "bagtype": "B2B", "count": 2000},
    ]

    timestamp = datetime.now().strftime("%y%m%d_%H%M%S")
    batch_id = f"BATCH_{timestamp}"
    all_records: List[dict] = []
    print(f"Starting batch generation: {batch_id}")
    print("=" * 60)

    for category in category_plan:
        label = category["label"]
        prefix = category["prefix"]
        bagtype = category["bagtype"]
        count = category["count"]

        print(f"Generating {count} barcodes for {label} (prefix={prefix}, bagtype={bagtype})...")
        records = generate_batch_records(
            label=label,
            prefix=prefix,
            bagtype=bagtype,
            count=count,
            batch_id=batch_id,
            save_to_db=True,
            chunk_size=100,
            use_timestamp=True,
        )
        all_records.extend(records)

        values = [record["barcode_token"] for record in records]
        pdf_name = f"barcodes_b2b_qr_{count}_{timestamp}.pdf"
        pdf_path = create_a4_barcode_pdf(
            values,
            pdf_filename=pdf_name,
            title=f"B2B QR | batch={batch_id} | total={count}",
        )
        print(f"[{label}] PDF generated: {pdf_path}")
        print("-" * 60)

    csv_name = f"barcode_mapping_{batch_id}.csv"
    csv_path = save_barcode_mapping_csv(all_records, csv_filename=csv_name)

    print("=" * 60)
    print(f"Batch complete: {batch_id}")
    print(f"Total generated records: {len(all_records)}")
    print(f"Mapping CSV: {csv_path}")
