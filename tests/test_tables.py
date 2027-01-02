"""static/tables.js: tables that keep their look in every mail reader.

Runs the real script in headless Chromium (Playwright). TABLES_ENGINE=webkit runs it
in WebKit, the engine of the Mac window. Skips when Playwright or its browser is missing.
"""
import os
import unittest

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JS_PATH = os.path.join(ROOT, "static", "tables.js")


def setUpModule():
    global _pw, _browser, page
    if sync_playwright is None:
        raise unittest.SkipTest("playwright not installed")
    _pw = sync_playwright().start()
    try:
        _browser = getattr(_pw, os.environ.get("TABLES_ENGINE", "chromium")).launch(headless=True)
    except Exception as e:
        _pw.stop()
        raise unittest.SkipTest(f"no browser: {e}")
    page = _browser.new_page()
    page.set_content('<html><body><div id="ed" contenteditable="true"></div><div id="box"></div></body></html>')
    with open(JS_PATH) as f:
        page.add_script_tag(content=f.read())


def tearDownModule():
    _browser.close()
    _pw.stop()


def js(body, arg=None):
    return page.evaluate("(arg) => {%s}" % body, arg)


# Each cell, as the attributes a reader that ignores all CSS still obeys, and the
# inline style a reader that drops <style> blocks still obeys.
DESCRIBE = """
  const t = box.querySelector("table");
  return { border: t.getAttribute("border"), pad: t.getAttribute("cellpadding"),
           space: t.getAttribute("cellspacing"), style: t.getAttribute("style") || "",
           classes: box.querySelectorAll("[class]").length,
           cells: [...t.rows].map((r) => [...r.cells].map((c) => (
             { tag: c.tagName, style: c.getAttribute("style") || "", bg: c.getAttribute("bgcolor"),
               text: c.textContent }))) };
"""


class Markup(unittest.TestCase):
    def test_a_new_table_carries_its_look_on_every_element(self):
        d = js('box.innerHTML = InboxTables.html(3, 2, true);' + DESCRIBE)
        self.assertEqual((d["border"], d["pad"], d["space"]), ("1", "6", "0"))
        self.assertIn("border-collapse", d["style"])
        self.assertEqual(d["classes"], 0)
        self.assertEqual([len(r) for r in d["cells"]], [2, 2, 2])
        self.assertEqual({c["tag"] for c in d["cells"][0]}, {"TH"})
        self.assertEqual({c["tag"] for r in d["cells"][1:] for c in r}, {"TD"})
        for row in d["cells"]:
            for c in row:
                self.assertIn("border:", c["style"].replace(" ", ""))
                self.assertIn("padding", c["style"])
        self.assertTrue(all(c["bg"] for c in d["cells"][0]))
        self.assertTrue(all(c["bg"] is None for c in d["cells"][1]))

    def test_no_heading_row_when_not_asked(self):
        d = js('box.innerHTML = InboxTables.html(2, 2, false);' + DESCRIBE)
        self.assertEqual({c["tag"] for r in d["cells"] for c in r}, {"TD"})

    def test_the_editor_keeps_the_attributes_and_styles(self):
        """insertHTML is the path the app uses; a browser that cleaned the markup on
        the way in would send a table with no borders."""
        d = js("""
          ed.innerHTML = ""; ed.focus();
          document.execCommand("insertHTML", false, InboxTables.html(2, 2, true) + "<div><br></div>");
          box.innerHTML = ed.innerHTML;""" + DESCRIBE)
        self.assertEqual((d["border"], d["pad"], d["space"]), ("1", "6", "0"))
        self.assertIn("border-collapse", d["style"])
        for row in d["cells"]:
            for c in row:
                self.assertIn("border", c["style"])
        self.assertTrue(all(c["bg"] for c in d["cells"][0]))


class Wire(unittest.TestCase):
    def test_colours_leave_as_hex_and_typed_text_is_kept(self):
        out = js("""
          ed.innerHTML = ""; ed.focus();
          document.execCommand("insertHTML", false, InboxTables.html(1, 1, true, () => "rgb(1, 2, 3)"));
          return InboxTables.wireHtml(ed.innerHTML);""")
        self.assertIn("#bdbdbd", out)
        self.assertIn("#f1f3f4", out)
        self.assertEqual(out.count("rgb("), 1)
        self.assertIn(">rgb(1, 2, 3)<", out)

    def test_a_body_with_no_rgb_is_returned_as_is(self):
        self.assertEqual(js('return InboxTables.wireHtml("<div style=\\"color:#111\\">a &amp; b</div>");'),
                         '<div style="color:#111">a &amp; b</div>')


class Paste(unittest.TestCase):
    def test_a_bare_pasted_table_gets_borders(self):
        d = js('box.innerHTML = InboxTables.normalizeHtml("<p>x</p><table class=\\"md\\"><tr><th>A</th></tr><tr><td>1</td></tr></table>");'
               + DESCRIBE)
        self.assertEqual(d["border"], "1")
        self.assertIn("border", d["cells"][1][0]["style"])
        self.assertEqual(d["cells"][1][0]["text"], "1")

    def test_a_table_with_its_own_look_is_left_alone(self):
        for src in ('<table border="0"><tr><td>layout</td></tr></table>',
                    '<table><tr><td style="border:2px solid red">sheet</td></tr></table>',
                    '<table style="border:1px solid #000"><tr><td>x</td></tr></table>'):
            self.assertEqual(js("const d = document.createElement('div'); d.innerHTML = arg;"
                                "const before = d.innerHTML; InboxTables.normalize(d); return d.innerHTML === before;", src),
                             True, src)


