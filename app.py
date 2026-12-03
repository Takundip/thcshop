import hmac
import json
import logging
import os
import re
import secrets
import smtplib
import sqlite3
import ssl
import uuid
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from email.message import EmailMessage
from pathlib import Path

import pycountry

from flask import (
    Flask,
    abort,
    current_app,
    flash,
    g,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.utils import secure_filename


ALLOWED_MEDIA = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".mp4", ".webm"}
EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
COUNTRIES = tuple(
    sorted(
        ((country.alpha_2, country.name) for country in pycountry.countries),
        key=lambda country: country[1],
    )
)
US_STATES = (
    ("AL", "Alabama"),
    ("AK", "Alaska"),
    ("AZ", "Arizona"),
    ("AR", "Arkansas"),
    ("CA", "California"),
    ("CO", "Colorado"),
    ("CT", "Connecticut"),
    ("DE", "Delaware"),
    ("FL", "Florida"),
    ("GA", "Georgia"),
    ("HI", "Hawaii"),
    ("ID", "Idaho"),
    ("IL", "Illinois"),
    ("IN", "Indiana"),
    ("IA", "Iowa"),
    ("KS", "Kansas"),
    ("KY", "Kentucky"),
    ("LA", "Louisiana"),
    ("ME", "Maine"),
    ("MD", "Maryland"),
    ("MA", "Massachusetts"),
    ("MI", "Michigan"),
    ("MN", "Minnesota"),
    ("MS", "Mississippi"),
    ("MO", "Missouri"),
    ("MT", "Montana"),
    ("NE", "Nebraska"),
    ("NV", "Nevada"),
    ("NH", "New Hampshire"),
    ("NJ", "New Jersey"),
    ("NM", "New Mexico"),
    ("NY", "New York"),
    ("NC", "North Carolina"),
    ("ND", "North Dakota"),
    ("OH", "Ohio"),
    ("OK", "Oklahoma"),
    ("OR", "Oregon"),
    ("PA", "Pennsylvania"),
    ("RI", "Rhode Island"),
    ("SC", "South Carolina"),
    ("SD", "South Dakota"),
    ("TN", "Tennessee"),
    ("TX", "Texas"),
    ("UT", "Utah"),
    ("VT", "Vermont"),
    ("VA", "Virginia"),
    ("WA", "Washington"),
    ("WV", "West Virginia"),
    ("WI", "Wisconsin"),
    ("WY", "Wyoming"),
)
PAYMENT_METHODS = (
    "Apple Pay",
    "Crypto currency",
    "Cash App",
    "Chime",
    "Venmo",
    "PayPal",
)


