
import os
import json
import re
import secrets
import sqlite3
import base64
import hashlib
import hmac
import uuid
from pathlib import Path
import urllib.parse
import urllib.request
import urllib.error
import smtplib
from email.message import EmailMessage
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from functools import wraps
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from flask import Flask, Response, abort, flash, jsonify, redirect, render_template, request, send_from_directory, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.middleware.proxy_fix import ProxyFix
try:
    from google.auth.exceptions import GoogleAuthError
    from google.auth.transport.requests import Request as GoogleAuthRequest
    from google.oauth2 import id_token as google_id_token
except ImportError:
    google_id_token = None
    GoogleAuthRequest = None

    class GoogleAuthError(Exception):
        pass

from database import (
    init_db,
    get_all_products,
    get_top_ordered_products,
    record_product_search_top_result,
    get_product_by_id,
    get_product_admin_values,
    get_product_categories,
    create_order,
    get_order_details,
    create_user,
    get_user_by_username,
    get_user_by_google_sub,
    get_user_by_email,
    create_google_user,
    username_exists,
    update_user_password,
    update_user_avatar,
    update_user_email_notifications,
    update_user_profile,
    login_attempts_remaining_window,
    record_failed_login,
    clear_login_attempts,
    get_order_notification_recipient,
    get_user_by_id,
    get_favorite_product_ids,
    get_favorite_products,
    toggle_favorite,
    get_orders_by_user,
    set_line_transaction,
    get_order_for_payment,
    complete_line_payment,
    complete_ecpay_payment,
    cancel_order_and_restore_stock,
    add_product,
    update_product,
    delete_product,
    get_admin_orders,
    update_admin_order_status,
    log_admin_action,
    get_admin_audit_logs,
    get_admin_audit_actor_options,
    get_product_reviews,
    get_product_review_summary,
    save_product_review,
    update_product_review,
    delete_product_review,
    get_product_review_reply_by_id,
    delete_product_review_reply,
    update_product_review_reply,
    get_reviews_by_user,
    get_product_review_by_id,
    toggle_product_review_like,
    add_product_review_reply,
    get_admin_product_reviews,
    user_can_review_product,
    get_notifications,
    get_unread_notification_count,
    add_notification,
    add_broadcast_notification,
    mark_notification_read,
    mark_all_notifications_read,
    delete_notification,
    get_review_owner,
)
from styles import STYLESHEET


def load_local_env():
    """Load simple KEY=VALUE entries from the git-ignored local .env file."""
    env_path = os.path.join(os.path.dirname(__file__), ".env")
    try:
        with open(env_path, encoding="utf-8") as env_file:
            for line in env_file:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                value = value.strip().strip("\"'")
                os.environ.setdefault(key.strip(), value)
    except FileNotFoundError:
        pass


load_local_env()
app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)


def send_notification_email(recipient, title, message, link="/"):
    """Send an opted-in notification through the configured Gmail account."""
    sender = os.environ.get("GMAIL_ADDRESS", "").strip()
    app_password = os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "").strip()
    if not recipient or not sender or not app_password:
        return False
    email = EmailMessage()
    email["Subject"] = f"StyleLab notification: {title}"
    email["From"] = sender
    email["To"] = recipient
    email.set_content(f"{title}\n\n{message}\n\nOpen StyleLab: {link}")
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=10) as smtp:
            smtp.login(sender, app_password)
            smtp.send_message(email)
        return True
    except (OSError, smtplib.SMTPException, ValueError):
        app.logger.warning("Could not send notification email")
        return False

app.secret_key = os.environ.get("FLASK_SECRET_KEY", "").strip()
if not app.secret_key:
    raise RuntimeError("FLASK_SECRET_KEY must be set in the environment or .env file")
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get(
        "SESSION_COOKIE_SECURE",
        "true" if os.environ.get("APP_ENV", "development").lower() == "production" else "false",
    ).lower() in {"1", "true", "yes"},
    MAX_CONTENT_LENGTH=8 * 1024 * 1024,
    PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
)
DUMMY_PASSWORD_HASH = generate_password_hash(secrets.token_urlsafe(32))


def establish_user_session(user_id):
    cart = session.get("cart")
    session.clear()
    if isinstance(cart, dict):
        session["cart"] = cart
    session["user_id"] = user_id
    session.permanent = True


def safe_local_redirect(target, default="/"):
    if not target or "\\" in target:
        return default
    parsed = urllib.parse.urlsplit(target)
    if parsed.scheme or parsed.netloc or not parsed.path.startswith("/") or parsed.path.startswith("//"):
        return default
    return target


@app.after_request
def add_security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Content-Security-Policy", "frame-ancestors 'none'; object-src 'none'; base-uri 'self'")
    if os.environ.get("APP_ENV", "development").lower() == "production":
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return response


@app.before_request
def protect_state_changing_requests():
    if request.method not in {"POST", "PUT", "PATCH", "DELETE"}:
        return
    if request.endpoint in {"ecpay_notify", "ecpay_result"}:
        return
    origin = request.headers.get("Origin")
    if origin:
        parsed = urllib.parse.urlsplit(origin)
    else:
        referer = request.headers.get("Referer", "")
        parsed = urllib.parse.urlsplit(referer) if referer else None
    if (parsed is None or parsed.netloc.casefold() != request.host.casefold()
            or parsed.scheme not in {"http", "https"}
            or (request.is_secure and parsed.scheme != "https")):
        abort(400, description="Cross-origin form submission rejected")


@app.before_request
def sync_paid_checkout_carts():
    snapshots = session.get("checkout_cart_snapshots", {})
    if not isinstance(snapshots, dict):
        return
    for raw_order_id in list(snapshots):
        try:
            order_id = int(raw_order_id)
        except (TypeError, ValueError):
            snapshots.pop(raw_order_id, None)
            continue
        order = get_order_for_payment(order_id)
        if order and order["status"] in {"paid", "shipped", "delivered"}:
            clear_paid_order_from_cart(order_id)


def line_pay_request(path, body):
    """Send a signed LINE Pay Online API v3 request."""
    channel_id = os.environ.get("LINE_PAY_CHANNEL_ID", "").strip()
    channel_secret = os.environ.get("LINE_PAY_CHANNEL_SECRET", "").strip()
    if not channel_id or not channel_secret:
        raise RuntimeError("尚未設定 LINE_PAY_CHANNEL_ID / LINE_PAY_CHANNEL_SECRET")
    base_url = os.environ.get("LINE_PAY_API_BASE", "https://sandbox-api-pay.line.me").rstrip("/")
    if urllib.parse.urlsplit(base_url).hostname not in {"api-pay.line.me", "sandbox-api-pay.line.me"}:
        raise RuntimeError("LINE Pay API host is not an approved LINE Pay endpoint")
    nonce = str(uuid.uuid4())
    body_text = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    message = channel_secret + path + body_text + nonce
    signature = base64.b64encode(
        hmac.new(channel_secret.encode(), message.encode(), hashlib.sha256).digest()
    ).decode()
    request = urllib.request.Request(
        base_url + path,
        data=body_text.encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "X-LINE-ChannelId": channel_id,
            "X-LINE-Authorization-Nonce": nonce,
            "X-LINE-Authorization": signature,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            result = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, ValueError) as error:
        raise RuntimeError("無法連線 LINE Pay，請稍後重試") from error
    if result.get("returnCode") != "0000":
        raise RuntimeError("LINE Pay 請款失敗：" + str(result.get("returnMessage", result.get("returnCode", "未知錯誤"))))
    return result.get("info", {})


def linepay_callback_token(order_id):
    secret = app.secret_key.encode("utf-8")
    return hmac.new(secret, f"linepay:{order_id}".encode(), hashlib.sha256).hexdigest()


def linepay_callback_base_url():
    """Use the active ngrok host when checkout itself came through ngrok."""
    host = request.host.lower().split(":", 1)[0]
    ngrok_suffixes = (".ngrok-free.app", ".ngrok-free.dev", ".ngrok.app", ".ngrok.io")
    if any(host.endswith(suffix) for suffix in ngrok_suffixes):
        return f"https://{request.host}".rstrip("/")
    return os.environ.get("LINE_PAY_CALLBACK_BASE_URL", request.url_root.rstrip("/")).rstrip("/")


