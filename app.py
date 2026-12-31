import os, sqlite3, hashlib, secrets, time
from functools import wraps
from decimal import Decimal, ROUND_HALF_UP
import requests
from flask import Flask, render_template, request, redirect, url_for, session, flash, jsonify

app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY", "CHANGE_THIS_SECRET_BEFORE_DEPLOY")
DB_PATH = os.getenv("DB_PATH", "panel.db")
TGLUX_URL = "https://smmtglux.com/api/v2"
TGLUX_KEY = os.getenv("TGLUX_API_KEY", "")
NOBITEX_URL = "https://apiv2.nobitex.ir/market/stats"
ADMIN_USER = os.getenv("ADMIN_USER", "admin")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")

def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS users(
            id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL, balance REAL NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS orders(
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
            provider_order TEXT NOT NULL, service_id INTEGER NOT NULL,
            service_name TEXT NOT NULL, link TEXT NOT NULL, quantity INTEGER NOT NULL,
            price_toman REAL NOT NULL, status TEXT NOT NULL, created_at INTEGER NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS settings(
            key TEXT PRIMARY KEY, value TEXT NOT NULL)""")
        c.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('markup','20')")

def pw_hash(password, salt=None):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 180000).hex()
    return f"{salt}${digest}"

def check_pw(password, stored):
    try:
        salt, digest = stored.split("$", 1)
        return secrets.compare_digest(pw_hash(password, salt).split("$",1)[1], digest)
    except Exception:
        return False

def tglux(action, **data):
    if not TGLUX_KEY:
        raise RuntimeError("کلید TGLUX_API_KEY روی سرور تنظیم نشده است.")
    payload = {"key": TGLUX_KEY, "action": action}
    payload.update(data)
    r = requests.post(TGLUX_URL, data=payload, timeout=25)
    r.raise_for_status()
    result = r.json()
    if isinstance(result, dict) and result.get("error"):
        raise RuntimeError(result["error"])
    return result

def toman_usdt():
    r = requests.get(NOBITEX_URL, params={"srcCurrency":"usdt","dstCurrency":"rls"}, timeout=15)
    r.raise_for_status()
    data = r.json()
    if data.get("status") != "ok":
        raise RuntimeError("دریافت نرخ نوبیتکس ناموفق بود.")
    market = data.get("stats", {}).get("usdt-rls", {})
    # Nobitex RLS prices are rial; convert to toman.
    rial = Decimal(str(market.get("latest") or market.get("bestBuy")))
    return (rial / Decimal("10")).quantize(Decimal("1"), rounding=ROUND_HALF_UP)

def markup():
    with db() as c:
        row = c.execute("SELECT value FROM settings WHERE key='markup'").fetchone()
    return Decimal(row["value"] if row else "20")

def price_toman(rate_usd, quantity, service_type="default"):
    fx = toman_usdt()
    rate = Decimal(str(rate_usd))
    units = Decimal("1") if str(service_type).lower() == "package" else Decimal(str(quantity)) / Decimal("1000")
    total = rate * units * fx * (Decimal("1") + markup()/Decimal("100"))
    return total.quantize(Decimal("1"), rounding=ROUND_HALF_UP)

def login_required(fn):
    @wraps(fn)
    def wrapped(*a, **kw):
        if not session.get("user_id"):
            return redirect(url_for("login"))
        return fn(*a, **kw)
    return wrapped

def admin_required(fn):
    @wraps(fn)
    def wrapped(*a, **kw):
        if not session.get("is_admin"):
            flash("دسترسی مدیر لازم است.")
            return redirect(url_for("login"))
        return fn(*a, **kw)
    return wrapped

@app.context_processor
def common():
    return {"logged_in": bool(session.get("user_id")), "username": session.get("username"),
            "is_admin": bool(session.get("is_admin"))}

@app.route("/")
def index():
    return render_template("index.html")

@app.route("/register", methods=["GET","POST"])
def register():
    if request.method == "POST":
        username = request.form.get("username","").strip()
        password = request.form.get("password","")
        if len(username) < 3 or len(password) < 8:
            flash("نام کاربری حداقل ۳ و رمز عبور حداقل ۸ کاراکتر باشد.")
        else:
            try:
                with db() as c:
                    c.execute("INSERT INTO users(username,password_hash,created_at) VALUES(?,?,?)",
                              (username,pw_hash(password),int(time.time())))
                flash("حساب ساخته شد؛ حالا وارد شو.")
                return redirect(url_for("login"))
            except sqlite3.IntegrityError:
                flash("این نام کاربری قبلاً ثبت شده.")
    return render_template("auth.html", mode="register")

@app.route("/login", methods=["GET","POST"])
def login():
    if request.method == "POST":
        u=request.form.get("username","").strip()
        p=request.form.get("password","")
        if u == ADMIN_USER and ADMIN_PASSWORD and secrets.compare_digest(p, ADMIN_PASSWORD):
            session.update(is_admin=True, username=u)
            return redirect(url_for("admin"))
        with db() as c:
            user=c.execute("SELECT * FROM users WHERE username=?",(u,)).fetchone()
        if user and check_pw(p,user["password_hash"]):
            session.update(user_id=user["id"],username=user["username"])
            return redirect(url_for("services"))
        flash("نام کاربری یا رمز عبور اشتباه است.")
    return render_template("auth.html", mode="login")

@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("index"))

@app.route("/services")
def services():
    try:
        items=tglux("services")
        fx=toman_usdt()
        for s in items:
            try:
                if str(s.get("type","default")).lower()=="package":
                    s["price_display"]=price_toman(s["rate"],1,"package")
                else:
                    s["price_display"]=price_toman(s["rate"],1000)
            except Exception:
                s["price_display"]=None
        return render_template("services.html", services=items, fx=fx, markup=markup())
    except Exception as e:
        flash("دریافت سرویس‌ها ناموفق بود: "+str(e))
        return render_template("services.html", services=[], fx=None, markup=markup())

@app.route("/order", methods=["POST"])
@login_required
def order():
    try:
        sid=int(request.form["service"])
        qty=int(request.form.get("quantity") or "1")
        link=request.form.get("link","").strip()
        if not link.startswith(("https://","http://")):
            raise ValueError("لینک معتبر وارد کن.")
        items=tglux("services")
        svc=next((x for x in items if int(x["service"])==sid),None)
        if not svc: raise ValueError("سرویس پیدا نشد.")
        if str(svc.get("type","default")).lower()=="package":
            qty=1
            charge=price_toman(svc["rate"],1,"package")
        else:
            if qty < int(svc["min"]) or qty > int(svc["max"]):
                raise ValueError(f"تعداد باید بین {svc['min']} و {svc['max']} باشد.")
            charge=price_toman(svc["rate"],qty)
        with db() as c:
            user=c.execute("SELECT * FROM users WHERE id=?",(session["user_id"],)).fetchone()
            if not user or Decimal(str(user["balance"])) < charge:
                raise ValueError("موجودی کیف پول کافی نیست.")
        result=tglux("add",service=sid,link=link,quantity=qty)
        provider_id=str(result["order"])
        with db() as c:
            c.execute("UPDATE users SET balance=balance-? WHERE id=?",(float(charge),session["user_id"]))
            c.execute("""INSERT INTO orders(user_id,provider_order,service_id,service_name,link,quantity,price_toman,status,created_at)
                         VALUES(?,?,?,?,?,?,?,?,?)""",
                      (session["user_id"],provider_id,sid,svc["name"],link,qty,float(charge),"Pending",int(time.time())))
        flash("سفارش با موفقیت ثبت شد.")
    except Exception as e:
        flash("ثبت سفارش انجام نشد: "+str(e))
    return redirect(url_for("my_orders"))

@app.route("/orders")
@login_required
def my_orders():
    with db() as c:
        rows=c.execute("SELECT * FROM orders WHERE user_id=? ORDER BY id DESC",(session["user_id"],)).fetchall()
        user=c.execute("SELECT balance FROM users WHERE id=?",(session["user_id"],)).fetchone()
    return render_template("orders.html", orders=rows, balance=user["balance"] if user else 0)

@app.route("/admin")
@admin_required
def admin():
    with db() as c:
        users=c.execute("SELECT id,username,balance,created_at FROM users ORDER BY id DESC").fetchall()
        orders=c.execute("SELECT * FROM orders ORDER BY id DESC LIMIT 100").fetchall()
    return render_template("admin.html",users=users,orders=orders,markup=markup())

@app.route("/admin/credit",methods=["POST"])
@admin_required
def credit():
    try:
        uid=int(request.form["user_id"]); amount=float(request.form["amount"])
        if amount<=0: raise ValueError()
        with db() as c: c.execute("UPDATE users SET balance=balance+? WHERE id=?",(amount,uid))
        flash("موجودی کاربر افزایش یافت.")
    except Exception:
        flash("اطلاعات افزایش موجودی معتبر نیست.")
    return redirect(url_for("admin"))

@app.route("/admin/markup",methods=["POST"])
@admin_required
def set_markup():
    try:
        value=Decimal(request.form["markup"])
        if value<0 or value>500: raise ValueError()
        with db() as c: c.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('markup',?)",(str(value),))
        flash("درصد سود ذخیره شد.")
    except Exception:
        flash("درصد سود نامعتبر است.")
    return redirect(url_for("admin"))

@app.route("/health")
def health():
    return jsonify(ok=True)

init_db()
if __name__ == "__main__":
    app.run(host="0.0.0.0",port=int(os.getenv("PORT","8000")))
