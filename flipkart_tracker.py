"""
Flipkart mapped-product tracker
Install:  pip install flask playwright pillow imagehash
          (uses Microsoft Edge, no browser download needed)
Run:      python flipkart_tracker.py   then open http://127.0.0.1:5000
"""
import hashlib, hmac, io, json, os, re, sqlite3, ssl, threading, time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse, parse_qs, unquote

from flask import Flask, request, jsonify, session, redirect, send_file

DB = "tracker.db"
DATABASE_URL = os.environ.get("DATABASE_URL")  # set on Render (Postgres)
PASSWORD = os.environ.get("APP_PASSWORD")
HOSTED = bool(os.environ.get("VERCEL") or os.environ.get("RENDER"))  # hosted site only shows data
if HOSTED and not (PASSWORD and DATABASE_URL):
    raise SystemExit("Set APP_PASSWORD and DATABASE_URL")
CHANNEL = os.environ.get("BROWSER_CHANNEL", "msedge" if os.name == "nt" else "") or None
DELAY = 5  # seconds between products
app = Flask(__name__)
app.secret_key = hashlib.sha256(("key:" + PASSWORD).encode()).hexdigest() if PASSWORD else os.urandom(32)
app.config.update(SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_SECURE=HOSTED,
                  PERMANENT_SESSION_LIFETIME=30 * 86400)
lock = threading.Lock()  # only one refresh at a time
problem = ""


class Rows(list):
    def fetchall(self):
        return self

    def fetchone(self):
        return self[0] if self else None


class Database:
    def __init__(self):
        if DATABASE_URL:
            import pg8000.dbapi  # pure Python, no DLL for Windows to block
            u = urlparse(DATABASE_URL.strip())
            local = u.hostname in ("localhost", "127.0.0.1") or "." not in u.hostname
            self.con = pg8000.dbapi.connect(
                user=unquote(u.username), password=unquote(u.password or ""), host=u.hostname,
                port=u.port or 5432, database=u.path.lstrip("/"), timeout=30,
                ssl_context=None if local else ssl.create_default_context())
        else:
            self.con = sqlite3.connect(DB, timeout=30)
            self.con.row_factory = sqlite3.Row

    def execute(self, sql, args=()):
        if not DATABASE_URL:
            return self.con.execute(sql, args)
        cur = self.con.cursor()
        cur.execute(sql.replace("%", "%%").replace("?", "%s"), args)
        names = [d[0] for d in cur.description or []]
        return Rows(dict(zip(names, r)) for r in cur.fetchall()) if names else Rows()


@contextmanager
def db():
    d = Database()
    try:
        yield d
        d.con.commit()
    finally:
        d.con.close()


with db() as con:
    con.execute("""CREATE TABLE IF NOT EXISTS products(
        pid TEXT PRIMARY KEY, url TEXT, name TEXT, expected DOUBLE PRECISION,
        price DOUBLE PRECISION, seller TEXT, old_seller TEXT,
        image TEXT, old_image TEXT, hash TEXT, old_hash TEXT,
        status TEXT DEFAULT 'Not checked', checked TEXT)""")
    if not DATABASE_URL:  # upgrade an older local tracker.db
        have = [c["name"] for c in con.execute("PRAGMA table_info(products)")]
        for col in ("seller", "old_seller"):
            if col not in have:
                con.execute(f"ALTER TABLE products ADD COLUMN {col} TEXT")


def clean_link(url):
    u = urlparse(url.strip())
    pid = parse_qs(u.query).get("pid", [""])[0]
    if u.hostname not in ("www.flipkart.com", "flipkart.com") or not pid.isalnum():
        raise ValueError("not a Flipkart product link")
    return pid, f"https://www.flipkart.com{u.path}?pid={pid}"


def fulfilled_by(text):
    m = re.search(r"Full?filled by[\s:]*([^\n]+)", text, re.I)
    return re.sub(r"\s*\d\.\d.*$", "", m.group(1)).strip() if m else ""  # drop rating


def read_fulfiller(page):
    line = page.get_by_text(re.compile(r"Full?filled\s+by", re.I))
    page.mouse.move(600, 500)
    for _ in range(20):  # the line loads only after scrolling down to it
        if line.count():
            name = fulfilled_by(line.first.inner_text())
            if not name:  # name can sit in the block around the label
                name = fulfilled_by(line.first.locator("..").inner_text())
            if name:
                return name
        page.mouse.wheel(0, 500)
        page.wait_for_timeout(600)
    return ""