def create_app(test_config=None):
    app = Flask(__name__)
    app.config.from_mapping(
        SECRET_KEY=os.environ.get("SECRET_KEY"),
        DATABASE=os.environ.get("DATABASE_PATH", str(Path(app.root_path) / "store.db")),
        UPLOAD_FOLDER=str(Path(app.root_path) / "static" / "uploads"),
        MAX_CONTENT_LENGTH=16 * 1024 * 1024,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "").lower() == "true",
    )
    if test_config:
        app.config.update(test_config)
    if not app.config["SECRET_KEY"]:
        app.config["SECRET_KEY"] = secrets.token_hex(32)
        app.logger.warning("SECRET_KEY is not set; sessions will reset when the app restarts.")

    Path(app.config["UPLOAD_FOLDER"]).mkdir(parents=True, exist_ok=True)
    initialize_database(app)

    @app.before_request
    def protect_posts():
        if request.method == "POST":
            submitted = request.form.get("csrf_token", "")
            expected = session.get("csrf_token", "")
            if not expected or not hmac.compare_digest(submitted, expected):
                abort(400, description="The form expired. Reload the page and try again.")

    @app.context_processor
    def template_helpers():
        session.setdefault("csrf_token", secrets.token_urlsafe(32))
        return {
            "csrf_token": session["csrf_token"],
            "telegram_url": os.environ.get("TELEGRAM_URL", ""),
            "tiktok_url": os.environ.get("TIKTOK_URL", ""),
            "money": format_money,
            "cart_count": cart_item_count(),
        }

    @app.teardown_appcontext
    def close_database(_error=None):
        connection = g.pop("db", None)
        if connection is not None:
            connection.close()

    @app.get("/")
    def index():
        rows = get_db().execute(
            "SELECT id, name, description, price_cents, media_filename FROM products ORDER BY id DESC"
        ).fetchall()
        products = []
        for row in rows:
            product = dict(row)
            product["media_gallery"] = get_product_media(row["id"], row["media_filename"])
            products.append(product)
        return render_template("index.html", products=products)

    @app.post("/cart/add/<int:product_id>")
    def add_to_cart(product_id):
        product = get_db().execute(
            "SELECT id FROM products WHERE id = ?", (product_id,)
        ).fetchone()
        if product is None:
            abort(404)
        cart = session.setdefault("cart", {})
        key = str(product_id)
        cart[key] = min(int(cart.get(key, 0)) + 1, 99)
        session["cart"] = cart
        flash("Added to your cart.", "success")
        return redirect(url_for("index"))

    @app.get("/cart")
    def cart():
        items = cart_items()
        return render_template(
            "cart.html",
            items=items,
            total=sum(item["price_cents"] * item["quantity"] for item in items),
            countries=COUNTRIES,
            us_states=US_STATES,
            payment_methods=PAYMENT_METHODS,
        )

    @app.post("/cart/update/<int:product_id>")
    def update_cart(product_id):
        quantity = request.form.get("quantity", type=int)
        cart = session.get("cart", {})
        key = str(product_id)
        if key in cart:
            if quantity is None or quantity < 1:
                cart.pop(key, None)
            else:
                cart[key] = min(quantity, 99)
        session["cart"] = cart
        return redirect(url_for("cart"))

    @app.post("/cart/remove/<int:product_id>")
    def remove_from_cart(product_id):
        cart = session.get("cart", {})
        cart.pop(str(product_id), None)
        session["cart"] = cart
        return redirect(url_for("cart"))

    @app.route("/checkout", methods=["GET", "POST"])
    def checkout():
        items = cart_items()
        if not items:
            flash("Your cart is empty.", "info")
            return redirect(url_for("cart"))
        if request.method == "GET":
            return redirect(url_for("cart"))

        values = {
            field: request.form.get(field, "").strip()
            for field in (
                "first_name",
                "last_name",
                "country",
                "street_address",
                "state",
                "zip_code",
                "phone",
                "email",
                "payment_method",
            )
        }
        required_fields = (
            "first_name",
            "last_name",
            "country",
            "street_address",
            "zip_code",
            "phone",
            "email",
            "payment_method",
        )
        country_codes = {code for code, _name in COUNTRIES}
        state_codes = {code for code, _name in US_STATES}
        field_limits = {
            "first_name": 100,
            "last_name": 100,
            "street_address": 250,
            "zip_code": 20,
            "phone": 40,
        }
        invalid = (
            any(not values[field] for field in required_fields)
            or any(len(values[field]) > limit for field, limit in field_limits.items())
            or values["country"] not in country_codes
            or values["payment_method"] not in PAYMENT_METHODS
            or (values["country"] == "US" and values["state"] not in state_codes)
            or (values["country"] != "US" and bool(values["state"]))
            or len(values["email"]) > 254
            or not EMAIL_PATTERN.fullmatch(values["email"])
        )
        if invalid:
            flash("Check the billing details and payment method, then try again.", "error")
            return (
                render_template(
                    "cart.html",
                    items=items,
                    total=sum(item["price_cents"] * item["quantity"] for item in items),
                    countries=COUNTRIES,
                    us_states=US_STATES,
                    payment_methods=PAYMENT_METHODS,
                ),
                400,
            )
        customer_email = request.form.get("email", "").strip()

        order_id = uuid.uuid4().hex[:12].upper()
        total_cents = sum(item["price_cents"] * item["quantity"] for item in items)
        order_items = [
            {
                "name": item["name"],
                "quantity": item["quantity"],
                "unit_price_cents": item["price_cents"],
            }
            for item in items
        ]
        connection = get_db()
        connection.execute(
            "INSERT INTO orders (order_id, total_cents, items_json) VALUES (?, ?, ?)",
            (order_id, total_cents, json.dumps(order_items)),
        )
        connection.commit()
        session["cart"] = {}

        email_status = send_order_emails(
            app, order_id, order_items, total_cents, customer_email
        )
        if email_status == "sent":
            flash("Order recorded. A non-sensitive order summary was emailed.", "success")
        elif email_status == "not_configured":
            flash("Order recorded. Email receipts are not configured on this server.", "info")
        else:
            flash("Order recorded, but email delivery failed. Please contact the store.", "error")
        return render_template("order_complete.html", order_id=order_id)

    @app.route("/admin/login", methods=["GET", "POST"])
    def admin_login():
        admin_username = os.environ.get("ADMIN_USERNAME", "")
        admin_password = os.environ.get("ADMIN_PASSWORD", "")
        if not admin_username or not admin_password:
            abort(
                503,
                description="Set ADMIN_USERNAME and ADMIN_PASSWORD in the server environment to enable the admin panel.",
            )
        if request.method == "POST":
            username = request.form.get("username", "")
            password = request.form.get("password", "")
            username_matches = hmac.compare_digest(username, admin_username)
            password_matches = hmac.compare_digest(password, admin_password)
            if username_matches and password_matches:
                session.clear()
                session["is_admin"] = True
                return redirect(url_for("admin_products"))
            flash("Incorrect username or password.", "error")
        return render_template("admin_login.html")

    @app.post("/admin/logout")
    @admin_required
    def admin_logout():
        session.pop("is_admin", None)
        return redirect(url_for("index"))

    @app.get("/admin")
    @admin_required
    def admin_products():
        products = get_db().execute(
            "SELECT id, name, description, price_cents, media_filename FROM products ORDER BY id DESC"
        ).fetchall()
        return render_template("admin_products.html", products=products)

    @app.route("/admin/products/new", methods=["GET", "POST"])
    @admin_required
    def create_product():
        if request.method == "POST":
            result = save_product()
            if result is None:
                return redirect(url_for("admin_products"))
        return render_template("product_form.html", product=None, existing_media=[])

    @app.route("/admin/products/<int:product_id>/edit", methods=["GET", "POST"])
    @admin_required
    def edit_product(product_id):
        product = get_db().execute(
            "SELECT * FROM products WHERE id = ?", (product_id,)
        ).fetchone()
        if product is None:
            abort(404)
        if request.method == "POST":
            result = save_product(product)
            if result is None:
                return redirect(url_for("admin_products"))
        return render_template(
            "product_form.html",
            product=product,
            existing_media=get_product_media(product_id, product["media_filename"]),
        )

    @app.post("/admin/products/<int:product_id>/delete")
    @admin_required
    def delete_product(product_id):
        product = get_db().execute(
            "SELECT media_filename FROM products WHERE id = ?", (product_id,)
        ).fetchone()
        if product is None:
            abort(404)
        media_filenames = get_product_media(product_id, product["media_filename"])
        get_db().execute("DELETE FROM products WHERE id = ?", (product_id,))
        get_db().commit()
        for filename in media_filenames:
            media_path = Path(app.config["UPLOAD_FOLDER"]) / Path(filename).name
            if media_path.is_file():
                media_path.unlink()
        flash("Product deleted.", "success")
        return redirect(url_for("admin_products"))

    def save_product(existing=None):
        name = request.form.get("name", "").strip()
        description = request.form.get("description", "").strip()
        try:
            price = Decimal(request.form.get("price", "")).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            price_cents = int(price * 100)
        except (InvalidOperation, ValueError):
            price_cents = -1
        if (
            not name
            or len(name) > 120
            or len(description) > 5000
            or price_cents < 1
            or price_cents > 10_000_000_000
        ):
            flash("Enter a name, a price greater than zero, and a description under 5,000 characters.", "error")
            return False

        uploaded_files = [
            upload for upload in request.files.getlist("media") if upload.filename
        ]
        if len(uploaded_files) > 8:
            flash("Upload up to 8 product photos or videos.", "error")
            return False
        extensions = [
            Path(secure_filename(upload.filename)).suffix.lower()
            for upload in uploaded_files
        ]
        if any(extension not in ALLOWED_MEDIA for extension in extensions):
            flash("Upload images (JPG, PNG, WEBP, GIF) or videos (MP4, WEBM).", "error")
            return False

        media_filename = existing["media_filename"] if existing else None
        old_filenames = (
            get_product_media(existing["id"], media_filename) if existing else []
        )
        gallery_filenames = []
        if existing:
            gallery_filenames = old_filenames[1:]
        new_filenames = []
        for upload, extension in zip(uploaded_files, extensions):
            filename = f"{uuid.uuid4().hex}{extension}"
            upload.save(Path(app.config["UPLOAD_FOLDER"]) / filename)
            new_filenames.append(filename)
        if new_filenames:
            media_filename = new_filenames[0]
            gallery_filenames = new_filenames[1:]

        connection = get_db()
        if existing:
            connection.execute(
                """UPDATE products SET name = ?, description = ?, price_cents = ?,
                   media_filename = ?, gallery_json = ? WHERE id = ?""",
                (
                    name,
                    description,
                    price_cents,
                    media_filename,
                    json.dumps(gallery_filenames),
                    existing["id"],
                ),
            )
        else:
            connection.execute(
                """INSERT INTO products
                   (name, description, price_cents, media_filename, gallery_json)
                   VALUES (?, ?, ?, ?, ?)""",
                (name, description, price_cents, media_filename, json.dumps(gallery_filenames)),
            )
        connection.commit()
        if new_filenames and existing:
            for filename in old_filenames:
                old_path = Path(app.config["UPLOAD_FOLDER"]) / Path(filename).name
                if old_path.is_file():
                    old_path.unlink()
        flash("Product saved and visible in the shop.", "success")
        return None

    return app