class Structure(unittest.TestCase):
    GRID = """
      box.innerHTML = InboxTables.html(2, 3, true, (r, c) => "" + r + c);
      const t = box.querySelector("table");
      const shape = () => [...t.rows].map((r) => [...r.cells].map((c) => c.tagName[1] + ":" + c.textContent));
    """

    def test_add_row_goes_below_with_plain_cells(self):
        out = js(self.GRID + 'const n = InboxTables.addRow(t.rows[0].cells[1]); return [shape(), n.cellIndex, n.getAttribute("style")];')
        self.assertEqual(out[0], [["H:00", "H:01", "H:02"], ["D:", "D:", "D:"], ["D:10", "D:11", "D:12"]])
        self.assertEqual(out[1], 1)
        self.assertIn("border", out[2])
        self.assertNotIn("background", out[2])

    def test_add_column_goes_right_in_every_row(self):
        out = js(self.GRID + 'InboxTables.addCol(t.rows[1].cells[0]); return [shape(), t.rows[0].cells[1].getAttribute("bgcolor")];')
        self.assertEqual(out[0], [["H:00", "H:", "H:01", "H:02"], ["D:10", "D:", "D:11", "D:12"]])
        self.assertTrue(out[1])

    def test_delete_row_and_column(self):
        self.assertEqual(js(self.GRID + 'const n = InboxTables.delRow(t.rows[0].cells[2]); return [shape(), n.textContent];'),
                         [[["D:10", "D:11", "D:12"]], "12"])
        self.assertEqual(js(self.GRID + 'const n = InboxTables.delCol(t.rows[1].cells[2]); return [shape(), n.textContent];'),
                         [[["H:00", "H:01"], ["D:10", "D:11"]], "11"])

    def test_the_last_row_or_column_takes_the_table_with_it(self):
        self.assertEqual(js('box.innerHTML = InboxTables.html(1, 2, false);'
                            'const n = InboxTables.delRow(box.querySelector("td")); return [n, box.querySelectorAll("table").length];'),
                         [None, 0])
        self.assertEqual(js('box.innerHTML = InboxTables.html(2, 1, false);'
                            'const n = InboxTables.delCol(box.querySelector("td")); return [n, box.querySelectorAll("table").length];'),
                         [None, 0])

    def test_heading_toggle_keeps_the_content(self):
        out = js(self.GRID + """
          const a = InboxTables.toggleHeader(t.rows[0].cells[0]); const off = shape();
          const keptOff = a.tagName + a.textContent + (a.getAttribute("bgcolor") || "");
          InboxTables.toggleHeader(t.rows[1].cells[0]);
          return [off, keptOff, shape()];""")
        self.assertEqual(out[0][0], ["D:00", "D:01", "D:02"])
        self.assertEqual(out[1], "TD00")
        self.assertEqual(out[2][0], ["H:00", "H:01", "H:02"])

    def test_next_cell_walks_rows_and_stops_at_the_ends(self):
        out = js(self.GRID + """
          const c = t.rows[0].cells[2];
          return [InboxTables.nextCell(c).textContent, InboxTables.nextCell(c, true).textContent,
                  InboxTables.nextCell(t.rows[1].cells[2]), InboxTables.nextCell(t.rows[0].cells[0], true)];""")
        self.assertEqual(out, ["10", "01", None, None])


class Markdown(unittest.TestCase):
    CONV = 'const h = InboxTables.markdownToHtml(arg, (s) => s.replace(/</g, "&lt;").replace(/\\n/g, "<br>"));'

    def test_a_pipe_table_becomes_a_table_and_the_prose_stays(self):
        src = "Here it is:\n\n| Item | Cost |\n|---|---:|\n| Tea | $4 |\n| A \\| B | <b> |\n\nThanks"
        d = js(self.CONV + 'box.innerHTML = h; const lead = box.firstChild.textContent, tail = box.lastChild.textContent;'
               + DESCRIBE.replace("return {", "return { lead, tail,"), src)
        self.assertEqual([[c["text"] for c in r] for r in d["cells"]],
                         [["Item", "Cost"], ["Tea", "$4"], ["A | B", "<b>"]])
        self.assertEqual(d["cells"][0][0]["tag"], "TH")
        self.assertEqual(d["border"], "1")
        self.assertEqual((d["lead"], d["tail"]), ("Here it is:", "Thanks"))

    def test_text_with_pipes_but_no_table_is_not_touched(self):
        for src in ("a | b\nc | d", "just text", "---\n| x |", "a | b\n---", "| a | b |\n|---|"):
            self.assertIsNone(js(self.CONV + "return h;", src), src)


if __name__ == "__main__":
    unittest.main()