def read_page(page, url):
    import imagehash
    from PIL import Image
    page.goto(url, timeout=45000, wait_until="domcontentloaded")
    page.wait_for_timeout(2000)
    product = None
    for text in page.locator('script[type="application/ld+json"]').all_text_contents():
        data = json.loads(text)
        for item in data if isinstance(data, list) else [data]:
            if item.get("@type") == "Product":
                product = item
    if not product:
        raise ValueError("product data not found")
    offer = product.get("offers") or {}
    if isinstance(offer, list):
        offer = offer[0]
    image = product.get("image")
    if isinstance(image, list):
        image = image[0]
    seller = read_fulfiller(page)
    raw = page.request.get(image).body()
    return {
        "price": float(str(offer["price"]).replace(",", "")),
        "stock": "OutOfStock" not in str(offer.get("availability", "")),
        "image": image,
        "seller": seller,
        "hash": str(imagehash.phash(Image.open(io.BytesIO(raw)))),
    }


def compare(row, new):
    import imagehash
    issues = []
    if not new["stock"]:
        issues.append("Out of stock")
    if abs(new["price"] - row["expected"]) >= 1:
        issues.append("Price changed")
    if row["old_hash"] and imagehash.hex_to_hash(new["hash"]) - imagehash.hex_to_hash(row["old_hash"]) > 6:
        issues.append("Image changed")
    if row["old_seller"] and new["seller"] and new["seller"] != row["old_seller"]:
        issues.append("Fulfiller changed")
    return ", ".join(issues) or "OK"


def refresh_all():
    global problem
    problem = ""
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            browser = p.chromium.launch(channel=CHANNEL)
            page = browser.new_page(viewport={"width": 1366, "height": 800})
            with db() as con:
                rows = con.execute("SELECT * FROM products ORDER BY checked").fetchall()
            for row in rows:
                now = datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%d-%m %H:%M")
                try:
                    n = read_page(page, row["url"])
                    with db() as con:
                        # read again: the price may have been edited during the check
                        cur = con.execute("SELECT * FROM products WHERE pid=?", (row["pid"],)).fetchone()
                        if cur:
                            con.execute("""UPDATE products SET price=?, image=?, hash=?, seller=?,
                                old_seller=COALESCE(NULLIF(old_seller,''),?),
                                old_image=COALESCE(old_image,?), old_hash=COALESCE(old_hash,?),
                                status=?, checked=? WHERE pid=?""",
                                (n["price"], n["image"], n["hash"], n["seller"], n["seller"], n["image"], n["hash"],
                                 compare(cur, n), now, row["pid"]))
                except Exception as e:
                    print(row["pid"], e)
                    with db() as con:
                        con.execute("UPDATE products SET status='Check failed', checked=? WHERE pid=?",
                                    (now, row["pid"]))
                time.sleep(DELAY)
            browser.close()
    except Exception as e:
        print(e)
        problem = "Could not start the check. See the PowerShell window."
    finally:
        lock.release()


@app.post("/refresh")
def refresh():
    if not HOSTED and lock.acquire(blocking=False):
        threading.Thread(target=refresh_all, daemon=True).start()
    return jsonify(ok=True)


def save(link, name, price):
    pid, url = clean_link(link or "")
    name = (name or "").strip()
    price = float(str(price or "").replace(",", ""))
    if not name or not 0 < price < 10**7:
        raise ValueError("enter a name and a price above 0")
    with db() as con:
        con.execute("""INSERT INTO products(pid,url,name,expected) VALUES(?,?,?,?)
            ON CONFLICT(pid) DO UPDATE SET url=excluded.url, name=excluded.name,
            expected=excluded.expected, status='Not checked'""", (pid, url, name, price))


@app.post("/add")
def add():
    f = request.form
    try:
        save(f.get("link"), f.get("name"), f.get("price"))
    except ValueError as e:
        return jsonify(error=str(e)), 400
    return jsonify(ok=True)


@app.get("/products")
def products():
    with db() as con:
        rows = [dict(r) for r in con.execute("SELECT * FROM products")]
    return jsonify(rows=rows, running=lock.locked(), problem=problem, can_check=not HOSTED)


