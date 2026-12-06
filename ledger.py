"""Shop ledger and safety rules. The model proposes; only this code writes."""
import json, math, os, re, sqlite3, time, difflib, threading, uuid
from collections import Counter

ITEMS = [  # id, name, price (Rs), stock, aliases
    ("rice", "Rice bag", 1200, 40, "rice,akki,chawal,chaval,chawl,ಅಕ್ಕಿ,चावल"),
    ("sugar", "Sugar kg", 45, 100, "sugar,sakkare,sakkar,shakar,shakkar,cheeni,chini,ಸಕ್ಕರೆ,चीनी"),
    ("oil", "Oil litre", 140, 12, "oil,enne,tel,tail,ಎಣ್ಣೆ,तेल"),
    ("dal", "Toor dal kg", 160, 25, "dal,daal,toor dal,tur dal,bele,togari bele,ಬೇಳೆ,दाल"),
    ("atta", "Atta kg", 50, 60, "atta,aata,wheat flour,godhi hittu,ಗೋಧಿ ಹಿಟ್ಟು,आटा"),
]
LOW = {"rice": 10, "sugar": 20, "oil": 10, "dal": 10, "atta": 20}  # low-stock alert levels
CUSTOMERS = [  # id, name, due, limit, aliases
    ("c1", "Ramesh Gowda", 2500, 5000, "ramesh,ramesh gowda,ರಮೇಶ್,रमेश"),
    ("c2", "Suresh Kumar", 0, 3000, "suresh,suresh kumar,ಸುರೇಶ್,सुरेश"),
    ("c3", "Lakshmi", 900, 4000, "lakshmi,laxmi,ಲಕ್ಷ್ಮಿ,लक्ष्मी"),
    ("c4", "Imran Pasha", 1800, 2000, "imran,imran pasha,ಇಮ್ರಾನ್,इमरान"),
]
KINDS = ("credit_sale", "cash_sale", "payment")
DUPLICATE_WINDOW = 600  # seconds

