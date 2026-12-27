"""Run: python test_tracker.py   (keep next to flipkart_tracker.py; your data is not touched)"""
import os, sys, tempfile, unittest
sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
start = os.getcwd()
os.chdir(tempfile.mkdtemp())  # use a throwaway database
for name in ("DATABASE_URL", "APP_PASSWORD", "RENDER", "VERCEL"):
    os.environ.pop(name, None)  # never test against the real database
import flipkart_tracker as t

LINK = "https://www.flipkart.com/mb-shopee-printed-bollywood-chiffon-saree/p/itmc703a0fe5b5b2?pid=SARHKHP4D63EKNG8"
ROW = {"expected": 499, "old_image": "https://img/a.jpg", "old_seller": "ShopA"}


def page(**change):
    return {"price": 499, "stock": True, "image": "https://img/a.jpg", "seller": "ShopA", **change}


class Tests(unittest.TestCase):
    def setUp(self):
        with t.db() as con:
            con.execute("DELETE FROM products")
        self.web = t.app.test_client()

    def add(self, link=LINK, name="Saree", price="499"):
        return self.web.post("/add", data={"link": link, "name": name, "price": price})

    def rows(self):
        return self.web.get("/products").get_json()["rows"]

    def test_add(self):
        self.assertEqual(self.add().status_code, 200)
        self.assertEqual(self.rows()[0]["pid"], "SARHKHP4D63EKNG8")

    def test_same_link_updates(self):
        self.add()
        self.add(price="550")
        self.assertEqual((len(self.rows()), self.rows()[0]["expected"]), (1, 550))

    def test_bad_input_rejected(self):
        for bad in ({"link": "https://amazon.in/x?pid=1"}, {"link": "abc"},
                    {"name": " "}, {"price": "0"}, {"price": "abc"}):
            self.assertEqual(self.add(**bad).status_code, 400, bad)
        self.assertEqual(self.rows(), [])

    def test_statuses(self):
        cases = [({}, "OK"), ({"price": 550}, "Price changed"), ({"price": 450}, "Price changed"),
                 ({"image": "https://img/b.jpg"}, "Image changed"),
                 ({"seller": "ShopB"}, "Fulfiller changed"), ({"stock": False}, "Out of stock")]
        for change, status in cases:
            self.assertEqual(t.compare(ROW, page(**change)), status, change)

    def test_edit_price(self):
        self.add()
        with t.db() as con:
            con.execute("UPDATE products SET price=550, status='Price changed'")
        url = "/price/SARHKHP4D63EKNG8"
        self.web.post(url, data={"price": "550"})
        self.assertEqual((self.rows()[0]["expected"], self.rows()[0]["status"]), (550, "OK"))
        self.web.post(url, data={"price": "600"})
        self.assertEqual(self.rows()[0]["status"], "Price changed")
        self.assertEqual(self.web.post(url, data={"price": "abc"}).status_code, 400)

    def test_accept(self):
        self.add()
        with t.db() as con:
            con.execute("UPDATE products SET price=550, status='Price changed'")
        self.web.post("/accept/SARHKHP4D63EKNG8")
        self.assertEqual((self.rows()[0]["expected"], self.rows()[0]["status"]), (550, "OK"))

    def test_fulfilled_by(self):
        for text in ("Fulfilled by ShopA", "Fulfilled by\nShopA\n4.2", "Fulfilled by ShopA 4.2"):
            self.assertEqual(t.fulfilled_by(text), "ShopA", text)
        self.assertEqual(t.fulfilled_by("no such line"), "")

    def test_excel(self):
        import io
        from openpyxl import load_workbook
        self.add(name="=1+1")
        sheet = load_workbook(io.BytesIO(self.web.get("/export").data)).active
        self.assertEqual((sheet["A2"].value, sheet["A2"].data_type, sheet["C2"].value), ("=1+1", "s", 499))

    def test_check(self):
        page_html = ('<script type="application/ld+json">[{"@type":"Product","image":"https://img/a.jpg",'
                     '"offers":{"price":499}}]</script><div>Fulfilled by <span>ShopA</span></div>')
        self.add()
        real = t.read_page
        try:
            t.read_page = lambda url: t.parse_page(page_html)
            self.web.post("/check/SARHKHP4D63EKNG8")
            row = self.rows()[0]
            self.assertEqual((row["status"], row["price"], row["seller"]), ("OK", 499, "ShopA"))
            t.read_page = lambda url: t.parse_page("<p>blocked</p>")
            reply = self.web.post("/check/SARHKHP4D63EKNG8").get_json()
            self.assertIn("Check failed", reply["problem"])
            self.assertEqual(self.rows()[0]["price"], 499)
        finally:
            t.read_page = real

    def test_delete(self):
        self.add()
        self.web.post("/delete/SARHKHP4D63EKNG8")
        self.assertEqual(self.rows(), [])


if __name__ == "__main__":
    try:
        unittest.main(verbosity=2)
    finally:
        os.chdir(start)