def ecpay_checksum(params):
    """Build ECPay's SHA256 CheckMacValue for AIO requests and callbacks."""
    hash_key = os.environ.get("ECPAY_HASH_KEY", "").strip()
    hash_iv = os.environ.get("ECPAY_HASH_IV", "").strip()
    if not hash_key or not hash_iv:
        raise RuntimeError("請在 .env 設定 ECPAY_HASH_KEY 和 ECPAY_HASH_IV")
    values = "&".join(
        f"{key}={params[key]}" for key in sorted(params, key=str.lower)
        if key.lower() != "checkmacvalue"
    )
    raw = f"HashKey={hash_key}&{values}&HashIV={hash_iv}"
    encoded = urllib.parse.quote_plus(raw, safe="").lower()
    for source, target in (("%2d", "-"), ("%5f", "_"), ("%2e", "."), ("%21", "!"), ("%2a", "*"), ("%28", "("), ("%29", ")")):
        encoded = encoded.replace(source, target)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest().upper()


def ecpay_trade_url():
    if os.environ.get("ECPAY_STAGE", "true").strip().lower() in ("1", "true", "yes"):
        return "https://payment-stage.ecpay.com.tw/Cashier/AioCheckOut/V5"
    return "https://payment.ecpay.com.tw/Cashier/AioCheckOut/V5"


def ecpay_logistics_subtype(method):
    suffix = "711" if method == "711" else "FAMILY"
    return os.environ.get(f"ECPAY_LOGISTICS_SUBTYPE_{suffix}", "UNIMART" if method == "711" else "FAMI").strip()


def ecpay_map_serializer():
    return URLSafeTimedSerializer(app.secret_key, salt="ecpay-store-map")


def ecpay_result_token(order_id):
    return hmac.new(app.secret_key.encode("utf-8"), f"ecpay:{order_id}".encode(), hashlib.sha256).hexdigest()

# 啟動時確認資料表存在
init_db()


@app.get("/style.css")
def style_sheet():
    return Response(STYLESHEET, mimetype="text/css")


def get_current_user():
    user_id = session.get("user_id")
    if user_id is None:
        return None
    user = get_user_by_id(user_id)
    if user is None:
        session.pop("user_id", None)
    elif not user.get("avatar_url"):
        user["avatar_url"] = "/static/uploads/avatars/default.png"
    return user


@app.context_processor
def inject_current_user():
    user = get_current_user()
    return {"current_user": user,
            "cart_count": sum(q for q in session.get("cart", {}).values() if isinstance(q, int) and q > 0),
            "notification_unread_count": get_unread_notification_count(user["id"]) if user else 0,
            "notification_items": get_notifications(user["id"], 5) if user else []}


def get_cart_items():
    """Resolve the session cart into the rows expected by the cart template."""
    cart = session.get("cart", {})
    if not isinstance(cart, dict):
        return [], 0

    items = []
    total = 0
    for cart_key, quantity in cart.items():
        try:
            parts = str(cart_key).split("|", 2)
            product_id = int(parts[0])
            quantity = int(quantity)
        except (TypeError, ValueError):
            continue
        if quantity < 1:
            continue

        product = get_product_by_id(product_id)
        if product is None:
            continue

        color = parts[1] if len(parts) > 1 else ""
        size = parts[2] if len(parts) > 2 else ""
        subtotal = product["price"] * quantity
        total += subtotal
        items.append({
            "id": product_id,
            "name": product["name"],
            "price": product["price"],
            "stock": product["stock"],
            "qty": quantity,
            "subtotal": subtotal,
            "cart_key": str(cart_key),
            "color": color,
            "size": size,
        })
    return items, total


def clear_paid_order_from_cart(order_id):
    """Remove only the cart quantities that were included in a paid order."""
    snapshots = session.get("checkout_cart_snapshots", {})
    snapshot = snapshots.pop(str(order_id), None) if isinstance(snapshots, dict) else None
    if not snapshot:
        return
    cart = session.get("cart", {})
    if not isinstance(cart, dict):
        cart = {}
    for key, ordered_quantity in snapshot.items():
        try:
            ordered_quantity = int(ordered_quantity)
            current_quantity = int(cart.get(key, 0))
        except (TypeError, ValueError):
            continue
        remaining = current_quantity - ordered_quantity
        if remaining > 0:
            cart[key] = remaining
        else:
            cart.pop(key, None)
    session["cart"] = cart
    session["checkout_cart_snapshots"] = snapshots


def login_required(view):
    @wraps(view)
    def wrapped_view(*args, **kwargs):
        if get_current_user() is None:
            flash("請先登入會員。", "warning")
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapped_view


def seller_required(view):
    @wraps(view)
    def wrapped_view(*args, **kwargs):
        user = get_current_user()
        if user is None:
            return redirect(url_for("login", next=request.path))
        if user.get("role") != "admin":
            abort(403)
        return view(*args, **kwargs)
    return wrapped_view


@app.get("/")
def index():
    search = request.args.get("q", "").strip()
    selected_category = request.args.get("category", "").strip()
    sort_mode = request.args.get("sort", "").strip()
    if sort_mode == "searches":
        products = get_all_products(sort_by_search_count=True)
    elif sort_mode == "latest":
        products = get_all_products()
        products.sort(key=lambda product: (product.get("created_at") or "", product["id"]), reverse=True)
    elif sort_mode == "rating":
        products = get_all_products()
        products.sort(key=lambda product: (product.get("rating") is not None,
                                           product.get("rating") or 0,
                                           -product["id"]), reverse=True)
    else:
        products = get_all_products(search=search, category=selected_category)
        if search and products:
            record_product_search_top_result(products[0]["id"])
    popular_products = get_top_ordered_products(4) if not search and not selected_category and sort_mode not in {"searches", "latest", "rating"} else []
    user = get_current_user()
    favorite_product_ids = set(get_favorite_product_ids(user["id"])) if user else set()
    return render_template(
        "index.html",
        products=products,
        popular_products=popular_products,
        categories=get_product_categories(),
        search=search,
        selected_category=selected_category,
        sort_mode=sort_mode,
        favorite_product_ids=favorite_product_ids,
    )


@app.get("/product/<int:product_id>")
def product_detail(product_id):
    product = get_product_by_id(product_id)
    if product is None:
        abort(404)
    user = get_current_user()
    is_favorite = bool(user and product_id in get_favorite_product_ids(user["id"]))
    review_summary = get_product_review_summary(product_id)
    selected_rating = request.args.get("rating", "")
    if selected_rating not in {"1", "2", "3", "4", "5"}:
        selected_rating = ""
    can_review = bool(user and user_can_review_product(user["id"], product_id))
    sort_order = request.args.get("sort", "popular")
    if sort_order not in {"newest", "highest", "lowest", "popular"}:
        sort_order = "newest"
    reviews = get_product_reviews(product_id, sort_order, user["id"] if user else None)
    if selected_rating:
        reviews = [review for review in reviews if str(review["rating"]) == selected_rating]
    return render_template("product_detail.html", product=product, is_favorite=is_favorite,
                           reviews=reviews, review_summary=review_summary,
                           can_review=can_review,
                           selected_rating=selected_rating, sort_order=sort_order)


@app.post("/product/<int:product_id>/reviews")
@login_required
def submit_product_review(product_id):
    if get_product_by_id(product_id) is None:
        abort(404)
    user = get_current_user()
    if not user_can_review_product(user["id"], product_id):
        abort(403)
    try:
        rating = int(request.form.get("rating", ""))
    except (TypeError, ValueError):
        rating = 0
    comment = request.form.get("comment", "").strip()
    if not 1 <= rating <= 5:
        flash("請選擇 1 到 5 顆心的評分。", "warning")
    elif len(comment) > 1000:
        flash("評論文字請控制在 1000 字以內。", "warning")
    else:
        save_product_review(user["id"], product_id, rating, comment)
        flash("評論已送出，謝謝你的分享！", "success")
    return redirect(url_for("product_detail", product_id=product_id) + "#product-reviews")


@app.post("/reviews/<int:review_id>/edit")
@login_required
def edit_product_review(review_id):
    review = get_product_review_by_id(review_id)
    if review is None:
        abort(404)
    user = get_current_user()
    try:
        rating = int(request.form.get("rating", ""))
    except (TypeError, ValueError):
        rating = 0
    comment = request.form.get("comment", "").strip()
    if not 1 <= rating <= 5 or len(comment) > 1000:
        flash("請選擇 1 到 5 顆心，評論文字不可超過 1000 字。", "warning")
    elif not update_product_review(review_id, user["id"], rating, comment):
        abort(403)
    else:
        flash("評論已更新。", "success")
    return redirect(url_for("product_detail", product_id=review["product_id"]) + f"#review-{review_id}")


