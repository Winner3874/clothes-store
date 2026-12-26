
import os
import sqlite3
import time
import unicodedata
from difflib import SequenceMatcher
from pathlib import Path

try:
    from pypinyin import lazy_pinyin
except ImportError:
    lazy_pinyin = None

# 資料庫檔案放在目前專案的根目錄
DB_PATH = Path(
    os.environ.get(
        "SQLITE_DB_PATH",
        str(Path(__file__).resolve().parent / "store.db"),
    )
).expanduser().resolve()


# 第一次建立資料庫時使用的範例商品
INITIAL_PRODUCTS = [
    ("經典白襯衫", 1280, "採用舒適透氣的棉質布料，適合日常穿搭。", "👔", "上衣"),
    ("休閒直筒長褲", 1680, "俐落直筒剪裁，搭配襯衫或 T 恤都合適。", "👖", "褲裝"),
    ("輕量連帽外套", 2280, "輕量防風設計，適合換季與戶外活動。", "🧥", "外套"),
    ("帆布日常托特包", 880, "耐用帆布材質，日常收納輕鬆有型。", "👜", "配件"),
]


def get_connection():
    # SQLite has a single writer. Wait briefly for short transactions rather
    # than failing immediately when concurrent requests are writing.
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def init_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    # WAL keeps readers available while a writer commits. Writers still need
    # short serialized transactions; WAL alone does not prevent write races.
    with sqlite3.connect(DB_PATH, timeout=30) as journal_conn:
        journal_conn.execute("PRAGMA busy_timeout = 30000")
        journal_conn.execute("PRAGMA journal_mode = WAL")
        journal_conn.execute("PRAGMA synchronous = NORMAL")

    """建立商品資料表，並在資料表為空時加入範例商品。"""
    # Older databases declared rating NOT NULL. Rebuild only that table so a
    # blank rating can be stored as SQL NULL while preserving product IDs and
    # the foreign-key references from related tables.
    migration_conn = sqlite3.connect(DB_PATH)
    try:
        migration_conn.execute("PRAGMA foreign_keys = OFF")
        existing = migration_conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'products'"
        ).fetchone()
        if existing and "RATING REAL NOT NULL" in (existing[0] or "").upper():
            migration_conn.execute("BEGIN")
            migration_conn.execute("""
                CREATE TABLE products_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    price INTEGER NOT NULL CHECK (price >= 0),
                    description TEXT NOT NULL DEFAULT '',
                    image TEXT NOT NULL DEFAULT '',
                    image_url TEXT NOT NULL DEFAULT '',
                    categories TEXT NOT NULL DEFAULT '',
                    photos TEXT NOT NULL DEFAULT '',
                    category TEXT NOT NULL DEFAULT '其他',
                    stock INTEGER NOT NULL DEFAULT 20 CHECK (stock >= 0),
                    rating REAL DEFAULT 5 CHECK (rating IS NULL OR (rating >= 0 AND rating <= 5)),
                    colors TEXT NOT NULL DEFAULT 'Black,White',
                    sizes TEXT NOT NULL DEFAULT 'S,M,L'
                )
            """)
            migration_conn.execute("""
                INSERT INTO products_new
                    (id, name, price, description, image, image_url, categories, photos,
                     category, stock, rating, colors, sizes)
                SELECT id, name, price, description, image, image_url, categories, photos,
                       category, stock, rating, colors, sizes
                FROM products
            """)
            migration_conn.execute("DROP TABLE products")
            migration_conn.execute("ALTER TABLE products_new RENAME TO products")
            migration_conn.commit()
    except Exception:
        migration_conn.rollback()
        raise
    finally:
        migration_conn.close()

    with get_connection() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS products (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                price INTEGER NOT NULL CHECK (price >= 0),
                description TEXT NOT NULL DEFAULT '',
                categories TEXT NOT NULL DEFAULT '',
                photos TEXT NOT NULL DEFAULT '',
                category TEXT NOT NULL DEFAULT '其他',
                stock INTEGER NOT NULL DEFAULT 20 CHECK (stock >= 0),
                rating REAL DEFAULT 5 CHECK (rating IS NULL OR (rating >= 0 AND rating <= 5)),
                colors TEXT NOT NULL DEFAULT 'Black,White',
                sizes TEXT NOT NULL DEFAULT 'S,M,L',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)

        product_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(products)")
        }
        if "category" not in product_columns:
            conn.execute(
                "ALTER TABLE products ADD COLUMN category TEXT NOT NULL DEFAULT '其他'"
            )
        if "stock" not in product_columns:
            conn.execute(
                "ALTER TABLE products ADD COLUMN stock INTEGER NOT NULL DEFAULT 20 CHECK (stock >= 0)"
            )

        product_columns = {row["name"] for row in conn.execute("PRAGMA table_info(products)")}
        for column, definition in {
            "categories": "TEXT NOT NULL DEFAULT ''",
            "photos": "TEXT NOT NULL DEFAULT ''",
            "rating": "REAL DEFAULT 5 CHECK (rating IS NULL OR (rating >= 0 AND rating <= 5))",
            "colors": "TEXT NOT NULL DEFAULT 'Black,White'",
            "sizes": "TEXT NOT NULL DEFAULT 'S,M,L'",
            "created_at": "TEXT",
        }.items():
            if column not in product_columns:
                conn.execute(f"ALTER TABLE products ADD COLUMN {column} {definition}")
        conn.execute("UPDATE products SET created_at = CURRENT_TIMESTAMP WHERE created_at IS NULL OR created_at = ''")

        conn.execute("""
            CREATE TABLE IF NOT EXISTS product_categories (
                product_id INTEGER NOT NULL,
                category TEXT NOT NULL,
                PRIMARY KEY (product_id, category),
                FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE
            )
        """)
        conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version TEXT PRIMARY KEY)")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS login_attempts (
                attempt_key TEXT PRIMARY KEY,
                attempts INTEGER NOT NULL,
                window_started REAL NOT NULL
            )
        """)
        product_columns = {row["name"] for row in conn.execute("PRAGMA table_info(products)")}
        if "details" in product_columns:
            conn.execute("""
                UPDATE products
                SET description = CASE
                    WHEN description = '' THEN details
                    ELSE description || char(10) || details
                END
                WHERE details <> '' AND instr(description, details) = 0
            """)
            conn.execute("ALTER TABLE products DROP COLUMN details")

        conn.execute("""
            CREATE TABLE IF NOT EXISTS product_images (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id INTEGER NOT NULL,
                image_url TEXT NOT NULL,
                sort_order INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS product_search_counts (
                product_id INTEGER PRIMARY KEY,
                search_count INTEGER NOT NULL DEFAULT 0,
                FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS product_search_top_counts (
                product_id INTEGER PRIMARY KEY,
                search_count INTEGER NOT NULL DEFAULT 0,
                FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                email TEXT UNIQUE COLLATE NOCASE,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'customer',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # Migrate the original email-login schema while preserving user IDs
        # referenced by favorites and orders.
        user_columns = {row["name"] for row in conn.execute("PRAGMA table_info(users)")}
        if "username" not in user_columns:
            conn.execute("PRAGMA foreign_keys = OFF")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS users_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    email TEXT UNIQUE COLLATE NOCASE,
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'customer',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """)
            for old in conn.execute("SELECT * FROM users").fetchall():
                email = old["email"]
                base = (email.split("@", 1)[0] if email else "member").strip() or "member"
                username, suffix = base, 1
                while conn.execute("SELECT 1 FROM users_new WHERE username = ? COLLATE NOCASE", (username,)).fetchone():
                    suffix += 1
                    username = f"{base}{suffix}"
                conn.execute(
                    "INSERT INTO users_new (id, name, username, email, password_hash, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (old["id"], old["name"], username, email, old["password_hash"], old["created_at"]),
                )
            conn.execute("DROP TABLE users")
            conn.execute("ALTER TABLE users_new RENAME TO users")
            conn.execute("PRAGMA foreign_keys = ON")
        user_columns = {row["name"] for row in conn.execute("PRAGMA table_info(users)")}
        if "avatar_url" not in user_columns:
            conn.execute("ALTER TABLE users ADD COLUMN avatar_url TEXT NOT NULL DEFAULT ''")

        user_columns = {row["name"] for row in conn.execute("PRAGMA table_info(users)")}
        if "role" not in user_columns:
            conn.execute("ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'customer'")
        if "google_sub" not in user_columns:
            conn.execute("ALTER TABLE users ADD COLUMN google_sub TEXT")
        if "email_notifications" not in user_columns:
            conn.execute("ALTER TABLE users ADD COLUMN email_notifications INTEGER NOT NULL DEFAULT 0")
        conn.execute("UPDATE users SET email_notifications = 0 WHERE email IS NULL OR trim(email) = ''")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS users_google_sub_unique ON users(google_sub) WHERE google_sub IS NOT NULL")

        conn.execute("""
            CREATE TABLE IF NOT EXISTS user_cart_items (
                user_id INTEGER NOT NULL,
                cart_key TEXT NOT NULL,
                quantity INTEGER NOT NULL CHECK (quantity > 0),
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, cart_key),
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                message TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'general',
                link TEXT NOT NULL DEFAULT '',
                is_read INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS notifications_user_unread ON notifications(user_id, is_read, id DESC)")
        legacy_replies = conn.execute(
            "SELECT id, link FROM notifications WHERE kind = 'reply' AND title = 'New reply to your review'"
        ).fetchall()
        for legacy in legacy_replies:
            product_id = None
            path = (legacy["link"] or "").split("#", 1)[0]
            if "/product/" in path:
                try:
                    product_id = int(path.rsplit("/product/", 1)[1])
                except ValueError:
                    pass
            product = conn.execute("SELECT name FROM products WHERE id = ?", (product_id,)).fetchone() if product_id else None
            title = (f"\u300c{product['name']}\u300d\u7684\u8a55\u8ad6\u6709\u65b0\u56de\u8986"
                     if product else "\u4f60\u7684\u8a55\u8ad6\u6709\u65b0\u56de\u8986")
            conn.execute("UPDATE notifications SET title = ? WHERE id = ?", (title, legacy["id"]))
        legacy_orders = conn.execute(
            "SELECT id, message FROM notifications WHERE kind = 'delivery' AND title LIKE '%?%'"
        ).fetchall()
        for legacy in legacy_orders:
            order_number = ""
            try:
                order_number = str(int((legacy["message"] or "").split("#", 1)[1].split()[0]))
            except (IndexError, ValueError):
                pass
            title = "\u8a02\u55ae\u72c0\u614b\u901a\u77e5"
            message = (f"\u8a02\u55ae #{order_number} \u72c0\u614b\u5df2\u66f4\u65b0\uff0c\u8acb\u67e5\u770b\u8a02\u55ae\u8a73\u60c5\u3002"
                       if order_number else "\u8a02\u55ae\u72c0\u614b\u5df2\u66f4\u65b0\uff0c\u8acb\u67e5\u770b\u8a02\u55ae\u8a73\u60c5\u3002")
            conn.execute("UPDATE notifications SET title = ?, message = ?, link = '/orders' WHERE id = ?",
                         (title, message, legacy["id"]))

        conn.execute("""
            CREATE TABLE IF NOT EXISTS admin_audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                actor_id INTEGER,
                action TEXT NOT NULL,
                target_type TEXT NOT NULL,
                target_id INTEGER,
                details TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (actor_id) REFERENCES users(id) ON DELETE SET NULL
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS favorites (
                user_id INTEGER NOT NULL,
                product_id INTEGER NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, product_id),
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE
            )
        """)

                # 訂單主表
        conn.execute("""
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                total INTEGER NOT NULL CHECK (total >= 0),
                status TEXT NOT NULL DEFAULT 'pending',
                stock_deducted INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE SET NULL
            )
        """)

        order_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(orders)")
        }
        if "user_id" not in order_columns:
            conn.execute(
                "ALTER TABLE orders ADD COLUMN user_id INTEGER REFERENCES users(id) ON DELETE SET NULL"
            )
        for column, definition in {
            "payment_method": "TEXT NOT NULL DEFAULT 'manual'",
            "line_transaction_id": "TEXT",
            "shipping_method": "TEXT NOT NULL DEFAULT ''",
            "shipping_location": "TEXT NOT NULL DEFAULT ''",
            "shipping_address": "TEXT NOT NULL DEFAULT ''",
            "recipient_name": "TEXT NOT NULL DEFAULT ''",
            "recipient_phone": "TEXT NOT NULL DEFAULT ''",
            # Existing pending orders already reduced stock under the old flow.
            "stock_deducted": "INTEGER NOT NULL DEFAULT 1",
            "cart_cleared": "INTEGER NOT NULL DEFAULT 0",
        }.items():
            if column not in order_columns:
                conn.execute(f"ALTER TABLE orders ADD COLUMN {column} {definition}")
        conn.execute("UPDATE orders SET status = 'delivered' WHERE status = 'completed'")

        conn.execute("""
            CREATE TABLE IF NOT EXISTS product_reviews (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                rating INTEGER NOT NULL CHECK (rating BETWEEN 1 AND 5),
                comment TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE (product_id, user_id),
                FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )
        """)
        review_columns = {row["name"] for row in conn.execute("PRAGMA table_info(product_reviews)")}
        if "edited_at" not in review_columns:
            conn.execute("ALTER TABLE product_reviews ADD COLUMN edited_at TEXT")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS product_review_likes (
                review_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (review_id, user_id),
                FOREIGN KEY (review_id) REFERENCES product_reviews(id) ON DELETE CASCADE,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS product_review_replies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                review_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                comment TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (review_id) REFERENCES product_reviews(id) ON DELETE CASCADE,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )
        """)

        # 訂單商品明細
        conn.execute("""
            CREATE TABLE IF NOT EXISTS order_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER NOT NULL,
                product_id INTEGER,
                product_name TEXT NOT NULL,
                quantity INTEGER NOT NULL CHECK (quantity > 0),
                unit_price INTEGER NOT NULL CHECK (unit_price >= 0),
                selected_options TEXT NOT NULL DEFAULT '',

                FOREIGN KEY (order_id)
                    REFERENCES orders(id)
                    ON DELETE CASCADE,

                FOREIGN KEY (product_id)
                    REFERENCES products(id)
                    ON DELETE SET NULL
            )
        """)

        order_item_columns = {row["name"] for row in conn.execute("PRAGMA table_info(order_items)")}
        if "selected_options" not in order_item_columns:
            conn.execute("ALTER TABLE order_items ADD COLUMN selected_options TEXT NOT NULL DEFAULT ''")

        count = conn.execute(
            "SELECT COUNT(*) FROM products"
        ).fetchone()[0]

        if count == 0:
            conn.executemany("""
                INSERT INTO products
                    (name, price, description, category, stock)
                VALUES (?, ?, ?, ?, ?)
            """, [(product[0], product[1], product[2], product[4], 20) for product in INITIAL_PRODUCTS])

        migrated = conn.execute(
            "SELECT 1 FROM schema_migrations WHERE version = 'product-categories-v1'"
        ).fetchone()
        if not migrated:
            for product in conn.execute("SELECT id, category FROM products").fetchall():
                values = [value.strip() for value in (product["category"] or "").split(",") if value.strip()]
                conn.executemany(
                    "INSERT OR IGNORE INTO product_categories (product_id, category) VALUES (?, ?)",
                    [(product["id"], value) for value in values],
                )
            conn.execute(
                "INSERT INTO schema_migrations (version) VALUES ('product-categories-v1')"
            )

        migrated_images = conn.execute(
            "SELECT 1 FROM schema_migrations WHERE version = 'product-images-v1'"
        ).fetchone()
        if not migrated_images:
            current_columns = {row["name"] for row in conn.execute("PRAGMA table_info(products)")}
            if "image_url" in current_columns:
                for product in conn.execute("SELECT id, image_url FROM products WHERE image_url <> ''").fetchall():
                    conn.execute(
                        "INSERT INTO product_images (product_id, image_url, sort_order) VALUES (?, ?, 0)",
                        (product["id"], product["image_url"]),
                    )
            conn.execute(
                "INSERT INTO schema_migrations (version) VALUES ('product-images-v1')"
            )

        migrated_csv = conn.execute(
            "SELECT 1 FROM schema_migrations WHERE version = 'product-csv-fields-v1'"
        ).fetchone()
        if not migrated_csv:
            current_columns = {row["name"] for row in conn.execute("PRAGMA table_info(products)")}
            legacy_image_column = ", image_url" if "image_url" in current_columns else ""
            for product in conn.execute(f"SELECT id, category{legacy_image_column} FROM products").fetchall():
                category_rows = conn.execute(
                    "SELECT category FROM product_categories WHERE product_id = ? ORDER BY category",
                    (product["id"],),
                ).fetchall()
                categories = [row["category"] for row in category_rows]
                if not categories:
                    categories = [part.strip() for part in (product["category"] or "").split(",") if part.strip()]
                image_rows = conn.execute(
                    "SELECT image_url FROM product_images WHERE product_id = ? ORDER BY sort_order, id",
                    (product["id"],),
                ).fetchall()
                photos = []
                for row in image_rows:
                    value = row["image_url"]
                    photos.append(Path(value).name if value.startswith("/static/uploads/products/") else value)
                if not photos and "image_url" in current_columns and product["image_url"]:
                    value = product["image_url"]
                    photos = [Path(value).name if value.startswith("/static/uploads/products/") else value]
                conn.execute(
                    "UPDATE products SET categories = ?, photos = ? WHERE id = ?",
                    (",".join(categories), ",".join(photos), product["id"]),
                )
            conn.execute(
                "INSERT INTO schema_migrations (version) VALUES ('product-csv-fields-v1')"
            )

        # Keep photos as the only product-level image field. Merge old values first.
        product_columns = {row["name"] for row in conn.execute("PRAGMA table_info(products)")}
        if "image_url" in product_columns:
            for product in conn.execute("SELECT id, photos, image_url FROM products").fetchall():
                photos = _split_csv(product["photos"])
                if product["image_url"]:
                    value = product["image_url"]
                    value = Path(value).name if value.startswith("/static/uploads/products/") else value
                    if value not in photos:
                        photos.insert(0, value)
                rows = conn.execute(
                    "SELECT image_url FROM product_images WHERE product_id = ? ORDER BY sort_order, id",
                    (product["id"],),
                ).fetchall()
                for row in rows:
                    value = row["image_url"]
                    value = Path(value).name if value.startswith("/static/uploads/products/") else value
                    if value not in photos:
                        photos.append(value)
                conn.execute("UPDATE products SET photos = ? WHERE id = ?", (",".join(photos), product["id"]))
        product_columns = {row["name"] for row in conn.execute("PRAGMA table_info(products)")}
        for legacy_column in ("image_url", "image"):
            if legacy_column in product_columns:
                conn.execute(f"ALTER TABLE products DROP COLUMN {legacy_column}")
                product_columns.remove(legacy_column)

    # Reviews used to be unique per member and product. Rebuild the table so
    # the same member can post multiple separate reviews without losing IDs.
    migration_conn = sqlite3.connect(DB_PATH)
    try:
        migration_conn.execute("PRAGMA foreign_keys = OFF")
        definition = migration_conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='product_reviews'"
        ).fetchone()
        if definition and "UNIQUE (PRODUCT_ID, USER_ID)" in " ".join((definition[0] or "").upper().split()):
            migration_conn.execute("BEGIN")
            migration_conn.execute("""
                CREATE TABLE product_reviews_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    product_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    rating INTEGER NOT NULL CHECK (rating BETWEEN 1 AND 5),
                    comment TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    edited_at TEXT,
                    FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE,
                    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
                )
            """)
            migration_conn.execute("""
                INSERT INTO product_reviews_new (id, product_id, user_id, rating, comment, created_at, edited_at)
                SELECT id, product_id, user_id, rating, comment, created_at, edited_at FROM product_reviews
            """)
            migration_conn.execute("DROP TABLE product_reviews")
            migration_conn.execute("ALTER TABLE product_reviews_new RENAME TO product_reviews")
            migration_conn.commit()
    except Exception:
        migration_conn.rollback()
        raise
    finally:
        migration_conn.close()


def _split_csv(value):
    return list(dict.fromkeys(part.strip() for part in (value or "").split(",") if part.strip()))


def _resolve_product_image(value):
    value = (value or "").strip()
    if not value:
        return ""
    if value.startswith(("http://", "https://", "/")):
        if value.startswith("/static/uploads/products/"):
            filename = Path(value).name
        else:
            return value
    else:
        filename = Path(value).name
    image_dir = Path(__file__).resolve().parent / "static" / "uploads" / "products"
    suffix = Path(filename).suffix.lower()
    candidates = [filename] if suffix else [filename + ext for ext in (".jpg", ".jpeg", ".png", ".webp")]
    existing_files = {path.name.casefold(): path.name for path in image_dir.iterdir()} if image_dir.is_dir() else {}
    for candidate in candidates:
        actual_name = existing_files.get(candidate.casefold())
        if actual_name:
            return "/static/uploads/products/" + actual_name
    return ""


def _attach_product_images(conn, product):
    stored_names = _split_csv(product.get("photos", ""))
    table_rows = conn.execute(
        "SELECT id, image_url FROM product_images WHERE product_id = ? ORDER BY sort_order, id",
        (product["id"],),
    ).fetchall()
    # Keep both the legacy CSV and normalized image records. Older product
    # rows can retain stale photo names while the actual image lives in the
    # product_images table.
    stored_names.extend(row["image_url"] for row in table_rows)
    images = []
    for name in stored_names:
        image_url = _resolve_product_image(name)
        if image_url and image_url not in images:
            images.append(image_url)
    record_by_url = {}
    for row in table_rows:
        resolved = _resolve_product_image(row["image_url"])
        if resolved:
            record_by_url[resolved] = row["id"]
    product["images"] = images
    product["image_records"] = [
        {"id": record_by_url.get(url), "image_url": url} for url in images
    ]
    categories = _split_csv(product.get("categories", ""))
    product["category_list"] = categories
    product["category"] = ", ".join(categories)
    return product


def _normalize_search_text(value):
    """Normalize user input and product text the same way before matching."""
    normalized = unicodedata.normalize("NFKC", str(value or "")).casefold()
    return "".join(
        char for char in normalized
        if not char.isspace() and not unicodedata.category(char).startswith(("P", "Z"))
    )


def get_all_products(search="", category="", sort_by_search_count=False):
    with get_connection() as conn:
        order_by = (
            "COALESCE(product_search_top_counts.search_count, 0) DESC, products.id ASC"
            if sort_by_search_count else "products.id ASC"
        )
        rows = conn.execute("""
            SELECT id, name, price, description AS desc,
                   categories, photos, category AS legacy_category, stock,
                   (SELECT AVG(r.rating) FROM product_reviews r WHERE r.product_id = products.id) AS rating,
                   colors, sizes, created_at
            FROM products
            LEFT JOIN product_search_top_counts ON product_search_top_counts.product_id = products.id
            ORDER BY """ + order_by
        ).fetchall()
        products = [_attach_product_images(conn, dict(row)) for row in rows]
        if category:
            products = [product for product in products if category in product["category_list"]]
        query = _normalize_search_text(search)
        if query:
            query_pronunciation_parts = lazy_pinyin(query) if lazy_pinyin else []
            query_pronunciation = "".join(query_pronunciation_parts)

            # Convert Taiwanese Zhuyin input to a pinyin-like form so it can
            # be compared with the pronunciation generated for product text.
            zhuyin_parts = {
                "ㄅ": "b", "ㄆ": "p", "ㄇ": "m", "ㄈ": "f",
                "ㄉ": "d", "ㄊ": "t", "ㄋ": "n", "ㄌ": "l",
                "ㄍ": "g", "ㄎ": "k", "ㄏ": "h", "ㄐ": "j",
                "ㄑ": "q", "ㄒ": "x", "ㄓ": "zh", "ㄔ": "ch",
                "ㄕ": "sh", "ㄖ": "r", "ㄗ": "z", "ㄘ": "c", "ㄙ": "s",
                "ㄧ": "i", "ㄨ": "u", "ㄩ": "v", "ㄚ": "a", "ㄛ": "o",
                "ㄜ": "e", "ㄝ": "e", "ㄞ": "ai", "ㄟ": "ei", "ㄠ": "ao",
                "ㄡ": "ou", "ㄢ": "an", "ㄣ": "en", "ㄤ": "ang", "ㄥ": "eng",
                "ㄦ": "er",
            }
            zhuyin_query = "".join(zhuyin_parts.get(char, "") for char in query)
            has_zhuyin = any(char in zhuyin_parts for char in query)

            def closest_window(needle, text):
                # Approximate matches on one or two characters are too noisy.
                if len(needle) < 3 or not text:
                    return 0.0
                width = min(len(text), len(needle) + 1)
                return max((SequenceMatcher(None, needle, text[i:i + width]).ratio()
                            for i in range(max(1, len(text) - width + 1))), default=0.0)

            def closest_pronunciation_window(needle_parts, text_parts):
                if not needle_parts or not text_parts:
                    return 0.0

                def first_initial(syllable):
                    initials = (
                        "zh", "ch", "sh", "b", "p", "m", "f", "d", "t", "n",
                        "l", "g", "k", "h", "j", "q", "x", "r", "z", "c", "s",
                    )
                    return next((initial for initial in initials
                                 if syllable.startswith(initial)), "")

                best = 0.0
                # A one-character query must match one syllable. Combining
                # neighboring syllables can make unrelated names look close.
                if len(needle_parts) == 1:
                    min_width = max_width = 1
                else:
                    min_width = max(1, len(needle_parts) - 1)
                    max_width = min(len(text_parts), len(needle_parts) + 1)
                for width in range(min_width, max_width + 1):
                    for start in range(len(text_parts) - width + 1):
                        candidate_parts = text_parts[start:start + width]
                        candidate = "".join(candidate_parts)
                        similarity = SequenceMatcher(
                            None, "".join(needle_parts), candidate
                        ).ratio()
                        if len(needle_parts) == width == 1:
                            # Near pronunciations such as luo/lao share the
                            # initial and differ by only one vowel sound.
                            if first_initial(needle_parts[0]) == first_initial(candidate_parts[0]) and similarity >= 0.60:
                                similarity = min(1.0, similarity + 0.15)
                        best = max(best, similarity)
                return best

            def exact_pronunciation_match(needle_parts, text):
                if not needle_parts or not lazy_pinyin:
                    return False
                text_parts = lazy_pinyin(text)
                width = len(needle_parts)
                return any(text_parts[i:i + width] == needle_parts
                           for i in range(len(text_parts) - width + 1))

            def relevance(product):
                fields = [product.get("name", ""), product.get("desc", ""), product.get("category", "")]
                best = 0.0
                for field_index, field in enumerate(fields):
                    text = _normalize_search_text(field)
                    if query in text:
                        score = 1.0 if text.startswith(query) else 0.9
                    else:
                        score = closest_window(query, text)
                    if query_pronunciation and lazy_pinyin:
                        if exact_pronunciation_match(query_pronunciation_parts, text):
                            # Exact syllables should rank highly, while the native
                            # spelling still wins when it matches directly.
                            score = max(score, 0.96)
                        else:
                            score = max(score, closest_pronunciation_window(
                                query_pronunciation_parts, lazy_pinyin(text)
                            ))
                    if has_zhuyin and zhuyin_query:
                        field_pronunciation = lazy_pinyin(text) if lazy_pinyin else []
                        score = max(score, closest_pronunciation_window(
                            [zhuyin_query], field_pronunciation
                        ))
                    # Product names should lead over incidental matches in
                    # longer descriptions or category text.
                    score *= (1.0, 0.80, 0.88)[field_index]
                    best = max(best, score)
                return best
            scored = [(relevance(product), product) for product in products]
            products = [product for score, product in sorted(scored, key=lambda item: item[0], reverse=True)
                        if score >= 0.60]
        return products


def record_product_searches(product_ids):
    """Count each product once whenever it appears in a search result."""
    ids = sorted({int(product_id) for product_id in product_ids})
    if not ids:
        return
    with get_connection() as conn:
        conn.executemany("""
            INSERT INTO product_search_counts (product_id, search_count)
            VALUES (?, 1)
            ON CONFLICT(product_id) DO UPDATE SET search_count = search_count + 1
        """, [(product_id,) for product_id in ids])


def get_product_search_counts():
    with get_connection() as conn:
        return {row["product_id"]: row["search_count"] for row in conn.execute(
            "SELECT product_id, search_count FROM product_search_top_counts"
        ).fetchall()}


def record_product_search_top_result(product_id):
    """Count only the best matching product returned for a search query."""
    try:
        product_id = int(product_id)
    except (TypeError, ValueError):
        return
    with get_connection() as conn:
        conn.execute("""
            INSERT INTO product_search_top_counts (product_id, search_count)
            VALUES (?, 1)
            ON CONFLICT(product_id) DO UPDATE SET search_count = search_count + 1
        """, (product_id,))


def get_top_ordered_products(limit=4):
    """Rank products using orders whose payment has been confirmed."""
    with get_connection() as conn:
        rows = conn.execute("""
            SELECT p.id, p.name, p.price, p.description AS desc,
                   p.categories, p.photos, p.category AS legacy_category, p.stock,
                   (SELECT AVG(r.rating) FROM product_reviews r WHERE r.product_id = p.id) AS rating,
                   p.colors, p.sizes,
                   COUNT(DISTINCT CASE WHEN o.status IN ('paid', 'shipped', 'delivered') THEN o.id END) AS order_count
            FROM products p
            LEFT JOIN order_items i ON i.product_id = p.id
            LEFT JOIN orders o ON o.id = i.order_id
            GROUP BY p.id
            HAVING order_count > 0
            ORDER BY order_count DESC, p.id ASC
            LIMIT ?
        """, (max(0, min(int(limit), 4)),)).fetchall()
        return [_attach_product_images(conn, dict(row)) for row in rows]


def get_product_by_id(product_id):
    with get_connection() as conn:
        row = conn.execute("""
            SELECT id, name, price, description AS desc,
                   categories, photos, category AS legacy_category, stock,
                   (SELECT AVG(r.rating) FROM product_reviews r WHERE r.product_id = products.id) AS rating,
                   colors, sizes, created_at
            FROM products WHERE id = ?
        """, (product_id,)).fetchone()
        return _attach_product_images(conn, dict(row)) if row else None


def get_product_admin_values(product_id):
    with get_connection() as conn:
        row = conn.execute("""
            SELECT name, price, description, categories, stock, rating, colors, sizes, photos
            FROM products WHERE id = ?
        """, (product_id,)).fetchone()
        return dict(row) if row else None


def get_product_categories():
    with get_connection() as conn:
        rows = conn.execute("SELECT categories FROM products").fetchall()
        categories = {category for row in rows for category in _split_csv(row["categories"])}
        return sorted(categories)


def create_user(name, username, email, password_hash):
    normalized_email = email.strip().lower() or None if isinstance(email, str) else None
    with get_connection() as conn:
        cursor = conn.execute(
            "INSERT INTO users (name, username, email, password_hash) VALUES (?, ?, ?, ?)",
            (name.strip(), username.strip(), normalized_email, password_hash),
        )
        return cursor.lastrowid


def get_user_by_username(username):
    with get_connection() as conn:
        row = conn.execute(
            "SELECT id, name, username, email, password_hash, role FROM users WHERE username = ? COLLATE NOCASE",
            (username.strip(),),
        ).fetchone()
        return dict(row) if row else None


def get_user_by_google_sub(google_sub):
    with get_connection() as conn:
        row = conn.execute("SELECT id, name, username, email, role FROM users WHERE google_sub = ?", (google_sub,)).fetchone()
        return dict(row) if row else None


def get_user_by_email(email):
    with get_connection() as conn:
        row = conn.execute(
            "SELECT id, name, username, email, role FROM users WHERE email = ? COLLATE NOCASE",
            (email.strip().lower(),),
        ).fetchone()
        return dict(row) if row else None


def create_google_user(name, username, email, google_sub, password_hash):
    with get_connection() as conn:
        cursor = conn.execute(
            "INSERT INTO users (name, username, email, password_hash, google_sub) VALUES (?, ?, ?, ?, ?)",
            (name.strip(), username.strip(), email.strip().lower(), password_hash, google_sub),
        )
        return cursor.lastrowid


def get_user_by_id(user_id):
    with get_connection() as conn:
        row = conn.execute(
            "SELECT id, name, username, email, role, avatar_url, google_sub, email_notifications FROM users WHERE id = ?", (user_id,)
        ).fetchone()
        return dict(row) if row else None


def update_user_avatar(user_id, avatar_url):
    with get_connection() as conn:
        conn.execute("UPDATE users SET avatar_url = ? WHERE id = ?", (avatar_url, user_id))


def update_user_email_notifications(user_id, enabled):
    with get_connection() as conn:
        conn.execute("UPDATE users SET email_notifications = ? WHERE id = ? AND email IS NOT NULL AND email != ''",
                     (1 if enabled else 0, user_id))


def update_user_profile(user_id, name, username, email):
    normalized_email = email.strip().lower() if isinstance(email, str) and email.strip() else None
    with get_connection() as conn:
        conn.execute("""
            UPDATE users
            SET name = ?, username = ?,
                email = CASE WHEN google_sub IS NULL THEN ? ELSE email END,
                email_notifications = CASE
                    WHEN google_sub IS NULL AND ? IS NULL THEN 0
                    ELSE email_notifications
                END
            WHERE id = ?
        """, (name.strip(), username.strip(), normalized_email, normalized_email, user_id))


def set_user_role(user_id, role):
    if role not in ("customer", "admin"):
        raise ValueError("unsupported user role")
    with get_connection() as conn:
        cursor = conn.execute("UPDATE users SET role = ? WHERE id = ?", (role, user_id))
        return cursor.rowcount == 1


def username_exists(username):
    with get_connection() as conn:
        return conn.execute("SELECT 1 FROM users WHERE username = ? COLLATE NOCASE", (username.strip(),)).fetchone() is not None


def update_user_password(user_id, password_hash):
    with get_connection() as conn:
        conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (password_hash, user_id))




def login_attempts_remaining_window(attempt_key, window_seconds=900):
    now = time.time()
    with get_connection() as conn:
        row = conn.execute(
            "SELECT attempts, window_started FROM login_attempts WHERE attempt_key = ?",
            (attempt_key,),
        ).fetchone()
        if not row or now - row["window_started"] >= window_seconds:
            conn.execute("DELETE FROM login_attempts WHERE attempt_key = ?", (attempt_key,))
            return 0
        return row["attempts"]


def record_failed_login(attempt_key, window_seconds=900):
    now = time.time()
    with get_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT attempts, window_started FROM login_attempts WHERE attempt_key = ?",
            (attempt_key,),
        ).fetchone()
        if not row or now - row["window_started"] >= window_seconds:
            conn.execute(
                "INSERT INTO login_attempts (attempt_key, attempts, window_started) VALUES (?, 1, ?) "
                "ON CONFLICT(attempt_key) DO UPDATE SET attempts = 1, window_started = excluded.window_started",
                (attempt_key, now),
            )
        else:
            conn.execute(
                "UPDATE login_attempts SET attempts = attempts + 1 WHERE attempt_key = ?",
                (attempt_key,),
            )
        conn.execute("DELETE FROM login_attempts WHERE window_started < ?", (now - window_seconds,))


def clear_login_attempts(attempt_key):
    with get_connection() as conn:
        conn.execute("DELETE FROM login_attempts WHERE attempt_key = ?", (attempt_key,))

def get_favorite_product_ids(user_id):
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT product_id FROM favorites WHERE user_id = ?", (user_id,)
        ).fetchall()
        return {row["product_id"] for row in rows}


def toggle_favorite(user_id, product_id):
    with get_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT 1 FROM favorites WHERE user_id = ? AND product_id = ?",
            (user_id, product_id),
        ).fetchone()
        if existing:
            conn.execute(
                "DELETE FROM favorites WHERE user_id = ? AND product_id = ?",
                (user_id, product_id),
            )
            return False

        conn.execute(
            "INSERT INTO favorites (user_id, product_id) VALUES (?, ?)",
            (user_id, product_id),
        )
        return True


def get_favorite_products(user_id):
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT product_id FROM favorites WHERE user_id = ? ORDER BY created_at DESC",
            (user_id,),
        ).fetchall()
    return [product for row in rows if (product := get_product_by_id(row["product_id"]))]


def get_orders_by_user(user_id):
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT id, total, status, created_at, shipping_method, shipping_location, shipping_address, recipient_name, recipient_phone FROM orders WHERE user_id = ? AND status IN ('paid', 'shipped', 'delivered') ORDER BY id DESC",
            (user_id,),
        ).fetchall()
        orders = []
        for row in rows:
            order = dict(row)
            items = conn.execute("""
                SELECT product_name, quantity, unit_price, selected_options
                FROM order_items WHERE order_id = ? ORDER BY id
            """, (order["id"],)).fetchall()
            order["items"] = [dict(item) for item in items]
            orders.append(order)
        return orders


def get_product_reviews(product_id, sort="popular", viewer_id=None):
    ordering = {"newest": "r.id DESC", "highest": "r.rating DESC, r.id DESC",
                "lowest": "r.rating ASC, r.id DESC",
                "popular": "like_count DESC, r.id DESC"}.get(sort, "r.id DESC")
    with get_connection() as conn:
        rows = conn.execute(f"""
            SELECT r.id, r.rating, r.comment, r.created_at, r.edited_at,
                   u.id AS user_id, u.name, u.role, u.avatar_url,
                   (SELECT COUNT(*) FROM product_review_likes l WHERE l.review_id = r.id) AS like_count,
                   EXISTS(SELECT 1 FROM product_review_likes l WHERE l.review_id = r.id AND l.user_id = ?) AS liked
            FROM product_reviews r JOIN users u ON u.id = r.user_id
            WHERE r.product_id = ? ORDER BY {ordering}
        """, (viewer_id or 0, product_id)).fetchall()
        reviews = [dict(row) for row in rows]
        for review in reviews:
            review["replies"] = [dict(reply) for reply in conn.execute("""
                SELECT p.id, p.user_id, p.comment, p.created_at, u.name, u.role, u.avatar_url
                FROM product_review_replies p JOIN users u ON u.id = p.user_id
                WHERE p.review_id = ? ORDER BY p.id
            """, (review["id"],)).fetchall()]
        return reviews


def get_product_review_by_id(review_id):
    with get_connection() as conn:
        row = conn.execute("SELECT id, product_id, user_id FROM product_reviews WHERE id = ?", (review_id,)).fetchone()
        return dict(row) if row else None


def toggle_product_review_like(review_id, user_id):
    with get_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        exists = conn.execute("SELECT 1 FROM product_review_likes WHERE review_id = ? AND user_id = ?",
                              (review_id, user_id)).fetchone()
        if exists:
            conn.execute("DELETE FROM product_review_likes WHERE review_id = ? AND user_id = ?", (review_id, user_id))
            return False
        conn.execute("INSERT INTO product_review_likes (review_id, user_id) VALUES (?, ?)", (review_id, user_id))
        return True


def add_product_review_reply(review_id, user_id, comment):
    with get_connection() as conn:
        conn.execute("INSERT INTO product_review_replies (review_id, user_id, comment) VALUES (?, ?, ?)",
                     (review_id, user_id, comment))


def get_admin_product_reviews(product_id=None, rating=None, user_query=None):
    clauses, params = [], []
    if product_id:
        clauses.append("r.product_id = ?")
        params.append(product_id)
    if rating:
        clauses.append("r.rating = ?")
        params.append(rating)
    if user_query:
        clauses.append("(u.name LIKE ? OR u.username LIKE ?)")
        params.extend((f"%{user_query}%", f"%{user_query}%"))
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    with get_connection() as conn:
        rows = conn.execute(f"""
            SELECT r.id, r.product_id, r.rating, r.comment, r.created_at,
                   p.name AS product_name, u.name AS reviewer_name, u.role AS reviewer_role,
                   u.username AS reviewer_username
            FROM product_reviews r JOIN products p ON p.id = r.product_id
            JOIN users u ON u.id = r.user_id {where} ORDER BY r.id DESC
        """, params).fetchall()
        reviews = [dict(row) for row in rows]
        for review in reviews:
            review["replies"] = [dict(reply) for reply in conn.execute("""
                SELECT p.id, p.user_id, p.comment, p.created_at, u.name, u.role FROM product_review_replies p
                JOIN users u ON u.id = p.user_id WHERE p.review_id = ? ORDER BY p.id
            """, (review["id"],)).fetchall()]
        return reviews


def get_product_review_summary(product_id):
    with get_connection() as conn:
        row = conn.execute("""
            SELECT AVG(rating) AS average, COUNT(*) AS count
            FROM product_reviews WHERE product_id = ?
        """, (product_id,)).fetchone()
        return {"average": round(row["average"], 1) if row["average"] is not None else None,
                "count": row["count"]}


def get_user_product_reviews(user_id, product_id):
    with get_connection() as conn:
        rows = conn.execute("""
            SELECT id, rating, comment FROM product_reviews
            WHERE user_id = ? AND product_id = ? ORDER BY id DESC
        """, (user_id, product_id)).fetchall()
        return [dict(row) for row in rows]


def user_can_review_product(user_id, product_id):
    with get_connection() as conn:
        return conn.execute("""
            SELECT 1 FROM orders o JOIN order_items i ON i.order_id = o.id
            WHERE o.user_id = ? AND i.product_id = ? AND o.status = 'delivered' LIMIT 1
        """, (user_id, product_id)).fetchone() is not None


def get_reviews_by_user(user_id):
    with get_connection() as conn:
        rows = conn.execute("""
            SELECT r.id, r.product_id, r.rating, r.comment, r.created_at, r.edited_at,
                   p.name AS product_name
            FROM product_reviews r JOIN products p ON p.id = r.product_id
            WHERE r.user_id = ? ORDER BY r.id DESC
        """, (user_id,)).fetchall()
        return [dict(row) for row in rows]


def save_product_review(user_id, product_id, rating, comment):
    with get_connection() as conn:
        conn.execute("""
            INSERT INTO product_reviews (user_id, product_id, rating, comment)
            VALUES (?, ?, ?, ?)
        """, (user_id, product_id, rating, comment))


def update_product_review(review_id, user_id, rating, comment):
    with get_connection() as conn:
        cursor = conn.execute("""
            UPDATE product_reviews SET rating = ?, comment = ?, edited_at = CURRENT_TIMESTAMP
            WHERE id = ? AND user_id = ?
        """, (rating, comment, review_id, user_id))
        return cursor.rowcount == 1


def delete_product_review(review_id, user_id):
    with get_connection() as conn:
        cursor = conn.execute("DELETE FROM product_reviews WHERE id = ? AND user_id = ?",
                              (review_id, user_id))
        return cursor.rowcount == 1


def get_product_review_reply_by_id(reply_id):
    with get_connection() as conn:
        row = conn.execute("""
            SELECT id, review_id, user_id, comment FROM product_review_replies WHERE id = ?
        """, (reply_id,)).fetchone()
        return dict(row) if row else None


def update_product_review_reply(reply_id, user_id, comment):
    with get_connection() as conn:
        cursor = conn.execute("UPDATE product_review_replies SET comment = ? WHERE id = ? AND user_id = ?",
                              (comment, reply_id, user_id))
        return cursor.rowcount == 1


def delete_product_review_reply(reply_id, user_id):
    with get_connection() as conn:
        cursor = conn.execute("DELETE FROM product_review_replies WHERE id = ? AND user_id = ?",
                              (reply_id, user_id))
        return cursor.rowcount == 1


def get_admin_orders(status="", product="", user_query=""):
    with get_connection() as conn:
        query = """
            SELECT o.id, o.total, o.status, o.created_at, o.payment_method,
                   o.shipping_method, o.shipping_location, o.shipping_address,
                   o.recipient_name, o.recipient_phone,
                   u.name AS customer_name, u.username AS customer_username, u.email AS customer_email
            FROM orders o LEFT JOIN users u ON u.id = o.user_id
        """
        clauses = ["o.status IN ('paid', 'shipped', 'delivered')"]
        params = []
        if status:
            clauses.append("o.status = ?")
            params.append(status)
        if product:
            clauses.append("EXISTS (SELECT 1 FROM order_items i WHERE i.order_id = o.id AND (CAST(i.product_id AS TEXT) = ? OR (i.product_id IS NULL AND i.product_name = ?)))")
            params.extend((str(product), product))
        if user_query:
            clauses.append("(u.name LIKE ? OR u.username LIKE ?)")
            params.extend((f"%{user_query}%", f"%{user_query}%"))
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY o.id DESC"
        orders = [dict(row) for row in conn.execute(query, params).fetchall()]
        for order in orders:
            rows = conn.execute("""
                SELECT product_name, quantity, unit_price, selected_options
                FROM order_items WHERE order_id = ? ORDER BY id
            """, (order["id"],)).fetchall()
            order["items"] = [dict(row) for row in rows]
        return orders


def update_admin_order_status(order_id, status):
    if status not in {"paid", "shipped", "delivered"}:
        raise ValueError("Invalid order status")
    with get_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        order = conn.execute("SELECT status FROM orders WHERE id = ?", (order_id,)).fetchone()
        if order is None:
            return None
        old_status = order["status"]
        if old_status == status:
            return old_status
        cursor = conn.execute(
            "UPDATE orders SET status = ? WHERE id = ? AND status = ?",
            (status, order_id, old_status),
        )
        if cursor.rowcount != 1:
            raise ValueError("Order status changed while this update was being saved")
        customer = conn.execute("SELECT user_id FROM orders WHERE id = ?", (order_id,)).fetchone()
        if customer and customer["user_id"]:
            if status == "shipped":
                title, lead = "\u8a02\u55ae\u5df2\u51fa\u8ca8", f"\u4f60\u7684\u8a02\u55ae #{order_id} \u5df2\u51fa\u8ca8\u3002"
            else:
                title, lead = ("\u8a02\u55ae\u5df2\u9001\u9054", f"\u4f60\u7684\u8a02\u55ae #{order_id} \u5df2\u9001\u9054\u3002") if status == "delivered" else ("\u8a02\u55ae\u72c0\u614b\u5df2\u66f4\u65b0", f"\u4f60\u7684\u8a02\u55ae #{order_id} \u72c0\u614b\u5df2\u66f4\u65b0\u70ba\u5df2\u4ed8\u6b3e\u3002")
            items = conn.execute(
                "SELECT product_name, selected_options, quantity FROM order_items WHERE order_id = ? ORDER BY id",
                (order_id,),
            ).fetchall()
            details = "\n".join(
                "- {}{} \u00d7 {}".format(
                    item["product_name"],
                    " ({})".format(item["selected_options"]) if item["selected_options"] else "",
                    item["quantity"],
                )
                for item in items
            )
            message = f"{lead}\n\n\u5546\u54c1\u660e\u7d30\uff1a\n{details}"
            conn.execute("INSERT INTO notifications (user_id, title, message, kind, link) VALUES (?, ?, ?, ?, ?)",
                         (customer["user_id"], title, message, "delivery", "/orders"))
        return old_status


def get_notifications(user_id, limit=30):
    with get_connection() as conn:
        return [dict(row) for row in conn.execute(
            "SELECT id, title, message, kind, link, is_read, created_at FROM notifications WHERE user_id = ? ORDER BY id DESC LIMIT ?",
            (user_id, limit)).fetchall()]


def get_order_notification_recipient(order_id):
    with get_connection() as conn:
        row = conn.execute("""
            SELECT u.email, u.google_sub, u.email_notifications
            FROM orders o JOIN users u ON u.id = o.user_id
            WHERE o.id = ?
        """, (order_id,)).fetchone()
        return dict(row) if row else None


def get_unread_notification_count(user_id):
    with get_connection() as conn:
        return conn.execute("SELECT COUNT(*) FROM notifications WHERE user_id = ? AND is_read = 0", (user_id,)).fetchone()[0]


def add_notification(user_id, title, message, kind="general", link=""):
    with get_connection() as conn:
        conn.execute("INSERT INTO notifications (user_id, title, message, kind, link) VALUES (?, ?, ?, ?, ?)",
                     (user_id, title, message, kind, link))
        row = conn.execute("SELECT email, email_notifications, google_sub FROM users WHERE id = ?", (user_id,)).fetchone()
        return dict(row) if row else None


def add_broadcast_notification(title, message):
    with get_connection() as conn:
        conn.execute("INSERT INTO notifications (user_id, title, message, kind, link) SELECT id, ?, ?, 'promotion', '/' FROM users WHERE role != 'admin'", (title, message))
        return [dict(row) for row in conn.execute("SELECT email FROM users WHERE role != 'admin' AND email_notifications = 1 AND email IS NOT NULL AND email != ''")]


def mark_notification_read(notification_id, user_id):
    with get_connection() as conn:
        return conn.execute("UPDATE notifications SET is_read = 1 WHERE id = ? AND user_id = ?", (notification_id, user_id)).rowcount


def delete_notification(notification_id, user_id):
    with get_connection() as conn:
        return conn.execute("DELETE FROM notifications WHERE id = ? AND user_id = ?", (notification_id, user_id)).rowcount


def mark_all_notifications_read(user_id):
    with get_connection() as conn:
        conn.execute("UPDATE notifications SET is_read = 1 WHERE user_id = ?", (user_id,))


def get_review_owner(review_id):
    with get_connection() as conn:
        row = conn.execute("SELECT user_id, product_id FROM product_reviews WHERE id = ?", (review_id,)).fetchone()
        return dict(row) if row else None


def log_admin_action(actor_id, action, target_type, target_id=None, details=""):
    with get_connection() as conn:
        conn.execute(
            "INSERT INTO admin_audit_logs (actor_id, action, target_type, target_id, details) VALUES (?, ?, ?, ?, ?)",
            (actor_id, action, target_type, target_id, details[:5000]),
        )


def get_admin_audit_actor_options():
    with get_connection() as conn:
        rows = conn.execute("""
            SELECT DISTINCT u.id, u.name, u.username FROM admin_audit_logs l
            JOIN users u ON u.id = l.actor_id ORDER BY u.name COLLATE NOCASE, u.username COLLATE NOCASE
        """).fetchall()
        return [dict(row) for row in rows]


def get_admin_audit_logs(limit=100, actor_id=None, period="", action=""):
    with get_connection() as conn:
        clauses, params = [], []
        if actor_id:
            clauses.append("l.actor_id = ?")
            params.append(actor_id)
        if action:
            clauses.append("l.action = ?")
            params.append(action)
        period_modifiers = {"today": "start of day", "week": "-6 days", "month": "start of month",
                            "3months": "-3 months", "6months": "-6 months", "year": "start of year"}
        if period in period_modifiers:
            clauses.append("date(l.created_at, '+8 hours') >= date('now', '+8 hours', ?)")
            params.append(period_modifiers[period])
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        params.append(max(1, min(int(limit), 500)))
        rows = conn.execute(f"""
            SELECT l.id, l.action, l.target_type, l.target_id, l.details,
                   datetime(l.created_at, '+8 hours') AS created_at,
                   u.name AS actor_name, u.username AS actor_username
            FROM admin_audit_logs l LEFT JOIN users u ON u.id = l.actor_id
            {where} ORDER BY l.id DESC LIMIT ?
        """, params).fetchall()
        return [dict(row) for row in rows]


def add_product(name, price, description="", *, photos="", category="", categories=None, stock=20, rating=5, colors="Black,White", sizes="S,M,L"):
    """新增商品，回傳新商品的 ID。"""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("name is required")
    if not isinstance(price, int) or price < 0:
        raise ValueError("price must be a non-negative integer")
    if not isinstance(stock, int) or stock < 0:
        raise ValueError("stock must be a non-negative integer")
    if rating is not None and (not isinstance(rating, (int, float)) or not 0 <= rating <= 5):
        raise ValueError("rating must be between 0 and 5")
    category_source = categories if categories is not None else category
    if isinstance(category_source, str):
        category_values = [value.strip() for value in category_source.split(",") if value.strip()]
    elif isinstance(category_source, (list, tuple, set)):
        category_values = list(dict.fromkeys(value.strip() for value in category_source if isinstance(value, str) and value.strip()))
    else:
        raise ValueError("categories must be a string or a list of strings")
    if not all(isinstance(value, str) for value in (description, photos, colors, sizes)):
        raise ValueError("product text fields must be strings")

    category_text = ",".join(category_values)
    photo_values = _split_csv(photos)
    photos_text = ",".join(photo_values)
    with get_connection() as conn:
        cursor = conn.execute("""
            INSERT INTO products
                (name, price, description, categories, photos, category, stock, rating, colors, sizes, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
        """, (name.strip(), price, description, category_text, photos_text, category_text, stock, rating, colors, sizes))
        product_id = cursor.lastrowid
        conn.executemany(
            "INSERT INTO product_categories (product_id, category) VALUES (?, ?)",
            [(product_id, value) for value in category_values],
        )
        for order, photo in enumerate(photo_values):
            normalized = photo if photo.startswith(("http://", "https://", "/")) else "/static/uploads/products/" + Path(photo).name
            conn.execute(
                "INSERT INTO product_images (product_id, image_url, sort_order) VALUES (?, ?, ?)",
                (product_id, normalized, order),
            )
        return product_id


def _reserved_stock_for_product(conn, product_id, exclude_order_id=None):
    sql = """
        SELECT COALESCE(SUM(i.quantity), 0)
        FROM order_items i JOIN orders o ON o.id = i.order_id
        WHERE i.product_id = ? AND o.status = 'pending' AND o.stock_deducted = 0
    """
    params = [product_id]
    if exclude_order_id is not None:
        sql += " AND o.id != ?"
        params.append(exclude_order_id)
    return int(conn.execute(sql, params).fetchone()[0])


def update_product(product_id, **fields):
    allowed = {"name", "price", "description", "categories", "photos", "stock", "rating", "colors", "sizes"}
    unknown = set(fields) - allowed
    if unknown:
        raise ValueError(f"unsupported product fields: {', '.join(sorted(unknown))}")
    if "name" in fields and (not isinstance(fields["name"], str) or not fields["name"].strip()):
        raise ValueError("name is required")
    for key in ("price", "stock"):
        if key in fields and (not isinstance(fields[key], int) or fields[key] < 0):
            raise ValueError(f"{key} must be a non-negative integer")
    if "rating" in fields and fields["rating"] is not None and not 0 <= fields["rating"] <= 5:
        raise ValueError("rating must be blank or between 0 and 5")
    with get_connection() as conn:
        if "stock" in fields:
            conn.execute("BEGIN IMMEDIATE")
            reserved = _reserved_stock_for_product(conn, product_id)
            if fields["stock"] < reserved:
                raise ValueError(f"庫存不能低於付款中的保留數量 {reserved}")
        current = conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
        if current is None:
            return False
        values = dict(current)
        values.update(fields)
        categories = values.get("categories", "")
        category_values = _split_csv(categories) if isinstance(categories, str) else list(categories)
        category_text = ",".join(category_values)
        photos = values.get("photos", "")
        photo_values = _split_csv(photos) if isinstance(photos, str) else list(photos)
        values.update(categories=category_text, category=category_text, photos=",".join(photo_values))
        columns = ("name", "price", "description", "categories", "photos", "category", "stock", "rating", "colors", "sizes")
        conn.execute(
            "UPDATE products SET " + ", ".join(f"{column} = ?" for column in columns) + " WHERE id = ?",
            tuple(values[column] for column in columns) + (product_id,),
        )
        conn.execute("DELETE FROM product_categories WHERE product_id = ?", (product_id,))
        conn.executemany("INSERT INTO product_categories (product_id, category) VALUES (?, ?)", [(product_id, item) for item in category_values])
        conn.execute("DELETE FROM product_images WHERE product_id = ?", (product_id,))
        for order, photo in enumerate(photo_values):
            normalized = photo if photo.startswith(("http://", "https://", "/")) else "/static/uploads/products/" + Path(photo).name
            conn.execute("INSERT INTO product_images (product_id, image_url, sort_order) VALUES (?, ?, ?)", (product_id, normalized, order))
        return True


def delete_product(product_id):
    with get_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if _reserved_stock_for_product(conn, product_id):
            return False
        cursor = conn.execute("DELETE FROM products WHERE id = ?", (product_id,))
        return cursor.rowcount == 1


def add_product_image(product_id, image_url):
    with get_connection() as conn:
        if conn.execute("SELECT 1 FROM products WHERE id = ?", (product_id,)).fetchone() is None:
            return None
        order = conn.execute(
            "SELECT COALESCE(MAX(sort_order), -1) + 1 FROM product_images WHERE product_id = ?",
            (product_id,),
        ).fetchone()[0]
        cursor = conn.execute(
            "INSERT INTO product_images (product_id, image_url, sort_order) VALUES (?, ?, ?)",
            (product_id, image_url, order),
        )
        filename = Path(image_url).name if image_url.startswith("/static/uploads/products/") else image_url
        existing = conn.execute("SELECT photos FROM products WHERE id = ?", (product_id,)).fetchone()["photos"]
        photo_values = _split_csv(existing)
        if filename not in photo_values:
            photo_values.append(filename)
        conn.execute(
            "UPDATE products SET photos = ? WHERE id = ?",
            (",".join(photo_values), product_id),
        )
        return cursor.lastrowid


def delete_product_image(image_id, product_id):
    with get_connection() as conn:
        row = conn.execute(
            "SELECT image_url FROM product_images WHERE id = ? AND product_id = ?",
            (image_id, product_id),
        ).fetchone()
        if row is None:
            return None
        conn.execute("DELETE FROM product_images WHERE id = ?", (image_id,))
        product = conn.execute("SELECT photos FROM products WHERE id = ?", (product_id,)).fetchone()
        removed_name = Path(row["image_url"]).name if row["image_url"].startswith("/static/uploads/products/") else row["image_url"]
        remaining = [value for value in _split_csv(product["photos"]) if value != removed_name]
        conn.execute(
            "UPDATE products SET photos = ? WHERE id = ?",
            (",".join(remaining), product_id),
        )
        return row["image_url"]


def get_user_cart(user_id):
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT cart_key, quantity FROM user_cart_items WHERE user_id = ?",
            (user_id,),
        ).fetchall()
        return {row["cart_key"]: row["quantity"] for row in rows}


def set_user_cart_item(user_id, cart_key, quantity):
    with get_connection() as conn:
        if quantity <= 0:
            conn.execute("DELETE FROM user_cart_items WHERE user_id = ? AND cart_key = ?", (user_id, cart_key))
        else:
            conn.execute("""
                INSERT INTO user_cart_items (user_id, cart_key, quantity, updated_at)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(user_id, cart_key) DO UPDATE SET
                    quantity = excluded.quantity, updated_at = CURRENT_TIMESTAMP
            """, (user_id, cart_key, quantity))


def clear_user_cart(user_id):
    with get_connection() as conn:
        conn.execute("DELETE FROM user_cart_items WHERE user_id = ?", (user_id,))


def clear_paid_user_cart_order(user_id, order_id):
    """Subtract purchased quantities from the account cart after payment."""
    with get_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        order = conn.execute(
            "SELECT status, cart_cleared FROM orders WHERE id = ? AND user_id = ?",
            (order_id, user_id),
        ).fetchone()
        if not order or order["status"] not in {"paid", "shipped", "delivered"} or order["cart_cleared"]:
            return
        conn.execute("UPDATE orders SET cart_cleared = 1 WHERE id = ?", (order_id,))
        rows = conn.execute("""
            SELECT oi.quantity, oi.selected_options, oi.product_id
            FROM order_items oi JOIN orders o ON o.id = oi.order_id
            WHERE oi.order_id = ? AND o.user_id = ?
        """, (order_id, user_id)).fetchall()
        for row in rows:
            options = [part.strip() for part in (row["selected_options"] or "").split(" / ")]
            key = "|".join([str(row["product_id"])] + options) if row["product_id"] else ""
            if not key:
                continue
            current = conn.execute(
                "SELECT quantity FROM user_cart_items WHERE user_id = ? AND cart_key = ?",
                (user_id, key),
            ).fetchone()
            if current:
                remaining = current["quantity"] - row["quantity"]
                if remaining > 0:
                    conn.execute("UPDATE user_cart_items SET quantity = ?, updated_at = CURRENT_TIMESTAMP WHERE user_id = ? AND cart_key = ?", (remaining, user_id, key))
                else:
                    conn.execute("DELETE FROM user_cart_items WHERE user_id = ? AND cart_key = ?", (user_id, key))


def create_order(cart, user_id=None, payment_method="manual", *, shipping_method="", shipping_location="", shipping_address="", recipient_name="", recipient_phone=""):
    """
    根據購物車建立訂單。
    cart 格式：{"1": 2, "3": 1}
    回傳：(order_id, total)
    """

    if not cart:
        raise ValueError("購物車是空的")

    with get_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        items = []
        total = 0
        requested_by_product = {}

        # 重新從資料庫讀取商品價格
        for cart_key, quantity in cart.items():
            parts = str(cart_key).split("|", 2)
            product_id = int(parts[0])
            selected_options = " / ".join(part for part in parts[1:] if part)

            if not isinstance(quantity, int) or quantity <= 0:
                raise ValueError("商品數量不正確")

            product = conn.execute("""
                SELECT id, name, price, stock
                FROM products
                WHERE id = ?
            """, (product_id,)).fetchone()

            if product is None:
                raise ValueError("商品不存在")

            subtotal = product["price"] * quantity
            total += subtotal
            requested_by_product[product["id"]] = requested_by_product.get(product["id"], 0) + quantity

            items.append({
                "product_id": product["id"],
                "product_name": product["name"],
                "quantity": quantity,
                "unit_price": product["price"],
                "selected_options": selected_options,
            })

        for product_id, quantity in requested_by_product.items():
            product = conn.execute(
                "SELECT name, stock FROM products WHERE id = ?", (product_id,)
            ).fetchone()
            reserved = _reserved_stock_for_product(conn, product_id)
            available = product["stock"] - reserved
            if quantity > available:
                raise ValueError(f"{product['name']} 庫存不足，目前可購買 {max(0, available)} 件")

        # 建立訂單主表
        cursor = conn.execute("""
            INSERT INTO orders (
                user_id, total, status, stock_deducted, payment_method, shipping_method,
                shipping_location, shipping_address, recipient_name, recipient_phone
            ) VALUES (?, ?, 'pending', 0, ?, ?, ?, ?, ?, ?)
        """, (user_id, total, payment_method, shipping_method, shipping_location,
              shipping_address, recipient_name, recipient_phone))

        order_id = cursor.lastrowid

        # 建立訂單明細
        conn.executemany("""
            INSERT INTO order_items (
                order_id,
                product_id,
                product_name,
                quantity,
                unit_price,
                selected_options
            )
            VALUES (?, ?, ?, ?, ?, ?)
        """, [
            (
                order_id,
                item["product_id"],
                item["product_name"],
                item["quantity"],
                item["unit_price"],
                item["selected_options"],
            )
            for item in items
        ])

        return order_id, total


def set_line_transaction(order_id, transaction_id):
    with get_connection() as conn:
        cursor = conn.execute(
            "UPDATE orders SET line_transaction_id = ? WHERE id = ? AND status = 'pending'",
            (str(transaction_id), order_id),
        )
        return cursor.rowcount == 1


def get_order_for_payment(order_id):
    with get_connection() as conn:
        row = conn.execute(
            "SELECT id, user_id, total, status, payment_method, line_transaction_id FROM orders WHERE id = ?",
            (order_id,),
        ).fetchone()
        return dict(row) if row else None


def complete_line_payment(order_id, transaction_id):
    return _complete_order_payment(order_id, "linepay", str(transaction_id))


def complete_ecpay_payment(order_id):
    return _complete_order_payment(order_id, "ecpay")


def _complete_order_payment(order_id, payment_method, transaction_id=None):
    with get_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        order = conn.execute(
            "SELECT status, payment_method, line_transaction_id, stock_deducted FROM orders WHERE id = ?",
            (order_id,),
        ).fetchone()
        if (order is None or order["payment_method"] != payment_method
                or (transaction_id is not None and order["line_transaction_id"] != transaction_id)):
            return False
        if order["status"] in {"paid", "shipped", "delivered"}:
            return True
        if order["status"] != "pending":
            return False

        if not order["stock_deducted"]:
            item_rows = conn.execute(
                "SELECT product_id, SUM(quantity) AS quantity FROM order_items WHERE order_id = ? AND product_id IS NOT NULL GROUP BY product_id",
                (order_id,),
            ).fetchall()
            stock_updates = []
            for item in item_rows:
                product = conn.execute(
                    "SELECT stock FROM products WHERE id = ?", (item["product_id"],)
                ).fetchone()
                reserved_elsewhere = _reserved_stock_for_product(
                    conn, item["product_id"], exclude_order_id=order_id
                )
                if product is None or item["quantity"] > product["stock"] - reserved_elsewhere:
                    return False
                stock_updates.append((item["quantity"], item["product_id"]))

            for quantity, product_id in stock_updates:
                conn.execute(
                    "UPDATE products SET stock = stock - ? WHERE id = ? AND stock >= ?",
                    (quantity, product_id, quantity),
                )

        cursor = conn.execute(
            "UPDATE orders SET status = 'paid', stock_deducted = 1 WHERE id = ? AND status = 'pending'",
            (order_id,),
        )
        return cursor.rowcount == 1


def cancel_order_and_restore_stock(order_id):
    with get_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        order = conn.execute(
            "SELECT stock_deducted FROM orders WHERE id = ? AND status = 'pending'",
            (order_id,),
        ).fetchone()
        if order is None:
            return False
        cursor = conn.execute(
            "UPDATE orders SET status = 'cancelled' WHERE id = ? AND status = 'pending'",
            (order_id,),
        )
        if cursor.rowcount != 1:
            return False
        if order["stock_deducted"]:
            items = conn.execute(
                "SELECT product_id, quantity FROM order_items WHERE order_id = ? AND product_id IS NOT NULL",
                (order_id,),
            ).fetchall()
            conn.executemany(
                "UPDATE products SET stock = stock + ? WHERE id = ?",
                [(item["quantity"], item["product_id"]) for item in items],
            )
        return True


def set_product_stock(product_id, stock):
    if not isinstance(stock, int) or stock < 0:
        raise ValueError("庫存數量必須是 0 或以上的整數")
    with get_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        reserved = _reserved_stock_for_product(conn, product_id)
        if stock < reserved:
            raise ValueError(f"庫存不能低於付款中的保留數量 {reserved}")
        cursor = conn.execute(
            "UPDATE products SET stock = ? WHERE id = ?", (stock, product_id)
        )
        return cursor.rowcount == 1


def get_order_details(order_id):
    """取得一筆訂單及其所有商品明細。"""

    with get_connection() as conn:

        # 查詢訂單基本資料
        order = conn.execute("""
            SELECT id, total, status, created_at, shipping_method, shipping_location, shipping_address, recipient_name, recipient_phone
            FROM orders
            WHERE id = ?
        """, (order_id,)).fetchone()

        if order is None:
            return None

        # 查詢這筆訂單包含的商品
        rows = conn.execute("""
            SELECT
                product_name,
                quantity,
                unit_price,
                selected_options
            FROM order_items
            WHERE order_id = ?
            ORDER BY id
        """, (order_id,)).fetchall()

        items = []

        for row in rows:
            item = dict(row)
            item["subtotal"] = (
                item["quantity"] * item["unit_price"]
            )
            items.append(item)

        return {
            **dict(order),
            "items": items,
        }