@app.post("/accept/<pid>")
def accept(pid):
    with db() as con:
        con.execute("""UPDATE products SET expected=price, old_image=image, old_hash=hash,
            old_seller=COALESCE(NULLIF(seller,''),old_seller),
            status=CASE WHEN status LIKE '%Out of stock%' THEN 'Out of stock' ELSE 'OK' END
            WHERE pid=? AND status LIKE '%changed%'""", (pid,))
    return jsonify(ok=True)


@app.post("/price/<pid>")
def set_price(pid):
    try:
        new = float(request.form.get("price", "").replace(",", ""))
        if not 0 < new < 10**7:
            raise ValueError
    except ValueError:
        return jsonify(error="enter a price above 0"), 400
    with db() as con:
        row = con.execute("SELECT * FROM products WHERE pid=?", (pid,)).fetchone()
        if not row:
            return jsonify(error="product not found"), 404
        status = row["status"]
        if status not in ("Not checked", "Check failed"):
            issues = [x for x in status.split(", ") if x not in ("OK", "Price changed")]
            if abs(row["price"] - new) >= 1:
                issues.append("Price changed")
            status = ", ".join(issues) or "OK"
        con.execute("UPDATE products SET expected=?, status=? WHERE pid=?", (new, status, pid))
    return jsonify(ok=True)


@app.post("/delete/<pid>")
def delete(pid):
    with db() as con:
        con.execute("DELETE FROM products WHERE pid=?", (pid,))
    return jsonify(ok=True)


STYLE = """<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Mapped product tracker</title>
<style>
*{box-sizing:border-box}
body{font-family:system-ui,sans-serif;margin:0;color:#172337;background:#f3f6fb}
header{background:#2874f0;color:#fff;padding:14px 16px;display:flex;justify-content:space-between;align-items:center;gap:8px}
header h1{font-size:1.2rem;margin:0}header a{color:#fff}
main{max-width:1100px;margin:auto;padding:16px}
input,button{font:inherit;font-size:16px;padding:11px 14px;border:1px solid #c5cedd;border-radius:8px;background:#fff;color:#172337;min-width:0}
button{cursor:pointer}button:disabled{opacity:.6}:focus-visible{outline:3px solid #ffb300}
.main,.chip[aria-pressed=true]{background:#2874f0;border-color:#2874f0;color:#fff}
.danger{color:#b3261e}
.panel{background:#fff;border:1px solid #dde3ee;border-radius:12px;padding:14px}
.add{display:grid;gap:10px;grid-template-columns:3fr 2fr 1fr auto}
.tools{display:flex;flex-wrap:wrap;gap:10px;margin:12px 0}.tools input{flex:1}
#chips{display:flex;gap:8px;overflow-x:auto;padding:12px 2px 2px}.chip{white-space:nowrap;border-radius:20px;padding:8px 14px}
#list{display:grid;gap:12px;grid-template-columns:repeat(auto-fill,minmax(300px,1fr))}
article{background:#fff;border:1px solid #dde3ee;border-top:5px solid #2e9e5b;border-radius:12px;padding:14px;display:flex;flex-direction:column;gap:10px;overflow-wrap:anywhere}
article.bad{border-top-color:#d93025}article.wait{border-top-color:#c5cedd}
article p{margin:0}a{color:#1a5fd0}
.pics{display:flex;gap:12px}figure{margin:0;text-align:center;font-size:.75rem}img{display:block;width:90px;height:116px;object-fit:contain}
.acts{display:flex;flex-wrap:wrap;gap:8px;margin-top:auto}.acts button{flex:1}
dialog{border:0;border-radius:14px;padding:20px;width:min(360px,92vw)}dialog::backdrop{background:#0008}
dialog input{width:100%}
#note{color:#b3261e}
.btn{padding:11px 14px;border:1px solid #c5cedd;border-radius:8px;background:#fff;text-decoration:none;color:#172337}
.sheet{grid-column:1/-1;overflow-x:auto;background:#fff;border:1px solid #c5cedd}
table{border-collapse:collapse;width:100%;min-width:760px}th,td{border:1px solid #dde3ee;padding:8px;text-align:left}
th{background:#e8f3ec}tr.bad{background:#fdecec}td .acts{flex-wrap:nowrap}td img{width:45px;height:58px}
@media(max-width:700px){.add{grid-template-columns:1fr}main{padding:12px}#list{grid-template-columns:1fr}}
</style>
"""

