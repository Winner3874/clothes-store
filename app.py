
import os
import json
import secrets
import sqlite3
import base64
import hashlib
import hmac
import uuid
import urllib.parse
import urllib.request
import urllib.error
from datetime import datetime
from functools import wraps

from flask import Flask, abort, flash, redirect, render_template, request, send_from_directory, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

from database import (
    init_db,
    get_all_products,
    get_product_by_id,
    get_product_categories,
    create_order,
    get_order_details,
    create_user,
    get_user_by_username,
    create_or_link_google_user,
    username_exists,
    update_user_password,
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
)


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

app.secret_key = os.environ.get(
    "FLASK_SECRET_KEY",
    "dev-only-change-this-secret-key"
)


def line_pay_request(path, body):
    """Send a signed LINE Pay Online API v3 request."""
    channel_id = os.environ.get("LINE_PAY_CHANNEL_ID", "").strip()
    channel_secret = os.environ.get("LINE_PAY_CHANNEL_SECRET", "").strip()
    if not channel_id or not channel_secret:
        raise RuntimeError("尚未設定 LINE_PAY_CHANNEL_ID / LINE_PAY_CHANNEL_SECRET")
    base_url = os.environ.get("LINE_PAY_API_BASE", "https://sandbox-api-pay.line.me").rstrip("/")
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


def ecpay_result_token(order_id):
    return hmac.new(app.secret_key.encode("utf-8"), f"ecpay:{order_id}".encode(), hashlib.sha256).hexdigest()

# 啟動時確認資料表存在
init_db()


def get_current_user():
    user_id = session.get("user_id")
    if user_id is None:
        return None
    user = get_user_by_id(user_id)
    if user is None:
        session.pop("user_id", None)
    return user


@app.context_processor
def inject_current_user():
    return {"current_user": get_current_user(), "cart_count": sum(q for q in session.get("cart", {}).values() if isinstance(q, int) and q > 0)}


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


def login_required(view):
    @wraps(view)
    def wrapped_view(*args, **kwargs):
        if get_current_user() is None:
            flash("請先登入會員。", "warning")
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapped_view


@app.get("/")
def index():
    search = request.args.get("q", "").strip()
    selected_category = request.args.get("category", "").strip()
    products = get_all_products(search=search, category=selected_category)
    user = get_current_user()
    favorite_product_ids = set(get_favorite_product_ids(user["id"])) if user else set()
    return render_template(
        "index.html",
        products=products,
        categories=get_product_categories(),
        search=search,
        selected_category=selected_category,
        favorite_product_ids=favorite_product_ids,
    )


@app.get("/product/<int:product_id>")
def product_detail(product_id):
    product = get_product_by_id(product_id)
    if product is None:
        abort(404)
    user = get_current_user()
    is_favorite = bool(user and product_id in get_favorite_product_ids(user["id"]))
    return render_template("product_detail.html", product=product, is_favorite=is_favorite)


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
            flash("Username 須為 1 到 40 個英數字、底線或連字號。", "danger")
        elif email and ("@" not in email or "." not in email or len(email) > 254):
            flash("請輸入有效的電子郵件地址。", "danger")
        elif len(password) < 8 or len(password) > 256:
            flash("密碼長度需為 8 到 256 個字元。", "danger")
        elif password != confirm_password:
            flash("兩次輸入的密碼不一致。", "danger")
        elif username_exists(username):
            flash("這個 username 已經有人使用，請換一個。", "warning")
        else:
            try:
                user_id = create_user(name, username, email, generate_password_hash(password))
            except sqlite3.IntegrityError:
                flash("username 或電子郵件已被使用。", "warning")
            else:
                session["user_id"] = user_id
                flash("註冊成功，歡迎加入！", "success")
                return redirect(url_for("index"))
    return render_template("auth.html", mode="register")


@app.route("/login", methods=["GET", "POST"])
def login():
    next_url = request.form.get("next", "") if request.method == "POST" else request.args.get("next", "")
    parsed_next = urllib.parse.urlsplit(next_url)
    if not next_url.startswith("/") or next_url.startswith("//") or parsed_next.netloc or parsed_next.scheme:
        next_url = ""
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        user = get_user_by_username(username)
        if user is None or not check_password_hash(user["password_hash"], password):
            flash("Username 或密碼不正確。", "danger")
        else:
            session["user_id"] = user["id"]
            flash(f"歡迎回來，{user['username']}！", "success")
            return redirect(next_url or url_for("index"))
    return render_template(
        "auth.html",
        mode="login",
        login_required=request.args.get("required") == "1",
        next_url=next_url,
    )