@app.post("/reviews/<int:review_id>/delete")
@login_required
def remove_product_review(review_id):
    review = get_product_review_by_id(review_id)
    if review is None:
        abort(404)
    user = get_current_user()
    if not delete_product_review(review_id, user["id"]):
        abort(403)
    flash("你的評論和其回覆已刪除。", "success")
    return redirect(url_for("product_detail", product_id=review["product_id"]) + "#product-reviews")


@app.post("/reviews/<int:review_id>/like")
@login_required
def product_review_like(review_id):
    review = get_product_review_by_id(review_id)
    if review is None:
        abort(404)
    user = get_current_user()
    added = toggle_product_review_like(review_id, user["id"])
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        from database import get_product_reviews
        updated = next(item for item in get_product_reviews(review["product_id"], viewer_id=user["id"])
                       if item["id"] == review_id)
        return jsonify(added=added, like_count=updated["like_count"])
    return redirect(url_for("product_detail", product_id=review["product_id"],
                            rating=request.form.get("rating", ""), sort=request.form.get("sort", "newest"))
                    + f"#review-{review_id}")


@app.post("/reviews/<int:review_id>/replies")
@login_required
def product_review_reply(review_id):
    review = get_product_review_by_id(review_id)
    if review is None:
        abort(404)
    comment = request.form.get("comment", "").strip()
    if not comment or len(comment) > 1000:
        flash("回覆請填寫 1 到 1000 個字。", "warning")
    else:
        user = get_current_user()
        owner = get_review_owner(review_id)
        add_product_review_reply(review_id, user["id"], comment)
        if owner and owner["user_id"] != user["id"]:
            product = get_product_by_id(owner["product_id"])
            title = f"\u300c{product['name']}\u300d\u7684\u8a55\u8ad6\u6709\u65b0\u56de\u8986" if product else "\u4f60\u7684\u8a55\u8ad6\u6709\u65b0\u56de\u8986"
            link = url_for("product_detail", product_id=owner["product_id"]) + f"#review-{review_id}"
            recipient = add_notification(owner["user_id"], title, comment[:180], "reply", link)
            if recipient and recipient.get("google_sub") and recipient.get("email_notifications"):
                send_notification_email(recipient.get("email"), title, comment[:180], request.url_root.rstrip("/") + link)
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return jsonify(ok=True, comment=comment, name=user["name"],
                           created_at=datetime.now().strftime("%Y-%m-%d"))
    return redirect(url_for("product_detail", product_id=review["product_id"],
                            rating=request.form.get("rating", ""), sort=request.form.get("sort", "newest"),
                            thread=review_id) + f"#review-{review_id}")


@app.post("/review-replies/<int:reply_id>/edit")
@login_required
def edit_product_review_reply(reply_id):
    reply = get_product_review_reply_by_id(reply_id)
    if reply is None:
        abort(404)
    user = get_current_user()
    if reply["user_id"] != user["id"]:
        abort(403)
    comment = request.form.get("comment", "").strip()
    review = get_product_review_by_id(reply["review_id"])
    if not comment or len(comment) > 1000:
        flash("回覆內容請控制在 1 到 1000 字。", "warning")
    else:
        update_product_review_reply(reply_id, user["id"], comment)
    return redirect(url_for("product_detail", product_id=review["product_id"],
                            rating=request.form.get("rating", ""), sort=request.form.get("sort", "newest"),
                            thread=review["id"]) + f"#review-{review['id']}")


@app.post("/review-replies/<int:reply_id>/delete")
@login_required
def remove_product_review_reply(reply_id):
    reply = get_product_review_reply_by_id(reply_id)
    if reply is None:
        abort(404)
    user = get_current_user()
    review = get_product_review_by_id(reply["review_id"])
    if not delete_product_review_reply(reply_id, user["id"]):
        abort(403)
    if request.form.get("return_to") == "seller" and user.get("role") == "admin":
        return redirect(url_for("seller_reviews", product=request.form.get("product", ""),
                                rating=request.form.get("rating", "")) + f"#admin-review-{review['id']}")
    return redirect(url_for("product_detail", product_id=review["product_id"],
                            rating=request.form.get("rating", ""), sort=request.form.get("sort", "popular"),
                            thread=review["id"])
                    + f"#review-{review['id']}")


@app.get("/my-reviews")
@login_required
def my_reviews():
    user = get_current_user()
    all_reviews = get_reviews_by_user(user["id"])
    selected_rating = request.args.get("rating", "")
    if selected_rating not in {"1", "2", "3", "4", "5"}:
        selected_rating = ""
    selected_product = request.args.get("product", "")
    products = {str(review["product_id"]): review["product_name"] for review in all_reviews}
    if selected_product not in products:
        selected_product = ""
    reviews = [review for review in all_reviews
               if (not selected_rating or str(review["rating"]) == selected_rating)
               and (not selected_product or str(review["product_id"]) == selected_product)]
    return render_template("my_reviews.html", reviews=reviews, products=products,
                           selected_rating=selected_rating, selected_product=selected_product)