LOGIN = STYLE + """<header><h1>Mapped product tracker</h1></header>
<main style="max-width:380px"><form class="panel" method="post" style="display:grid;gap:10px">
<label for="pw">Password</label><input id="pw" type="password" name="password" required autofocus>
<button class="main">Log in</button><p id="note">MESSAGE</p></form></main>"""

HTML = STYLE + """<header><h1>Mapped product tracker</h1>LOGOUT</header>
<main>
<form class="panel add" onsubmit="addOne(event)">
<input name="link" placeholder="Flipkart product link" aria-label="Product link" required>
<input name="name" placeholder="Product name" aria-label="Product name" required>
<input name="price" type="number" min="1" step="0.01" placeholder="Price (₹)" aria-label="Price" required>
<button class="main">Add product</button>
</form>
<p id="note" role="alert"></p>
<div id="chips"></div>
<div class="tools"><input id="q" placeholder="Search by name" aria-label="Search by name" oninput="draw()">
<button id="go" onclick="refresh()">Refresh now</button>
<button id="view" onclick="toggle()"></button><a class="btn" href="/export">Download Excel</a></div>
<div id="list"></div>
</main>
<dialog id="box"><form method="dialog">
<h2 id="title" style="margin-top:0;font-size:1.15rem"></h2><p id="text"></p>
<input id="value" type="number" min="1" step="0.01" aria-label="New price">
<div class="acts" style="margin-top:14px"><button value="cancel" formnovalidate>Cancel</button><button id="ok" value="ok"></button></div>
</form></dialog>
<script>
const FILTERS=['All','OK','Price changed','Image changed','Fulfiller changed','Out of stock','Check failed'];
let rows=[], table=true, filter='All', again=false, timer;
const $=id=>document.getElementById(id);
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>'&#'+c.charCodeAt(0)+';');
const match=(r,f)=>f=='All'||r.status.includes(f);
const pic=(u,t)=>u?`<figure><img src="${esc(u)}" alt="${t} image">${t}</figure>`:'';
async function call(url,opt){
  try{const res=await fetch(url,opt);
    if(res.status==401){location.href='/login';return null}
    const d=await res.json();
    if(!res.ok) throw new Error(d.error||'Request failed');return d;
  }catch(e){$('note').textContent=e.message;return null}
}
async function load(){
  clearTimeout(timer);
  const d=await call('/products'); if(!d) return;
  rows=d.rows; if(d.problem) $('note').textContent=d.problem;
  $('go').disabled=d.running; $('go').textContent=d.running?'Checking...':'Refresh now';
  $('go').hidden=!d.can_check;
  draw();
  if(d.running) timer=setTimeout(load,4000);
  else if(again){again=false;refresh()}
}
function pick(i){filter=FILTERS[i];draw()}
function toggle(){table=!table;draw()}
function buttons(r){return `<div class="acts">${r.status.includes('changed')?`<button class="main" onclick="act('accept','${esc(r.pid)}')">Accept change</button>`:''}
  <button onclick="editPrice('${esc(r.pid)}')">Edit price</button>
  <button class="danger" onclick="removeOne('${esc(r.pid)}')">Delete</button></div>`}
function sheet(list){return `<div class="sheet"><table><tr><th>Product<th>Saved<th>Live<th>Your price<th>Last seen<th>Fulfilled by<th>Status<th>Actions</tr>${list.map(r=>`<tr class="${['OK','Not checked'].includes(r.status)?'':'bad'}">
  <td><a href="${esc(r.url)}" target="_blank" rel="noopener">${esc(r.name)}</a><td>${pic(r.old_image,'Saved')}<td>${pic(r.image,'Live')}
  <td>₹${r.expected}<td>${r.price==null?'':'₹'+r.price}<td>${esc(r.seller||'Not found')}<td><b>${esc(r.status)}</b><br><small>${esc(r.checked)}</small><td>${buttons(r)}</tr>`).join('')}</table></div>`}
function draw(){
  $('view').textContent=table?'Card view':'Table view';
  $('chips').innerHTML=FILTERS.map((f,i)=>`<button class="chip" aria-pressed="${f==filter}" onclick="pick(${i})">${f} (${rows.filter(r=>match(r,f)).length})</button>`).join('');
  const q=$('q').value.toLowerCase();
  const shown=rows.filter(r=>match(r,filter)&&r.name.toLowerCase().includes(q))
    .sort((a,b)=>(a.status=='OK')-(b.status=='OK'));
  $('list').innerHTML=(table&&shown.length?sheet(shown):shown.map(r=>`<article class="${r.status=='OK'?'':r.status=='Not checked'?'wait':'bad'}">
    <a href="${esc(r.url)}" target="_blank" rel="noopener">${esc(r.name)}</a>
    <div class="pics">${pic(r.old_image,'Saved')}${pic(r.image,'Live')}</div>
    <p>Your price ₹${r.expected}${r.price==null?'':', last seen ₹'+r.price}</p>
    <p>Fulfilled by: ${esc(r.seller||'Not found')}</p>
    <p><b>${esc(r.status)}</b> <small>${esc(r.checked)}</small></p>
    ${buttons(r)}</article>`).join(''))
    ||`<p>${rows.length?'No products match.':'No products yet. Add your first one above.'}</p>`;
}
function ask(title,text,ok,value){
  const box=$('box'), input=$('value');
  $('title').textContent=title; $('text').textContent=text; $('ok').textContent=ok;
  $('ok').className=ok=='Delete'?'danger':'main';
  input.hidden=input.disabled=value===undefined; input.required=!input.hidden; input.value=value??'';
  box.returnValue=''; box.showModal();
  return new Promise(done=>box.onclose=()=>done(box.returnValue=='ok'?(input.hidden?true:input.value):null));
}
async function refresh(){$('note').textContent='';await call('/refresh',{method:'POST'});load()}
async function act(a,id){await call(`/${a}/${id}`,{method:'POST'});load()}
async function removeOne(id){
  const r=rows.find(x=>x.pid===id);
  if(await ask('Delete product?',r.name,'Delete')) act('delete',id);
}
async function editPrice(id){
  const r=rows.find(x=>x.pid===id);
  const value=await ask('Edit price',r.name,'Save price',r.expected);
  if(value===null) return;
  const f=new FormData(); f.append('price',value); $('note').textContent='';
  await call('/price/'+id,{method:'POST',body:f}); load();
}
async function addOne(e){
  e.preventDefault(); const form=e.target; $('note').textContent='';
  if(await call('/add',{method:'POST',body:new FormData(form)})){form.reset();again=true;load()}
}
refresh();
</script>"""