@app.get("/auth/google")
def google_login():
    client_id = os.environ.get("GOOGLE_CLIENT_ID")
    if not client_id or not os.environ.get("GOOGLE_CLIENT_SECRET"):
        flash("Google 登入尚未設定，請管理者設定 GOOGLE_CLIENT_ID 與 GOOGLE_CLIENT_SECRET。", "warning")
        return redirect(url_for("login"))
    state = secrets.token_urlsafe(32)
    session["google_oauth_state"] = state
    query = urllib.parse.urlencode({
        "client_id": client_id,
        "redirect_uri": url_for("google_callback", _external=True),
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "prompt": "select_account",
    })
    return redirect("https://accounts.google.com/o/oauth2/v2/auth?" + query)


@app.get("/auth/google/callback")
def google_callback():
    expected_state = session.pop("google_oauth_state", None)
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
        if not id_token:
            raise ValueError("Missing Google ID token")
        with urllib.request.urlopen("https://oauth2.googleapis.com/tokeninfo?id_token=" + urllib.parse.quote(id_token), timeout=10) as response:
            identity = json.loads(response.read())
        if (identity.get("aud") != os.environ["GOOGLE_CLIENT_ID"]
                or identity.get("iss") not in ("accounts.google.com", "https://accounts.google.com")
                or identity.get("email_verified") != "true"
                or not identity.get("sub") or not identity.get("email")):
            raise ValueError("Invalid Google identity")
        user = create_or_link_google_user(
            identity.get("name", "Google 會員"),
            identity["email"],
            identity["sub"],
            generate_password_hash(secrets.token_urlsafe(48)),
        )
    except (KeyError, ValueError, urllib.error.URLError, TimeoutError, json.JSONDecodeError) as error:
        app.logger.warning("Google OAuth failed: %s", error)
        flash("Google 登入目前無法完成，請稍後再試。", "danger")
        return redirect(url_for("login"))
    session["user_id"] = user["id"]
    flash(f"登入成功，歡迎 {user['name']}！", "success")
    return redirect(url_for("index"))


@app.get("/profile")
@login_required
def profile():
    return render_template("profile.html", user=get_current_user())


@app.route("/change-password", methods=["GET", "POST"])
@login_required
def change_password():
    user = get_current_user()
    if request.method == "POST":
        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")
        if len(password) < 8 or len(password) > 256:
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
    flash("已加入收藏。" if added else "已取消收藏。", "success")
    source = request.form.get("source")
    if source == "favorites":
        return redirect(url_for("favorites"))
    if source == "listing":
        return redirect(url_for("index"))
    return redirect(url_for("product_detail", product_id=product_id))


@app.get("/orders")
@login_required
def order_history():
    user = get_current_user()
    orders = get_orders_by_user(user["id"])
    return render_template("order_history.html", orders=orders)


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
        flash(f"\u76ee\u524d\u5eab\u5b58\u50c5\u5269 {product['stock']} \u4ef6\u3002", "warning")
        return redirect(url_for("cart"))
    cart[key] = min(existing + quantity, 99)
    session["cart"] = cart
    return_to = request.args.get("return_to", "")
    parsed_return = urllib.parse.urlsplit(return_to)
    if (not return_to.startswith("/") or return_to.startswith("//")
            or parsed_return.netloc or parsed_return.scheme):
        return_to = url_for("product_detail", product_id=product_id)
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
    return render_template("checkout_options.html", cart_items=cart_items, total=total)