class Shop:
    def __init__(self, path=":memory:"):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.lock = threading.RLock()
        self.db.executescript("""
        create table if not exists items(id text primary key,name text,price int,stock int,aliases text);
        create table if not exists customers(id text primary key,name text,due int,lim int,aliases text);
        create table if not exists entries(id integer primary key,ts real,kind text,customer text,lines text,total int,reverses int,approved int);
        create table if not exists log(id integer primary key,ts real,event text,detail text);""")
        if not self.db.execute("select 1 from items").fetchone():
            self.db.executemany("insert into items values(?,?,?,?,?)", ITEMS)
            self.db.executemany("insert into customers values(?,?,?,?,?)", CUSTOMERS)
            self.db.commit()
        self.mirror = _make_mirror()
        self.calls, self.lat, self.entry_secs, self.t_draft = Counter(), [], [], None
        self.draft = None
        self.version = 0

    def _mirror_write(self, coll, doc_id, data):
        """data=None deletes the document."""
        if not self.mirror:
            return
        def go():
            try:
                doc = self.mirror.collection(coll).document(str(doc_id))
                doc.delete() if data is None else doc.set(data)
            except Exception as e:
                print("Firestore mirror error:", repr(e))
        threading.Thread(target=go, daemon=True).start()

    # ---- helpers
    def _rows(self, sql, *a):
        cur = self.db.execute(sql, a)
        names = [d[0] for d in cur.description]
        return [dict(zip(names, r)) for r in cur.fetchall()]

    def _match(self, table, spoken):
        s = " ".join(str(spoken).lower().split())
        rows = self._rows(f"select * from {table}")
        alias = lambda r: [r["name"].lower()] + r["aliases"].split(",")
        queries = [q for q in dict.fromkeys((s, _norm(s))) if q]
        for q in queries:
            exact = [r for r in rows if q in alias(r)]
            if exact:
                return exact
        for q in queries:
            near = [r for r in rows if difflib.get_close_matches(q, alias(r), 1, 0.8)]
            if near:
                return near
        return []

    def _one(self, table, spoken):
        m = self._match(table, spoken)
        if len(m) == 1:
            return m[0], None
        names = [r["name"] for r in (m or self._rows(f"select name from {table}"))]
        why = "ambiguous" if m else "not_found"
        return None, {"ok": False, "error": why, "heard": spoken, "choices": names}

    def _log(self, event, detail):
        self.db.execute("insert into log(ts,event,detail) values(?,?,?)",
                        (time.time(), event, json.dumps(detail, ensure_ascii=False)))
        self.db.commit()
        self._mirror_write("audit_log", int(time.time() * 1000),
                           {"ts": time.time(), "event": event, "detail": json.dumps(detail, ensure_ascii=False)})

    # ---- reads
    def get_customer(self, customer):
        c, err = self._one("customers", customer)
        return err or {"ok": True, "name": c["name"], "due": c["due"], "credit_limit": c["lim"]}

    def get_item(self, item):
        i, err = self._one("items", item)
        return err or {"ok": True, "name": i["name"], "price": i["price"], "stock": i["stock"]}

    # ---- draft (nothing is written to the ledger here)
    def start_draft(self, kind, customer=""):
        with self.lock:
            if kind not in KINDS:
                return {"ok": False, "error": "bad_kind", "choices": list(KINDS)}
            cid = None
            if customer or kind != "cash_sale":
                c, err = self._one("customers", customer)
                if err:
                    return err
                cid = c["id"]
            self.draft = {"kind": kind, "customer": cid, "lines": {}, "amount": 0, "reverses": None, "approved": False}
            return self._changed()

    def draft_entry(self, kind, customer="", items=None, amount=None):
        """Start a draft and fill it in one step (one model round trip). All or nothing."""
        with self.lock:
            prev = self.draft
            r = self.start_draft(kind, customer)
            if not r.get("ok"):
                return r
            r = self.set_payment(amount) if kind == "payment" else self.set_items(items or [])
            if not r.get("ok"):
                self.draft = prev
            return r

    def set_items(self, changes):
        """changes: [{item, quantity}]. Quantity replaces; 0 removes.
        Items that cannot be matched are skipped and reported in 'unresolved'; a bad quantity rejects the whole call."""
        with self.lock:
            d = self.draft
            if not d or d["kind"] == "payment" or d["reverses"]:
                return {"ok": False, "error": "no_sale_draft"}
            lines, unresolved, applied = dict(d["lines"]), [], 0
            for ch in changes:
                i, err = self._one("items", ch.get("item", ""))
                q = ch.get("quantity")
                if not isinstance(q, (int, float)) or q != int(q) or q < 0 or q > 10000:
                    return {"ok": False, "error": "bad_quantity", "item": (i or {}).get("name", ch.get("item"))}
                if err:
                    unresolved.append(err)
                    continue
                if q == 0:
                    lines.pop(i["id"], None)
                else:
                    lines[i["id"]] = int(q)
                applied += 1
            if changes and not applied:
                return unresolved[0]
            d["lines"] = lines
            r = self._changed()
            if unresolved:
                r["unresolved"] = unresolved
            return r

    def set_payment(self, amount):
        with self.lock:
            d = self.draft
            if not d or d["kind"] != "payment" or d["reverses"]:
                return {"ok": False, "error": "no_payment_draft"}
            if not isinstance(amount, (int, float)) or amount != int(amount) or amount <= 0:
                return {"ok": False, "error": "bad_amount"}
            d["amount"] = int(amount)
            return self._changed()

    def prepare_undo(self):
        with self.lock:
            r = self._rows("""select * from entries e where reverses is null
                and not exists(select 1 from entries x where x.reverses=e.id) order by id desc limit 1""")
            if not r:
                return {"ok": False, "error": "nothing_to_undo"}
            e = r[0]
            self.draft = {"kind": e["kind"], "customer": e["customer"], "lines": json.loads(e["lines"]),
                          "amount": e["total"] if e["kind"] == "payment" else 0,
                          "reverses": e["id"], "approved": False}
            return self._changed()

    def cancel(self):
        with self.lock:
            self.draft = None
            self.t_draft = None
            self.version += 1
            self._log("cancelled", {})
            return {"ok": True}

    def _changed(self):
        self.version += 1
        self.draft["approved"] = False  # any edit voids an earlier approval
        if self.t_draft is None and not self.draft["reverses"]:
            self.t_draft = time.time()
        v = self.view()
        self._log("draft", v)
        return {"ok": True, "draft": v}

    def view(self):
        """Draft with totals and rule checks, recomputed from the database."""
        d = self.draft
        if not d:
            return None
        items = {i["id"]: i for i in self._rows("select * from items")}
        lines = [{"item": items[k]["name"], "quantity": q, "price": items[k]["price"],
                  "amount": q * items[k]["price"]} for k, q in d["lines"].items()]
        total = d["amount"] if d["kind"] == "payment" else sum(l["amount"] for l in lines)
        v = {"version": self.version, "kind": d["kind"], "customer": None, "lines": lines, "total": total,
             "undo_of": d["reverses"], "blocks": [], "warnings": [], "needs_owner": False, "approved": d["approved"]}
        c = None
        if d["customer"]:
            c = self._rows("select * from customers where id=?", d["customer"])[0]
            sign = {"credit_sale": 1, "payment": -1, "cash_sale": 0}[d["kind"]] * (-1 if d["reverses"] else 1)
            v.update(customer=c["name"], due_now=c["due"], due_after=c["due"] + sign * total, credit_limit=c["lim"])
        if total <= 0:
            v["blocks"].append("empty_entry")
        if d["reverses"]:
            v["needs_owner"] = True
            return v
        if d["kind"] != "payment":
            for k, q in d["lines"].items():
                if q > items[k]["stock"]:
                    v["blocks"].append(f"low_stock: only {items[k]['stock']} {items[k]['name']}")
        if d["kind"] == "payment" and total > c["due"]:
            v["blocks"].append("payment_more_than_due")
        if d["kind"] == "credit_sale" and v["due_after"] > c["lim"]:
            v["needs_owner"] = True
            v["warnings"].append("over_credit_limit")
        recent = self._rows("""select * from entries e where ts>? and kind=? and ifnull(customer,'')=? and reverses is null
            and not exists(select 1 from entries x where x.reverses=e.id)""",
                            time.time() - DUPLICATE_WINDOW, d["kind"], d["customer"] or "")
        if any(json.loads(e["lines"]) == d["lines"] and e["total"] == total for e in recent):
            v["warnings"].append("possible_duplicate")
        return v

    # ---- writes
    def approve(self, version):
        """Called only from the owner's PIN-protected button, never by the model."""
        with self.lock:
            if not self.draft or version != self.version:
                return {"ok": False, "error": "draft_changed"}
            self.draft["approved"] = True
            self._log("owner_approved", {"version": version})
            return {"ok": True, "draft": self.view()}

    def commit(self, version, via="voice"):
        with self.lock:
            v = self.view()
            if not v or version != self.version:
                return {"ok": False, "error": "draft_changed", "draft": v}
            if v["blocks"]:
                return {"ok": False, "error": "blocked", "draft": v}
            if v["needs_owner"] and not v["approved"]:
                return {"ok": False, "error": "owner_approval_required", "draft": v}
            d = self.draft
            sign = -1 if d["reverses"] else 1
            with self.db:  # one transaction: stock, balance and entry together
                if d["kind"] != "payment":
                    for k, q in d["lines"].items():
                        self.db.execute("update items set stock=stock-? where id=?", (sign * q, k))
                if d["customer"] and d["kind"] != "cash_sale":
                    self.db.execute("update customers set due=? where id=?", (v["due_after"], d["customer"]))
                cur = self.db.execute(
                    "insert into entries(ts,kind,customer,lines,total,reverses,approved) values(?,?,?,?,?,?,?)",
                    (time.time(), d["kind"], d["customer"], json.dumps(d["lines"]), v["total"], d["reverses"], int(d["approved"])))
            touched = list(d["lines"]) if d["kind"] != "payment" else []
            if self.t_draft and not d["reverses"]:
                self.entry_secs.append(time.time() - self.t_draft)
            self.t_draft = None
            self.draft = None
            self.version += 1
            self._log("committed", {"entry": cur.lastrowid, "via": via, **v})
            low = [f"{r['name']} ({r['stock']} left)" for r in self._rows("select id,name,stock from items")
                   if r["id"] in touched and r["stock"] <= LOW.get(r["id"], 10)]
            self._mirror_write("entries", cur.lastrowid, {"ts": time.time(), "kind": d["kind"], "customer": d["customer"],
                               "lines": json.dumps(d["lines"]), "total": v["total"], "reverses": d["reverses"]})
            for r in self._rows("select id,name,due,lim from customers"):
                self._mirror_write("customers", r["id"], {"name": r["name"], "due": r["due"], "limit": r["lim"]})
            for r in self._rows("select id,name,stock from items"):
                self._mirror_write("items", r["id"], {"name": r["name"], "stock": r["stock"]})
            return {"ok": True, "entry": cur.lastrowid, "saved": v, "low_stock": low}

    # ---- shop data management (owner only; balances change only through entries)
    def manage(self, op, d):
        fn = {"add_customer": self._add_customer, "update_customer": self._update_customer,
              "delete_customer": self._delete_customer, "add_item": self._add_item,
              "update_item": self._update_item, "delete_item": self._delete_item}.get(op)
        if not fn:
            return {"ok": False, "error": "unknown_operation"}
        with self.lock:
            if op.startswith(("update", "delete")) and self.draft:
                return {"ok": False, "error": "finish or cancel the current draft first"}
            return fn(d or {})

    def _clean(self, d):
        return " ".join(str(d.get("name", "")).split())

    def _exact(self, table, name):
        r = self._rows(f"select * from {table} where lower(name)=?", name.lower())
        return r[0] if r else None

    def _add_customer(self, d):
        name = self._clean(d)
        if not name or len(name) > 60:
            return {"ok": False, "error": "bad name"}
        if self._exact("customers", name):
            return {"ok": False, "error": "already exists"}
        lim, due = _num(d.get("limit")), _num(d.get("due") or 0)
        if lim is None or due is None:
            return {"ok": False, "error": "credit limit and opening due must be whole rupees, 0 or more"}
        al = _aliases(name, d.get("aliases"))
        if not d.get("aliases"):
            al += "," + name.split()[0].lower() if name.split()[0].lower() not in al.split(",") else ""
        cid = f"c{uuid.uuid4().hex[:8]}"
        with self.db:
            self.db.execute("insert into customers values(?,?,?,?,?)", (cid, name, due, lim, al))
        self._log("customer_added", {"name": name, "limit": lim, "due": due})
        self._mirror_write("customers", cid, {"name": name, "due": due, "limit": lim})
        return {"ok": True, "message": f"Added customer {name}"}

    def _update_customer(self, d):
        c = self._exact("customers", self._clean(d))
        if not c:
            return {"ok": False, "error": "customer not found (use the exact name)"}
        has = lambda k: d.get(k) not in (None, "")
        lim = c["lim"]
        if has("limit"):
            lim = _num(d["limit"])
            if lim is None:
                return {"ok": False, "error": "credit limit must be whole rupees, 0 or more"}
        al = _aliases(c["name"], d["aliases"]) if has("aliases") else c["aliases"]
        if lim == c["lim"] and al == c["aliases"]:
            return {"ok": False, "error": "nothing to change"}
        with self.db:
            self.db.execute("update customers set lim=?,aliases=? where id=?", (lim, al, c["id"]))
        self._log("customer_updated", {"name": c["name"], "limit": lim})
        self._mirror_write("customers", c["id"], {"name": c["name"], "due": c["due"], "limit": lim})
        return {"ok": True, "message": f"Updated {c['name']}"}

    def _delete_customer(self, d):
        c = self._exact("customers", self._clean(d))
        if not c:
            return {"ok": False, "error": "customer not found (use the exact name)"}
        if c["due"] != 0:
            return {"ok": False, "error": f"{c['name']} still owes ₹{c['due']}"}
        if self._rows("select 1 from entries where customer=? limit 1", c["id"]):
            return {"ok": False, "error": f"{c['name']} has ledger history, which is kept for the audit trail"}
        with self.db:
            self.db.execute("delete from customers where id=?", (c["id"],))
        self._log("customer_deleted", {"name": c["name"]})
        self._mirror_write("customers", c["id"], None)
        return {"ok": True, "message": f"Deleted customer {c['name']}"}

    def _add_item(self, d):
        name = self._clean(d)
        if not name or len(name) > 60:
            return {"ok": False, "error": "bad name"}
        if self._exact("items", name):
            return {"ok": False, "error": "already exists"}
        price, stock = _num(d.get("price"), 1), _num(d.get("stock") or 0)
        if price is None or stock is None:
            return {"ok": False, "error": "price must be 1 rupee or more, stock 0 or more (whole numbers)"}
        iid = f"i{uuid.uuid4().hex[:8]}"
        with self.db:
            self.db.execute("insert into items values(?,?,?,?,?)", (iid, name, price, stock, _aliases(name, d.get("aliases"))))
        self._log("item_added", {"name": name, "price": price, "stock": stock})
        self._mirror_write("items", iid, {"name": name, "stock": stock})
        return {"ok": True, "message": f"Added item {name}"}

    def _update_item(self, d):
        i = self._exact("items", self._clean(d))
        if not i:
            return {"ok": False, "error": "item not found (use the exact name)"}
        has = lambda k: d.get(k) not in (None, "")
        price, stock = i["price"], i["stock"]
        if has("price"):
            price = _num(d["price"], 1)
        if has("stock"):
            stock = _num(d["stock"])
        if price is None or stock is None:
            return {"ok": False, "error": "price must be 1 rupee or more, stock 0 or more (whole numbers)"}
        al = _aliases(i["name"], d["aliases"]) if has("aliases") else i["aliases"]
        if (price, stock, al) == (i["price"], i["stock"], i["aliases"]):
            return {"ok": False, "error": "nothing to change"}
        with self.db:
            self.db.execute("update items set price=?,stock=?,aliases=? where id=?", (price, stock, al, i["id"]))
        self._log("item_updated", {"name": i["name"], "price": price, "stock": stock, "was_stock": i["stock"]})
        self._mirror_write("items", i["id"], {"name": i["name"], "stock": stock})
        return {"ok": True, "message": f"Updated {i['name']}"}

    def _delete_item(self, d):
        i = self._exact("items", self._clean(d))
        if not i:
            return {"ok": False, "error": "item not found (use the exact name)"}
        if any(i["id"] in json.loads(r["lines"]) for r in self._rows("select lines from entries")):
            return {"ok": False, "error": f"{i['name']} appears in past entries, which are kept for the audit trail"}
        with self.db:
            self.db.execute("delete from items where id=?", (i["id"],))
        self._log("item_deleted", {"name": i["name"]})
        self._mirror_write("items", i["id"], None)
        return {"ok": True, "message": f"Deleted item {i['name']}"}

    def summary(self):
        """Today's totals. Reversed entries and their reversals are left out."""
        with self.lock:
            t0 = time.mktime(time.localtime()[:3] + (0, 0, 0, 0, 0, -1))
            rows = self._rows("""select * from entries e where ts>=? and reverses is null
                and not exists(select 1 from entries x where x.reverses=e.id)""", t0)
            tot = lambda k: sum(r["total"] for r in rows if r["kind"] == k)
            dues = self._rows("select name,due from customers where due>0 order by due desc")
            low = [f"{i['name']} ({i['stock']} left)" for i in self._rows("select id,name,stock from items")
                   if i["stock"] <= LOW.get(i["id"], 10)]
            return {"ok": True, "entries_today": len(rows), "credit_sales": tot("credit_sale"),
                    "cash_sales": tot("cash_sale"), "payments_received": tot("payment"),
                    "total_dues": sum(d["due"] for d in dues), "top_dues": dues[:3], "low_stock": low}

    def metrics(self):
        """Evidence for the submission: measured in this session, nothing assumed."""
        with self.lock:
            logs = self._rows("select event,detail from log")
            committed = [json.loads(l["detail"]) for l in logs if l["event"] == "committed"]
            ent = self._rows("select reverses from entries")
            lat, n = sorted(self.lat), len(self.lat)
            return {"entries_saved": sum(e["reverses"] is None for e in ent),
                    "undos": sum(e["reverses"] is not None for e in ent),
                    "saves_with_confirmation": sum(c.get("via") in ("voice", "screen") for c in committed),
                    "saves_total": len(committed),
                    "owner_approvals": sum(l["event"] == "owner_approved" for l in logs),
                    "unsafe_saves_blocked": self.calls["save_blocked"],
                    "corrections": self.calls["set_items_ok"],
                    "avg_seconds_per_entry": round(sum(self.entry_secs) / len(self.entry_secs), 1) if self.entry_secs else None,
                    "replies_timed": n,
                    "median_latency_ms": round((lat[(n - 1) // 2] + lat[n // 2]) / 2) if n else None,
                    "p95_latency_ms": lat[min(n - 1, max(0, math.ceil(0.95 * n) - 1))] if n else None,
                    "under_1s": sum(x < 1000 for x in lat)}

    def snapshot(self):
        with self.lock:
            items = [dict(i, low=i["stock"] <= LOW.get(i["id"], 10))
                     for i in self._rows("select id,name,price,stock from items")]
            return {"draft": self.view(), "summary": self.summary(), "metrics": self.metrics(),
                    "customers": self._rows("select name,due,lim from customers"),
                    "items": items,
                    "log": self._rows("select event,detail,ts from log order by id desc limit 12")}

def _make_mirror():
    """Optional copy of ledger, stock and audit log to Firestore (FIRESTORE_MIRROR=1)."""
    if os.getenv("FIRESTORE_MIRROR") != "1":
        return None
    try:
        from google.cloud import firestore
        return firestore.Client(project=os.getenv("GOOGLE_CLOUD_PROJECT"))
    except Exception as e:
        print("Firestore mirror off:", repr(e))
        return None

_STOP = {"kg", "kilo", "kilos", "litre", "litres", "liter", "liters", "l", "bag", "bags", "packet", "packets",
         "ka", "ki", "ke", "ko", "add", "do", "aur"}

def _norm(s):
    """Drop numbers and unit words so '2 kilo dal' and 'dal kg' both become 'dal'."""
    return " ".join(w for w in re.split(r"[\s,.]+", s.lower()) if w and not w.isdigit() and w not in _STOP)

def _num(x, lo=0, hi=1_000_000):
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    return int(f) if math.isfinite(f) and f == int(f) and lo <= f <= hi else None

def _aliases(name, extra):
    out = []
    for p in [name.lower()] + [a.strip().lower() for a in str(extra or "").split(",") if a.strip()]:
        if p not in out:
            out.append(p)
    return ",".join(out)

def open_shop():
    return Shop(os.getenv("LEDGER_DB", "ledger.db"))