@app.before_request
def require_login():
    if PASSWORD and request.path != "/login" and not session.get("ok"):
        if request.path == "/":
            return redirect("/login")
        return jsonify(error="please log in"), 401


@app.route("/login", methods=["GET", "POST"])
def login():
    message = ""
    if request.method == "POST":
        if PASSWORD and hmac.compare_digest(request.form.get("password", "").encode(), PASSWORD.encode()):
            session.permanent = True
            session["ok"] = True
            return redirect("/")
        time.sleep(2)  # slow down password guessing
        message = "Wrong password"
    return LOGIN.replace("MESSAGE", message)


@app.get("/logout")
def logout():
    session.clear()
    return redirect("/login")


@app.get("/export")
def export():
    from openpyxl import Workbook
    cols = {"name": "Product name", "url": "Link", "expected": "Your price", "price": "Last seen price",
            "seller": "Fulfilled by", "status": "Status", "checked": "Last checked"}
    book = Workbook()
    sheet = book.active
    sheet.append(list(cols.values()))
    with db() as con:
        for row in con.execute("SELECT * FROM products ORDER BY name").fetchall():
            sheet.append([row[c] for c in cols])
            for cell in sheet[sheet.max_row]:
                if cell.data_type == "f":  # keep text such as =abc as text
                    cell.data_type = "s"
    for letter, width in zip("ABCDEFG", (34, 60, 13, 17, 22, 26, 15)):
        sheet.column_dimensions[letter].width = width
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    out = io.BytesIO()
    book.save(out)
    out.seek(0)
    return send_file(out, as_attachment=True, download_name="products.xlsx")


@app.get("/")
def home():
    return HTML.replace("LOGOUT", '<a href="/logout">Log out</a>' if PASSWORD else "")


if __name__ == "__main__":
    app.run(port=5000)