@app.post("/checkout")
def checkout():
    cart = session.get("cart", {})
    if not cart:
        return redirect(url_for("index"))

    order_id = None
    try:
        user = get_current_user()
        payment_method = request.form.get("payment_method", "linepay")
        if payment_method not in ("linepay", "ecpay"):
            flash("請選擇有效的付款方式。", "warning")
            return redirect(url_for("checkout_options"))
        shipping_method = request.form.get("shipping_method", "")
        if shipping_method not in ("711", "family", "delivery"):
            flash("請選擇收貨方式。", "warning")
            return redirect(url_for("checkout_options"))
        recipient_name = request.form.get("recipient_name", "").strip()
        recipient_phone = request.form.get("recipient_phone", "").strip()
        shipping_location = request.form.get("shipping_location", "").strip() if shipping_method in ("711", "family") else ""
        shipping_address = request.form.get("shipping_address", "").strip()
        if not recipient_name or not recipient_phone or not shipping_address or (shipping_method in ("711", "family") and not shipping_location):
            flash("請填寫收件人、電話和完整的收貨地點。", "warning")
            return redirect(url_for("checkout_options"))
        order_id, total = create_order(
            cart, user_id=user["id"] if user else None, payment_method=payment_method,
            shipping_method=shipping_method, shipping_location=shipping_location,
            shipping_address=shipping_address, recipient_name=recipient_name,
            recipient_phone=recipient_phone,
        )
        if payment_method == "ecpay":
            merchant_id = os.environ.get("ECPAY_MERCHANT_ID", "").strip()
            if not merchant_id:
                raise RuntimeError("請在 .env 設定 ECPAY_MERCHANT_ID")
            callback_base = os.environ.get("ECPAY_CALLBACK_BASE_URL", request.url_root.rstrip("/")).rstrip("/")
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
            session.pop("cart", None)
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
        if not transaction_id or not payment_url:
            raise RuntimeError("LINE Pay 回傳資料不完整，請稍後重試")
        if not set_line_transaction(order_id, transaction_id):
            raise RuntimeError("無法保存 LINE Pay 交易資料，請稍後重試")
        session.pop("cart", None)
        return redirect(payment_url)
    except (ValueError, TypeError, RuntimeError) as error:
        if order_id is not None:
            cancel_order_and_restore_stock(order_id)
        flash(str(error), "warning")
        return redirect(url_for("cart"))


@app.post("/payment/ecpay/notify")
def ecpay_notify():
    data = request.form.to_dict()
    try:
        valid = hmac.compare_digest(data.get("CheckMacValue", ""), ecpay_checksum(data))
    except RuntimeError:
        return "0|設定錯誤", 500
    try:
        merchant_id = os.environ.get("ECPAY_MERCHANT_ID", "").strip()
        trade_no = data.get("MerchantTradeNo", "")
        if not valid or data.get("MerchantID") != merchant_id or data.get("RtnCode") != "1":
            return "0|驗證失敗", 400
        if not trade_no.startswith("SL") or not trade_no[2:].isdigit():
            return "0|訂單不存在", 400
        order_id = int(trade_no[2:])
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
    if order["status"] == "paid":
        return render_template("checkout_success.html", order=get_order_details(order_id))
    flash("付款結果正在確認中，請稍後查看購買紀錄。", "info")
    return redirect(url_for("order_history") if order["user_id"] else url_for("index"))


@app.get("/payment/linepay/confirm")
def linepay_confirm():
    order_id = request.args.get("orderId", type=int)
    transaction_id = request.args.get("transactionId", type=str)
    order = get_order_for_payment(order_id) if order_id else None
    if (not order or not transaction_id or order["line_transaction_id"] != transaction_id
            or not hmac.compare_digest(request.args.get("token", ""), linepay_callback_token(order_id))):
        flash("找不到這筆 LINE Pay 付款資料。", "warning")
        return redirect(url_for("index"))
    if order["status"] == "paid":
        return render_template("checkout_success.html", order=get_order_details(order_id))
    try:
        line_pay_request(f"/v3/payments/{urllib.parse.quote(transaction_id, safe='')}/confirm", {"amount": order["total"], "currency": "TWD"})
    except RuntimeError as error:
        flash(str(error), "danger")
        return redirect(url_for("order_history") if order["user_id"] else url_for("index"))
    if complete_line_payment(order_id, transaction_id):
        return render_template("checkout_success.html", order=get_order_details(order_id))
    flash("LINE Pay 已回應付款，但訂單狀態尚未更新，請聯絡商店並提供訂單編號。", "warning")
    return redirect(url_for("order_history") if order["user_id"] else url_for("index"))


@app.get("/payment/linepay/cancel")
def linepay_cancel():
    order_id = request.args.get("orderId", type=int)
    if order_id and hmac.compare_digest(request.args.get("token", ""), linepay_callback_token(order_id)):
        order = get_order_for_payment(order_id)
        if order and order["payment_method"] == "linepay":
            cancel_order_and_restore_stock(order_id)
    flash("已取消 LINE Pay 付款，商品庫存已釋回。", "info")
    return redirect(url_for("index"))

if __name__ == "__main__":
    app.run(debug=True)