@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        username = request.form.get("username", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")

        if not name or len(name) > 80:
            flash("請輸入 1 到 80 個字的姓名。", "danger")
        elif not username or len(username) > 40 or not username.replace("_", "").replace("-", "").isalnum():
            flash("使用者名稱須為 1 到 40 個英數字、底線或連字號。", "danger")
        elif email and ("@" not in email or "." not in email or len(email) > 254):
            flash("請輸入有效的電子郵件地址。", "danger")
        elif len(password) < 8 or len(password) > 256:
            flash("密碼長度需為 8 到 256 個字元。", "danger")
        elif password != confirm_password:
            flash("兩次輸入的密碼不一致。", "danger")
        elif username_exists(username):
            flash("\u9019\u500b\u4f7f\u7528\u8005\u540d\u7a31\u5df2\u6709\u4eba\u4f7f\u7528\uff0c\u8acb\u63db\u4e00\u500b\u3002", "warning")
        else:
            try:
                user_id = create_user(name, username, email, generate_password_hash(password))
            except sqlite3.IntegrityError:
                flash("\u4f7f\u7528\u8005\u540d\u7a31\u6216\u96fb\u5b50\u90f5\u4ef6\u5df2\u88ab\u4f7f\u7528\u3002", "warning")
            else:
                establish_user_session(user_id)
                flash("註冊成功，歡迎加入！", "success")
                return redirect(url_for("index"))
    return render_template("auth.html", mode="register")


@app.route("/login", methods=["GET", "POST"])
def login():
    next_url = request.form.get("next", "") if request.method == "POST" else request.args.get("next", "")
    next_url = safe_local_redirect(next_url, "")
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        attempt_key = hashlib.sha256((request.remote_addr or "unknown").encode()).hexdigest()
        if login_attempts_remaining_window(attempt_key) >= 10:
            flash("\u767b\u5165\u5617\u8a66\u6b21\u6578\u904e\u591a\uff0c\u8acb 15 \u5206\u9418\u5f8c\u518d\u8a66\u3002", "warning")
        else:
            user = get_user_by_username(username)
            password_hash = user["password_hash"] if user else DUMMY_PASSWORD_HASH
            password_matches = len(password) <= 256 and check_password_hash(password_hash, password[:256])
            if user is None or not password_matches:
                record_failed_login(attempt_key)
                flash("\u4f7f\u7528\u8005\u540d\u7a31\u6216\u5bc6\u78bc\u4e0d\u6b63\u78ba\u3002", "danger")
            else:
                clear_login_attempts(attempt_key)
                establish_user_session(user["id"])
                flash(f"\u6b61\u8fce\u56de\u4f86\uff0c{user['username']}\uff01", "success")
                return redirect(next_url or (url_for("seller_dashboard") if user.get("role") == "admin" else url_for("index")))
    return render_template(
        "auth.html",
        mode="login",
        login_required=request.args.get("required") == "1",
        next_url=next_url,
    )


@app.get("/auth/google")
def google_login():
    if google_id_token is None:
        flash("\u5b89\u88dd Google \u9a57\u8b49\u5957\u4ef6\u5f8c\u624d\u80fd\u4f7f\u7528 Google \u767b\u5165\u3002", "warning")
        return redirect(url_for("login"))
    client_id = os.environ.get("GOOGLE_CLIENT_ID")
    if not client_id or not os.environ.get("GOOGLE_CLIENT_SECRET"):
        flash("Google 登入尚未設定，請管理者設定 GOOGLE_CLIENT_ID 與 GOOGLE_CLIENT_SECRET。", "warning")
        return redirect(url_for("login"))
    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    session["google_oauth_state"] = state
    session["google_oauth_nonce"] = nonce
    query = urllib.parse.urlencode({
        "client_id": client_id,
        "redirect_uri": url_for("google_callback", _external=True),
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "nonce": nonce,
        "prompt": "select_account",
    })
    return redirect("https://accounts.google.com/o/oauth2/v2/auth?" + query)


@app.get("/auth/google/callback")
def google_callback():
    expected_state = session.pop("google_oauth_state", None)
    expected_nonce = session.pop("google_oauth_nonce", None)
    if not expected_state or not secrets.compare_digest(expected_state, request.args.get("state", "")):
        flash("Google 登入驗證失敗，請重試。", "danger")
        return redirect(url_for("login"))
    code = request.args.get("code")
    if not code:
        flash("Google 登入未完成，請重試。", "warning")
        return redirect(url_for("login"))
    try:
        token_request = urllib.request.Request(
            "https://oauth2.googleapis.com/token",
            data=urllib.parse.urlencode({
                "code": code,
                "client_id": os.environ["GOOGLE_CLIENT_ID"],
                "client_secret": os.environ["GOOGLE_CLIENT_SECRET"],
                "redirect_uri": url_for("google_callback", _external=True),
                "grant_type": "authorization_code",
            }).encode(),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        with urllib.request.urlopen(token_request, timeout=10) as response:
            token_data = json.loads(response.read())
        id_token = token_data.get("id_token")
        if google_id_token is None:
            raise RuntimeError("Google ID-token verification dependencies are unavailable")
        if not id_token:
            raise ValueError("Missing Google ID token")
        identity = google_id_token.verify_oauth2_token(
            id_token, GoogleAuthRequest(), os.environ["GOOGLE_CLIENT_ID"]
        )
        if (identity.get("aud") != os.environ["GOOGLE_CLIENT_ID"]
                or identity.get("iss") not in ("accounts.google.com", "https://accounts.google.com")
                or int(identity.get("exp", 0)) <= int(datetime.now().timestamp())
                or not expected_nonce or not secrets.compare_digest(expected_nonce, identity.get("nonce", ""))
                or identity.get("email_verified") not in (True, "true")
                or not identity.get("sub") or not identity.get("email")):
            raise ValueError("Invalid Google identity")
        user = get_user_by_google_sub(identity["sub"])
        if not user:
            existing_email_user = get_user_by_email(identity["email"])
            if existing_email_user:
                flash("\u6b64\u96fb\u5b50\u90f5\u4ef6\u5df2\u7531\u53e6\u4e00\u500b\u5e33\u865f\u4f7f\u7528\uff0c\u8acb\u5148\u767b\u5165\u539f\u5e33\u865f\u3002", "warning")
                return redirect(url_for("login"))
            session["pending_google_user"] = {
                "sub": identity["sub"], "email": identity["email"],
                "name": identity.get("name", "")
            }
            return redirect(url_for("google_register"))
    except (KeyError, ValueError, RuntimeError, GoogleAuthError, urllib.error.URLError, TimeoutError, json.JSONDecodeError) as error:
        app.logger.warning("Google OAuth failed: %s", error)
        flash("Google 登入目前無法完成，請稍後再試。", "danger")
        return redirect(url_for("login"))
    establish_user_session(user["id"])
    flash(f"登入成功，歡迎 {user['name']}！", "success")
    return redirect(url_for("seller_dashboard") if user.get("role") == "admin" else url_for("index"))


@app.route("/auth/google/register", methods=["GET", "POST"])
def google_register():
    pending = session.get("pending_google_user")
    if not pending:
        flash("請先使用 Google 帳號驗證。", "warning")
        return redirect(url_for("login"))
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        username = request.form.get("username", "").strip()
        if not name or len(name) > 80:
            flash("姓名請輸入 1 到 80 個字元。", "danger")
        elif not username or len(username) > 40 or not username.replace("_", "").replace("-", "").isalnum():
            flash("使用者名稱須為 1 到 40 個英數字、底線或連字號。", "danger")
        elif username_exists(username):
            flash("這個使用者名稱已有人使用，請換一個。", "warning")
        else:
            try:
                user_id = create_google_user(name, username, pending["email"], pending["sub"],
                                            generate_password_hash(secrets.token_urlsafe(48)))
            except sqlite3.IntegrityError:
                flash("這個使用者名稱已有人使用，請換一個。", "warning")
            else:
                session.pop("pending_google_user", None)
                establish_user_session(user_id)
                flash(f"??????? {name}?", "success")
                return redirect(url_for("index"))
    base = "".join(ch for ch in pending["email"].split("@", 1)[0] if ch.isalnum() or ch in "_-")[:40]
    suggested_username = base or ""
    suffix = 1
    while suggested_username and username_exists(suggested_username):
        suffix += 1
        suggested_username = f"{base[:max(1, 40 - len(str(suffix)))]}{suffix}"
    return render_template("google_register.html", email=pending["email"],
                           google_name=pending.get("name", ""),
                           suggested_username=suggested_username)


@app.route("/profile", methods=["GET", "POST"])
@login_required
def profile():
    user = get_current_user()
    if request.method == "POST":
        action = request.form.get("action")
        if action == "notification_preferences":
            enabled = request.form.get("email_notifications") == "on"
            update_user_email_notifications(user["id"], enabled)
            flash("\u96fb\u5b50\u90f5\u4ef6\u901a\u77e5\u8a2d\u5b9a\u5df2\u66f4\u65b0\u3002", "success")
            return redirect(url_for("profile"))
        if action == "update_profile":
            name = request.form.get("name", "").strip()
            username = request.form.get("username", "").strip()
            email = request.form.get("email", "").strip().lower() if not user.get("google_sub") else user.get("email")
            if not name or len(name) > 80:
                flash("\u59d3\u540d\u9577\u5ea6\u9700\u70ba 1 \u5230 80 \u500b\u5b57\u5143\u3002", "warning")
            elif not username or len(username) > 40 or not username.replace("_", "").replace("-", "").isalnum():
                flash("\u4f7f\u7528\u8005\u540d\u7a31\u683c\u5f0f\u4e0d\u6b63\u78ba\u3002", "warning")
            elif email and (not re.fullmatch(r"[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+", email) or len(email) > 254):
                flash("\u8acb\u8f38\u5165\u6709\u6548\u7684\u96fb\u5b50\u90f5\u4ef6\u5730\u5740\u3002", "warning")
            else:
                try:
                    update_user_profile(user["id"], name, username, email)
                except sqlite3.IntegrityError:
                    flash("\u9019\u500b\u4f7f\u7528\u8005\u540d\u7a31\u6216\u96fb\u5b50\u90f5\u4ef6\u5df2\u88ab\u4f7f\u7528\u3002", "warning")
                else:
                    flash("\u500b\u4eba\u8cc7\u6599\u5df2\u5132\u5b58\u3002", "success")
                return redirect(url_for("profile"))
            return redirect(url_for("profile"))
        photo = request.files.get("avatar")
        extension = Path(photo.filename or "").suffix.lower()
        if not photo or not photo.filename:
            flash("請選擇要上傳的頭貼。", "warning")
        elif extension not in {".jpg", ".jpeg", ".png", ".webp", ".gif"}:
            flash("頭貼格式請使用 JPG、PNG、WebP 或 GIF。", "danger")
        else:
            data = photo.stream.read(5 * 1024 * 1024 + 1)
            if len(data) > 5 * 1024 * 1024:
                flash("頭貼檔案不可超過 5 MB。", "danger")
            else:
                filename = f"{user['id']}-{uuid.uuid4().hex}{extension}"
                avatar_dir = Path(app.root_path) / "static" / "uploads" / "avatars"
                avatar_dir.mkdir(parents=True, exist_ok=True)
                (avatar_dir / filename).write_bytes(data)
                update_user_avatar(user["id"], f"/static/uploads/avatars/{filename}")
                flash("頭貼已更新。", "success")
                return redirect(url_for("profile"))
    return render_template("profile.html", user=user)


@app.get("/users/<int:user_id>")
def public_user_profile(user_id):
    user = get_user_by_id(user_id)
    if user is None:
        abort(404)
    return render_template("public_profile.html", user=user)


@app.route("/change-password", methods=["GET", "POST"])
@login_required
def change_password():
    user = get_current_user()
    if request.method == "POST":
        current_password = request.form.get("current_password", "")
        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")
        if not check_password_hash(user["password_hash"], current_password):
            flash("原密碼不正確。", "danger")
        elif len(password) < 8 or len(password) > 256:
            flash("新密碼長度需為 8 到 256 個字元。", "danger")
        elif password != confirm_password:
            flash("兩次輸入的新密碼不一致。", "danger")
        else:
            update_user_password(user["id"], generate_password_hash(password))
            flash("密碼已更新。", "success")
            return redirect(url_for("change_password"))
    return render_template("change_password.html")


@app.get("/cart")
def cart():
    cart_items, total = get_cart_items()
    return render_template("cart.html", cart_items=cart_items, total=total)


@app.post("/logout")
def logout():
    session.pop("user_id", None)
    flash("你已登出。", "success")
    return redirect(url_for("index"))


@app.get("/favorites")
@login_required
def favorites():
    user = get_current_user()
    products = get_favorite_products(user["id"])
    return render_template("favorites.html", products=products)


@app.post("/favorites/toggle/<int:product_id>")
def favorite_toggle(product_id):
    if get_product_by_id(product_id) is None:
        abort(404)
    user = get_current_user()
    if user is None:
        flash("請先登入會員，再收藏商品。", "warning")
        return redirect(url_for("login"))

    added = toggle_favorite(user["id"], product_id)
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return jsonify({"added": added})
    flash("已加入收藏。" if added else "已取消收藏。", "success")
    source = request.form.get("source")
    if source == "favorites":
        return redirect(url_for("favorites"))
    if source == "listing":
        try:
            scroll_y = max(0, min(int(request.form.get("scroll_y", "0")), 100000))
        except (TypeError, ValueError):
            scroll_y = 0
        return redirect(url_for("index") + f"#scroll-y-{scroll_y}")
    return redirect(url_for("product_detail", product_id=product_id))


@app.get("/orders")
@login_required
def order_history():
    user = get_current_user()
    statuses = {"paid", "shipped", "delivered"}
    selected_status = request.args.get("status", "").strip()
    if selected_status not in statuses:
        selected_status = ""
    orders = get_orders_by_user(user["id"])
    if selected_status:
        orders = [order for order in orders if order["status"] == selected_status]
    return render_template("order_history.html", orders=orders, selected_status=selected_status)


@app.get("/seller")
@seller_required
def seller_dashboard():
    orders = get_admin_orders()
    products = get_all_products()
    counts = {status: sum(order["status"] == status for order in orders)
              for status in ("paid", "shipped", "delivered")}
    return render_template("seller_dashboard.html", counts=counts, product_count=len(products), order_count=len(orders))


@app.get("/seller/orders")
@seller_required
def seller_orders():
    statuses = {"paid", "shipped", "delivered"}
    selected_status = request.args.get("status", "").strip()
    if selected_status not in statuses:
        selected_status = ""
    products = get_all_products()
    selected_product = request.args.get("product", "").strip()
    valid_product_ids = {str(product["id"]) for product in products}
    if selected_product not in valid_product_ids:
        selected_product = ""
    selected_user = request.args.get("user", "").strip()[:80]
    return render_template("seller_orders.html",
                           orders=get_admin_orders(selected_status, selected_product, selected_user),
                           selected_status=selected_status, products=products,
                           selected_product=selected_product, selected_user=selected_user)


@app.get("/seller/reviews")
@seller_required
def seller_reviews():
    products = get_all_products()
    valid_product_ids = {str(product["id"]) for product in products}
    selected_product = request.args.get("product", "")
    if selected_product not in valid_product_ids:
        selected_product = ""
    selected_rating = request.args.get("rating", "")
    if selected_rating not in {"1", "2", "3", "4", "5"}:
        selected_rating = ""
    selected_user = request.args.get("user", "").strip()[:80]
    reviews = get_admin_product_reviews(int(selected_product) if selected_product else None,
                                        int(selected_rating) if selected_rating else None,
                                        selected_user or None)
    return render_template("seller_reviews.html", products=products, reviews=reviews,
                           selected_product=selected_product, selected_rating=selected_rating,
                           selected_user=selected_user)


@app.post("/seller/reviews/<int:review_id>/replies")
@seller_required
def seller_review_reply(review_id):
    review = get_product_review_by_id(review_id)
    if review is None:
        abort(404)
    comment = request.form.get("comment", "").strip()
    if not comment or len(comment) > 1000:
        flash("回覆請填寫 1 到 1000 個字。", "warning")
    else:
        user = get_current_user()
        owner = get_review_owner(review_id)
        add_product_review_reply(review_id, user["id"], comment)
        if owner and owner["user_id"] != user["id"]:
            product = get_product_by_id(owner["product_id"])
            title = f"\u300c{product['name']}\u300d\u7684\u8a55\u8ad6\u6709\u65b0\u56de\u8986" if product else "\u4f60\u7684\u8a55\u8ad6\u6709\u65b0\u56de\u8986"
            link = url_for("product_detail", product_id=owner["product_id"]) + f"#review-{review_id}"
            recipient = add_notification(owner["user_id"], title, comment[:180], "reply", link)
            if recipient and recipient.get("google_sub") and recipient.get("email_notifications"):
                send_notification_email(recipient.get("email"), title, comment[:180], request.url_root.rstrip("/") + link)
        log_admin_action(user["id"], "review_reply", "review", review_id,
                         json.dumps({"reply": comment}, ensure_ascii=False))
        flash("賣家回覆已送出。", "success")
    return redirect(url_for("seller_reviews", product=request.form.get("product", ""),
                            rating=request.form.get("rating", "")) + f"#admin-review-{review_id}")


@app.post("/seller/orders/<int:order_id>/status")
@seller_required
def seller_update_order_status(order_id):
    status = request.form.get("status", "")
    labels = {"paid": "已付款", "shipped": "已出貨", "delivered": "已送達"}
    if status not in labels:
        abort(400)
    user = get_current_user()
    try:
        previous = update_admin_order_status(order_id, status)
    except ValueError as error:
        flash(str(error), "warning")
        return redirect(url_for("seller_orders", status=request.form.get("return_status", ""),
                                product=request.form.get("return_product", ""),
                                user=request.form.get("return_user", "")))
    if previous is None:
        abort(404)
    if previous != status:
        if status in {"shipped", "delivered"}:
            recipient = get_order_notification_recipient(order_id)
            if recipient and recipient.get("google_sub") and recipient.get("email_notifications"):
                title = "Order shipped" if status == "shipped" else "Order delivered"
                message = f"Your order #{order_id} status has been updated."
                send_notification_email(recipient.get("email"), title, message,
                                       request.url_root.rstrip("/") + url_for("order_history"))
        log_admin_action(user["id"], "order_status", "order", order_id,
                         json.dumps({"from": labels[previous], "to": labels[status]}, ensure_ascii=False))
        flash(f"訂單 #{order_id} 狀態已更新為「{labels[status]}」。", "success")
    current_filter = request.form.get("return_status", "")
    next_filter = status if current_filter else current_filter
    return redirect(url_for("seller_orders", status=next_filter,
                            product=request.form.get("return_product", ""),
                            user=request.form.get("return_user", "")))


def seller_product_form_values():
    name = request.form.get("name", "").strip()
    if not name or len(name) > 160:
        raise ValueError("商品名稱請填寫 1 至 160 個字。")
    try:
        price = int(request.form.get("price", ""))
        stock = int(request.form.get("stock", ""))
        raw_rating = request.form.get("rating", "").strip()
        rating = float(raw_rating) if raw_rating else None
    except ValueError as error:
        raise ValueError("價格、庫存和評分請輸入有效數字。") from error
    if price < 0 or stock < 0 or (rating is not None and not 0 <= rating <= 5):
        raise ValueError("價格與庫存不可小於 0，評分需介於 0 至 5。")
    return {
        "name": name, "price": price,
        "description": request.form.get("description", "").strip(),
        "categories": request.form.get("categories", "").strip(),
        "stock": stock, "rating": rating,
        "colors": request.form.get("colors", "").strip(),
        "sizes": request.form.get("sizes", "").strip(),
        "photos": request.form.get("photos", "").strip(),
    }


@app.route("/seller/products", methods=["GET", "POST"])
@seller_required
def seller_products():
    if request.method == "POST":
        try:
            values = seller_product_form_values()
            product_id = add_product(**values)
        except (ValueError, TypeError) as error:
            flash(str(error), "warning")
        else:
            user = get_current_user()
            log_admin_action(user["id"], "product_created", "product", product_id,
                             json.dumps({"name": values["name"], "values": values}, ensure_ascii=False))
            flash("商品已新增。", "success")
            return redirect(url_for("seller_products", category=request.form.get("category_filter", "")))
    categories = get_product_categories()
    selected_category = request.args.get("category", "")
    if selected_category not in categories:
        selected_category = ""
    return render_template("seller_products.html", products=get_all_products(category=selected_category),
                           categories=categories, selected_category=selected_category)


@app.route("/seller/products/<int:product_id>/edit", methods=["GET", "POST"])
@seller_required
def seller_edit_product(product_id):
    product = get_product_by_id(product_id)
    if product is None:
        abort(404)
    if request.method == "POST":
        try:
            values = seller_product_form_values()
            old_values = get_product_admin_values(product_id)
            update_product(product_id, **values)
        except (ValueError, TypeError) as error:
            flash(str(error), "warning")
        else:
            user = get_current_user()
            old_fields = {"name": "name", "price": "price", "description": "description",
                          "categories": "categories", "stock": "stock", "rating": "rating",
                          "colors": "colors", "sizes": "sizes", "photos": "photos"}
            changes = {field: {"before": old_values.get(old_fields[field]), "after": value}
                       for field, value in values.items()
                       if str(old_values.get(old_fields[field]) or "") != str(value or "")}
            log_admin_action(user["id"], "product_updated", "product", product_id,
                             json.dumps({"name": values["name"], "changes": changes}, ensure_ascii=False))
            flash("商品資料已更新。", "success")
            return redirect(url_for("seller_products", category=request.args.get("category", "")))
    return render_template("seller_product_form.html", product=product,
                           categories=get_product_categories())


@app.post("/seller/products/<int:product_id>/delete")
@seller_required
def seller_delete_product(product_id):
    product = get_product_by_id(product_id)
    if product is None:
        abort(404)
    if delete_product(product_id):
        user = get_current_user()
        snapshot = {key: product.get(key) for key in
                    ("name", "price", "desc", "categories", "stock", "colors", "sizes", "photos")}
        log_admin_action(user["id"], "product_deleted", "product", product_id,
                         json.dumps(snapshot, ensure_ascii=False))
        flash("商品已刪除。", "success")
    else:
        flash("此商品有付款中的購物車保留，暫時不能刪除。", "warning")
    return redirect(url_for("seller_products", category=request.form.get("category_filter", "")))


@app.get("/seller/audit")
@seller_required
def seller_audit():
    selected_actor = request.args.get("user", "").strip()
    actor_ids = {str(actor["id"]) for actor in get_admin_audit_actor_options()}
    if selected_actor not in actor_ids:
        selected_actor = ""
    selected_period = request.args.get("period", "")
    if selected_period not in {"today", "week", "month", "3months", "6months", "year"}:
        selected_period = ""
    actions = {"order_status", "product_created", "product_updated", "product_deleted", "review_reply"}
    selected_action = request.args.get("action", "")
    if selected_action not in actions:
        selected_action = ""
    logs = get_admin_audit_logs(actor_id=int(selected_actor) if selected_actor else None,
                                period=selected_period, action=selected_action)
    for log in logs:
        try:
            parsed = json.loads(log["details"])
            log["detail_data"] = parsed if isinstance(parsed, dict) else None
        except (TypeError, json.JSONDecodeError):
            log["detail_data"] = None
    return render_template("seller_audit.html", logs=logs,
                           actors=get_admin_audit_actor_options(), selected_actor=selected_actor,
                           selected_period=selected_period, selected_action=selected_action)


@app.get("/notifications")
@login_required
def notifications():
    return render_template("notifications.html", notifications=get_notifications(get_current_user()["id"]))


@app.post("/notifications/<int:notification_id>/read")
@login_required
def notification_read(notification_id):
    user = get_current_user()
    mark_notification_read(notification_id, user["id"])
    return redirect(safe_local_redirect(request.form.get("return_to", ""), url_for("notifications")))


@app.get("/notifications/<int:notification_id>/open")
@login_required
def notification_open(notification_id):
    user = get_current_user()
    note = next((item for item in get_notifications(user["id"], 100) if item["id"] == notification_id), None)
    if note is None:
        abort(404)
    mark_notification_read(notification_id, user["id"])
    return redirect(safe_local_redirect(note["link"], url_for("notifications")))


@app.post("/notifications/<int:notification_id>/delete")
@login_required
def notification_delete(notification_id):
    user = get_current_user()
    delete_notification(notification_id, user["id"])
    return redirect(url_for("notifications"))


@app.post("/notifications/read-all")
@login_required
def notification_read_all():
    mark_all_notifications_read(get_current_user()["id"])
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return jsonify(ok=True)
    return redirect(url_for("notifications"))


@app.route("/seller/notifications", methods=["GET", "POST"])
@seller_required
def seller_notifications():
    if request.method == "POST":
        title = request.form.get("title", "").strip()
        message = request.form.get("message", "").strip()
        if not title or len(title) > 100 or not message or len(message) > 1000:
            flash("Please provide a title (up to 100 characters) and message (up to 1000 characters).", "warning")
        else:
            recipients = add_broadcast_notification(title, message)
            for recipient in recipients:
                send_notification_email(recipient.get("email"), title, message, request.url_root.rstrip("/") + "/")
            log_admin_action(get_current_user()["id"], "notification_broadcast", "notification",
                             details=json.dumps({"title": title}, ensure_ascii=False))
            flash("Notification sent to all customers.", "success")
    return render_template("seller_notifications.html")


@app.post("/add/<int:product_id>")
def add_to_cart(product_id):
    product = get_product_by_id(product_id)
    if product is None:
        abort(404)
    if get_current_user() is None:
        return redirect(url_for(
            "login",
            required="1",
            next=url_for("product_detail", product_id=product_id),
        ))
    try:
        quantity = int(request.form.get("quantity", "1"))
    except (TypeError, ValueError):
        quantity = 0
    colors = [value.strip() for value in (product.get("colors") or "Default").split(",") if value.strip()]
    sizes = [value.strip() for value in (product.get("sizes") or "One size").split(",") if value.strip()]
    # Keep the server-side accepted options aligned with the modal's fallback
    # values when a product has no color or size options configured.
    colors = colors or ["Default"]
    sizes = sizes or ["One size"]
    color = request.form.get("color", colors[0] if colors else "")
    size = request.form.get("size", sizes[0] if sizes else "")
    if color not in colors or size not in sizes or quantity < 1 or quantity > 99:
        flash("\u8acb\u9078\u64c7\u6709\u6548\u7684\u5546\u54c1\u898f\u683c\u8207\u6578\u91cf\u3002", "warning")
        return redirect(url_for("product_detail", product_id=product_id))
    cart = session.get("cart", {})
    key = f"{product_id}|{color}|{size}"
    existing = cart.get(key, 0)
    if not isinstance(existing, int) or existing < 0:
        existing = 0
    already_in_cart = sum(value for old_key, value in cart.items()
                          if str(old_key).split("|", 1)[0] == str(product_id)
                          and isinstance(value, int) and value > 0)
    if product["stock"] <= 0 or already_in_cart + quantity > product["stock"]:
        flash(f"此商品剩餘 {max(0, product['stock'] - already_in_cart)} 個。", "warning")
        return redirect(url_for("cart"))
    cart[key] = min(existing + quantity, 99)
    session["cart"] = cart
    return_to = safe_local_redirect(
        request.args.get("return_to", ""), url_for("product_detail", product_id=product_id)
    )
    try:
        scroll_y = max(0, min(int(request.form.get("scroll_y", "0")), 100000))
    except (TypeError, ValueError):
        scroll_y = 0
    return_to += f"#scroll-y-{scroll_y}"
    return redirect(return_to)


@app.post("/cart/update/<int:product_id>")
def update_cart_quantity(product_id):
    cart = session.get("cart", {})
    key = request.form.get("cart_key", str(product_id))
    if not key.startswith(f"{product_id}|") and key != str(product_id):
        abort(400)
    try:
        quantity = int(request.form.get("quantity", ""))
    except (TypeError, ValueError):
        return redirect(url_for("cart"))
    product = get_product_by_id(product_id)
    if key in cart and product:
        other_quantity = sum(value for old_key, value in cart.items()
                             if old_key != key and str(old_key).split("|", 1)[0] == str(product_id)
                             and isinstance(value, int) and value > 0)
        max_quantity = min(99, product["stock"] - other_quantity)
        if max_quantity < 1:
            cart.pop(key, None)
        else:
            if quantity > max_quantity:
                flash(f"此商品剩餘 {max_quantity} 個。", "warning")
            cart[key] = min(max(1, quantity), max_quantity)
        session["cart"] = cart
    return redirect(url_for("cart"))


@app.post("/cart/remove/<int:product_id>")
def remove_from_cart(product_id):
    cart = session.get("cart", {})
    key = request.form.get("cart_key", str(product_id))
    if not key.startswith(f"{product_id}|") and key != str(product_id):
        abort(400)
    cart.pop(key, None)

    if cart:
        session["cart"] = cart
    else:
        session.pop("cart", None)

    return redirect(url_for("cart"))


@app.post("/clear")
def clear_cart():
    session.pop("cart", None)
    return redirect(url_for("cart"))


@app.get("/checkout")
def checkout_options():
    cart_items, total = get_cart_items()
    if not cart_items:
        return redirect(url_for("cart"))
    selected_store = session.get("ecpay_selected_store")
    return render_template("checkout_options.html", cart_items=cart_items, total=total, selected_store=selected_store)


@app.post("/checkout/store-map")
@login_required
def checkout_store_map():
    method = request.form.get("shipping_method", "")
    if method not in ("711", "family"):
        abort(400)
    merchant_id = os.environ.get("ECPAY_MERCHANT_ID", "").strip()
    if not merchant_id:
        flash("請先設定綠界商店代號，才能開啟超商選店。", "warning")
        return redirect(url_for("checkout_options"))
    subtype = ecpay_logistics_subtype(method)
    if subtype not in (("UNIMART", "UNIMARTC2C") if method == "711" else ("FAMI", "FAMIC2C")):
        abort(500)
    trade_no = "SL" + uuid.uuid4().hex[:18].upper()
    map_token = ecpay_map_serializer().dumps({"trade_no": trade_no, "method": method})
    reply_url = url_for("ecpay_store_map_reply", token=map_token, _external=True)
    callback_base = os.environ.get("ECPAY_CALLBACK_BASE_URL", "").strip().rstrip("/")
    if callback_base:
        reply_url = callback_base + url_for("ecpay_store_map_reply", token=map_token)
    params = {
        "MerchantID": merchant_id,
        "MerchantTradeNo": trade_no,
        "LogisticsType": "CVS",
        "LogisticsSubType": subtype,
        "IsCollection": "N",
        "ServerReplyURL": reply_url,
    }
    if method == "family":
        params["Device"] = "0"
    stage = os.environ.get("ECPAY_STAGE", "true").strip().lower() in ("1", "true", "yes")
    map_url = "https://logistics-stage.ecpay.com.tw/Express/map" if stage else "https://logistics.ecpay.com.tw/Express/map"
    return render_template("ecpay_store_map.html", map_url=map_url, params=params)


@app.post("/payment/ecpay/store-map/<token>")
def ecpay_store_map_reply(token):
    try:
        state = ecpay_map_serializer().loads(token, max_age=15 * 60)
    except (BadSignature, SignatureExpired):
        abort(400)
    method = state.get("method")
    expected_subtype = ecpay_logistics_subtype(method) if method in ("711", "family") else ""
    data = request.form
    if (not expected_subtype or data.get("MerchantTradeNo") != state.get("trade_no")
            or data.get("LogisticsSubType") != expected_subtype
            or not data.get("CVSStoreName") or not data.get("CVSAddress")):
        abort(400)
    store_name = data.get("CVSStoreName", "").strip()
    store_id = data.get("CVSStoreID", "").strip()
    completion_token = ecpay_map_serializer().dumps({
        "method": method,
        "location": f"{store_name}（{store_id}）" if store_id else store_name,
        "address": data.get("CVSAddress", "").strip(),
    })
    return redirect(url_for("ecpay_store_map_complete", token=completion_token))


@app.get("/checkout/store-map/complete/<token>")
@login_required
def ecpay_store_map_complete(token):
    try:
        selection = ecpay_map_serializer().loads(token, max_age=5 * 60)
    except (BadSignature, SignatureExpired):
        abort(400)
    if selection.get("method") not in ("711", "family"):
        abort(400)
    session["ecpay_selected_store"] = selection
    return redirect(url_for("checkout_options"))


@app.post("/checkout")
@login_required
def checkout():
    cart = session.get("cart", {})
    if not cart:
        return redirect(url_for("index"))

    order_id = None
    try:
        user = get_current_user()
        payment_method = request.form.get("payment_method", "linepay")
        if payment_method not in ("linepay", "ecpay"):
            flash("payment_method", "checkout_validation")
            return redirect(url_for("checkout_options"))
        shipping_method = request.form.get("shipping_method", "")
        if shipping_method not in ("711", "family", "delivery"):
            flash("shipping_method", "checkout_validation")
            return redirect(url_for("checkout_options"))
        recipient_name = request.form.get("recipient_name", "").strip()
        recipient_phone = request.form.get("recipient_phone", "").strip()
        if not recipient_name:
            flash("recipient_name", "checkout_validation")
            return redirect(url_for("checkout_options"))
        if not recipient_phone or not re.fullmatch(r"09\d{8}", recipient_phone):
            flash("recipient_phone", "checkout_validation")
            return redirect(url_for("checkout_options"))
        selected_store = session.get("ecpay_selected_store", {})
        if shipping_method in ("711", "family"):
            if selected_store.get("method") != shipping_method:
                flash(f"pickup_{shipping_method}", "checkout_validation")
                return redirect(url_for("checkout_options"))
            shipping_location = selected_store["location"]
            shipping_address = selected_store["address"]
        else:
            shipping_location = ""
            shipping_address = request.form.get("shipping_address", "").strip()
        if shipping_method == "delivery" and not shipping_address:
            flash("delivery_address", "checkout_validation")
            return redirect(url_for("checkout_options"))
        order_id, total = create_order(
            cart, user_id=user["id"] if user else None, payment_method=payment_method,
            shipping_method=shipping_method, shipping_location=shipping_location,
            shipping_address=shipping_address, recipient_name=recipient_name,
            recipient_phone=recipient_phone,
        )
        snapshots = session.get("checkout_cart_snapshots", {})
        if not isinstance(snapshots, dict):
            snapshots = {}
        snapshots[str(order_id)] = {str(key): int(quantity) for key, quantity in cart.items()}
        session["checkout_cart_snapshots"] = snapshots
        session.pop("ecpay_selected_store", None)
        if payment_method == "ecpay":
            merchant_id = os.environ.get("ECPAY_MERCHANT_ID", "").strip()
            if not merchant_id:
                raise RuntimeError("請在 .env 設定 ECPAY_MERCHANT_ID")
            callback_base = os.environ.get("ECPAY_CALLBACK_BASE_URL", request.url_root.rstrip("/")).rstrip("/")
            callback_parts = urllib.parse.urlsplit(callback_base)
            if callback_parts.scheme != "https" or not callback_parts.netloc:
                raise RuntimeError("ECPAY_CALLBACK_BASE_URL must be a public HTTPS URL")
            item_names = []
            for key, quantity in cart.items():
                product_id = int(str(key).split("|", 1)[0])
                product = get_product_by_id(product_id)
                if product:
                    item_names.append(f"{product['name']} x {int(quantity)}")
            params = {
                "MerchantID": merchant_id,
                "MerchantTradeNo": f"SL{order_id:018d}",
                "MerchantTradeDate": datetime.now().strftime("%Y/%m/%d %H:%M:%S"),
                "PaymentType": "aio",
                "TotalAmount": str(total),
                "TradeDesc": "StyleLab Order",
                "ItemName": "#".join(item_names)[:200],
                "ReturnURL": callback_base + url_for("ecpay_notify"),
                "OrderResultURL": callback_base + url_for("ecpay_result", order_id=order_id, token=ecpay_result_token(order_id)),
                "ChoosePayment": "ALL",
                "EncryptType": "1",
            }
            params["CheckMacValue"] = ecpay_checksum(params)
            return render_template("ecpay_redirect.html", payment_url=ecpay_trade_url(), params=params)
        base_url = linepay_callback_base_url()
        products = []
        for key, quantity in cart.items():
            product_id = int(str(key).split("|", 1)[0])
            product = get_product_by_id(product_id)
            if product:
                products.append({"id": str(product_id), "name": product["name"][:100], "quantity": int(quantity), "price": product["price"]})
        callback_token = linepay_callback_token(order_id)
        info = line_pay_request("/v3/payments/request", {
            "amount": total, "currency": "TWD", "orderId": str(order_id),
            "packages": [{"id": str(order_id), "amount": total, "products": products}],
            "redirectUrls": {
                "confirmUrl": base_url + url_for("linepay_confirm", orderId=order_id, token=callback_token),
                "cancelUrl": base_url + url_for("linepay_cancel", orderId=order_id, token=callback_token),
            },
        })
        transaction_id = info.get("transactionId")
        payment_url = (info.get("paymentUrl") or {}).get("web")
        payment_host = urllib.parse.urlsplit(payment_url or "").hostname or ""
        if (not transaction_id or not payment_url
                or urllib.parse.urlsplit(payment_url).scheme != "https"
                or not (payment_host == "line.me" or payment_host.endswith(".line.me"))):
            raise RuntimeError("LINE Pay returned an invalid payment URL")
        if not set_line_transaction(order_id, transaction_id):
            raise RuntimeError("無法保存 LINE Pay 交易資料，請稍後重試")
        return redirect(payment_url)
    except (ValueError, TypeError, RuntimeError) as error:
        if order_id is not None:
            cancel_order_and_restore_stock(order_id)
            snapshots = session.get("checkout_cart_snapshots", {})
            if isinstance(snapshots, dict):
                snapshots.pop(str(order_id), None)
                session["checkout_cart_snapshots"] = snapshots
        flash(str(error), "warning")
        return redirect(url_for("cart"))


@app.post("/payment/ecpay/notify")
def ecpay_notify():
    if any(len(values) != 1 for _, values in request.form.lists()):
        return "0|Duplicate callback fields", 400
    data = request.form.to_dict(flat=True)
    try:
        valid = hmac.compare_digest(data.get("CheckMacValue", ""), ecpay_checksum(data))
    except RuntimeError:
        return "0|設定錯誤", 500
    try:
        merchant_id = os.environ.get("ECPAY_MERCHANT_ID", "").strip()
        trade_no = data.get("MerchantTradeNo", "")
        if not valid or not merchant_id or data.get("MerchantID") != merchant_id:
            return "0|Invalid payment notification", 400
        if data.get("SimulatePaid") == "1":
            return "1|OK"
        if data.get("RtnCode") != "1":
            return "1|OK"
        if not trade_no.startswith("SL") or not trade_no[2:].isdigit():
            return "0|訂單不存在", 400
        order_id = int(trade_no[2:])
        if trade_no != f"SL{order_id:018d}":
            return "0|Invalid order number", 400
        order = get_order_for_payment(order_id)
        if (not order or order["payment_method"] != "ecpay"
                or int(data.get("TradeAmt", -1)) != order["total"]):
            return "0|訂單資料不符", 400
        if order["status"] == "paid" or complete_ecpay_payment(order_id):
            return "1|OK"
        return "0|訂單狀態不符", 400
    except (TypeError, ValueError):
        return "0|通知資料錯誤", 400


@app.route("/payment/ecpay/result/<int:order_id>", methods=["GET", "POST"])
def ecpay_result(order_id):
    token = request.values.get("token", "")
    if not hmac.compare_digest(token, ecpay_result_token(order_id)):
        flash("找不到這筆綠界訂單。", "warning")
        return redirect(url_for("index"))
    order = get_order_for_payment(order_id)
    if not order or order["payment_method"] != "ecpay":
        flash("找不到這筆綠界訂單。", "warning")
        return redirect(url_for("index"))
    if order.get("user_id") and (get_current_user() or {}).get("id") != order["user_id"]:
        return redirect(url_for("login", next=url_for("order_history")))
    if order["status"] == "paid":
        clear_paid_order_from_cart(order_id)
        return render_template("checkout_success.html", order=get_order_details(order_id))
    flash("付款尚未完成，購物車已保留；完成付款後才會建立訂單。", "info")
    return redirect(url_for("cart") if order["user_id"] else url_for("index"))


@app.get("/payment/linepay/confirm")
def linepay_confirm():
    order_id = request.args.get("orderId", type=int)
    transaction_id = request.args.get("transactionId", type=str)
    order = get_order_for_payment(order_id) if order_id else None
    if (not order or order["payment_method"] != "linepay" or not transaction_id
            or order["line_transaction_id"] != transaction_id
            or not hmac.compare_digest(request.args.get("token", ""), linepay_callback_token(order_id))):
        flash("找不到這筆 LINE Pay 付款資料。", "warning")
        return redirect(url_for("index"))
    if order["status"] == "paid":
        if order.get("user_id") and (get_current_user() or {}).get("id") != order["user_id"]:
            return redirect(url_for("login", next=url_for("order_history")))
        clear_paid_order_from_cart(order_id)
        return render_template("checkout_success.html", order=get_order_details(order_id))
    try:
        confirmed = line_pay_request(
            f"/v3/payments/{urllib.parse.quote(transaction_id, safe='')}/confirm",
            {"amount": order["total"], "currency": "TWD"},
        )
        pay_info = confirmed.get("payInfo") if isinstance(confirmed, dict) else None
        try:
            confirmed_amount = sum(Decimal(str(item["amount"])) for item in pay_info) if isinstance(pay_info, list) else Decimal(-1)
        except (KeyError, TypeError, ValueError, InvalidOperation):
            confirmed_amount = Decimal(-1)
        if (not isinstance(confirmed, dict)
                or str(confirmed.get("transactionId", "")) != transaction_id
                or str(confirmed.get("orderId", "")) != str(order_id)
                or confirmed_amount != Decimal(order["total"])):
            raise RuntimeError("LINE Pay confirmation did not match this order")
    except RuntimeError as error:
        app.logger.warning("LINE Pay confirmation failed for order %s: %s", order_id, error)
        flash("\u7dda\u4e0a\u4ed8\u6b3e\u78ba\u8a8d\u5931\u6557\uff0c\u8acb\u806f\u7d61\u5ba2\u670d\u3002", "danger")
        return redirect(url_for("order_history") if order["user_id"] else url_for("index"))
    if complete_line_payment(order_id, transaction_id):
        if order.get("user_id") and (get_current_user() or {}).get("id") != order["user_id"]:
            return redirect(url_for("login", next=url_for("order_history")))
        clear_paid_order_from_cart(order_id)
        return render_template("checkout_success.html", order=get_order_details(order_id))
    flash("LINE Pay 已回應付款，但訂單狀態尚未更新，請聯絡商店並提供訂單編號。", "warning")
    return redirect(url_for("order_history") if order["user_id"] else url_for("index"))


@app.get("/payment/linepay/cancel")
def linepay_cancel():
    order_id = request.args.get("orderId", type=int)
    token_valid = bool(order_id) and hmac.compare_digest(
        request.args.get("token", ""), linepay_callback_token(order_id)
    )
    if token_valid:
        flash("尚未完成付款，購物車已保留；完成付款後才會建立訂單。", "info")
    else:
        flash("無法確認 LINE Pay 付款狀態，請重新整理購物車確認。", "warning")
    return redirect(url_for("cart"))


if __name__ == "__main__":
    app.run(debug=os.environ.get("FLASK_DEBUG", "").lower() in {"1", "true", "yes"})