def admin_required(view):
    from functools import wraps

    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("is_admin"):
            return redirect(url_for("admin_login"))
        return view(*args, **kwargs)

    return wrapped


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(current_app.config["DATABASE"])
        g.db.row_factory = sqlite3.Row
    return g.db


def initialize_database(app):
    connection = sqlite3.connect(app.config["DATABASE"])
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            description TEXT NOT NULL,
            price_cents INTEGER NOT NULL CHECK (price_cents > 0),
            media_filename TEXT,
            gallery_json TEXT NOT NULL DEFAULT '[]'
        );
        CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            total_cents INTEGER NOT NULL,
            items_json TEXT NOT NULL
        );
        """
    )
    product_columns = {
        row[1] for row in connection.execute("PRAGMA table_info(products)").fetchall()
    }
    if "gallery_json" not in product_columns:
        connection.execute(
            "ALTER TABLE products ADD COLUMN gallery_json TEXT NOT NULL DEFAULT '[]'"
        )
    connection.close()


def get_product_media(product_id, primary_filename):
    rows = get_db().execute(
        "SELECT gallery_json FROM products WHERE id = ?", (product_id,)
    ).fetchone()
    gallery_filenames = json.loads(rows["gallery_json"]) if rows else []
    filenames = ([primary_filename] if primary_filename else []) + gallery_filenames
    return list(dict.fromkeys(filenames))


def cart_items():
    cart = session.get("cart", {})
    ids = []
    for key in cart:
        if key.isdigit():
            ids.append(int(key))
    if not ids:
        return []
    placeholders = ",".join("?" for _ in ids)
    rows = get_db().execute(
        f"SELECT id, name, price_cents, media_filename FROM products WHERE id IN ({placeholders})",
        ids,
    ).fetchall()
    by_id = {row["id"]: row for row in rows}
    items = []
    for key, quantity in cart.items():
        product = by_id.get(int(key)) if key.isdigit() else None
        if product is not None:
            items.append({**dict(product), "quantity": max(1, min(int(quantity), 99))})
    return items


def cart_total():
    return sum(item["price_cents"] * item["quantity"] for item in cart_items())


def cart_item_count():
    return sum(item["quantity"] for item in cart_items())


def format_money(cents):
    return f"${cents / 100:,.2f}"


def send_order_emails(app, order_id, items, total_cents, customer_email):
    host = os.environ.get("SMTP_HOST")
    username = os.environ.get("SMTP_USERNAME")
    password = os.environ.get("SMTP_PASSWORD")
    sender = os.environ.get("SMTP_FROM")
    merchant_email = os.environ.get("STORE_OWNER_EMAIL")
    if not all((host, username, password, sender, merchant_email)):
        return "not_configured"

    lines = [f"Order {order_id}", "", "Items:"]
    lines.extend(
        f"- {item['name']} x {item['quantity']} — {format_money(item['unit_price_cents'] * item['quantity'])}"
        for item in items
    )
    lines.extend(["", f"Total: {format_money(total_cents)}", "", "No payment information is included."])
    body = "\n".join(lines)
    try:
        context = ssl.create_default_context()
        with smtplib.SMTP_SSL(host, int(os.environ.get("SMTP_PORT", "465")), context=context, timeout=10) as smtp:
            smtp.login(username, password)
            for recipient, subject in (
                (customer_email, f"Order {order_id} receipt"),
                (merchant_email, f"New order {order_id}"),
            ):
                message = EmailMessage()
                message["Subject"] = subject
                message["From"] = sender
                message["To"] = recipient
                message.set_content(body)
                smtp.send_message(message)
    except (OSError, smtplib.SMTPException, ValueError):
        app.logger.exception("Failed to send order email for %s", order_id)
        return "failed"
    return "sent"


app = create_app()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    app.run(debug=os.environ.get("FLASK_DEBUG", "").lower() == "true")
