"""shared/linkify.js: bare URLs and addresses in a message body become links.

Runs the real script in headless Chromium (Playwright), the same engine family
as the Android WebView. LINKIFY_ENGINE=webkit runs it in WebKit, the engine of
the Mac window and the iOS reader. Skips when Playwright or its browser is missing.
"""
import os
import unittest

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None

JS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "shared", "linkify.js")


def setUpModule():
    global _pw, _browser, page
    if sync_playwright is None:
        raise unittest.SkipTest("playwright not installed")
    _pw = sync_playwright().start()
    try:
        _browser = getattr(_pw, os.environ.get("LINKIFY_ENGINE", "chromium")).launch(headless=True)
    except Exception as e:
        _pw.stop()
        raise unittest.SkipTest(f"no chromium: {e}")
    page = _browser.new_page()
    page.set_content("<html><body></body></html>")
    with open(JS_PATH) as f:
        page.add_script_tag(content=f.read())


def tearDownModule():
    _browser.close()
    _pw.stop()


def run(html, target=None):
    """Linkify html twice (the second run must change nothing). Returns the
    links as [href, text, target] and the final innerHTML."""
    return page.evaluate(
        """([html, target]) => {
            const d = document.createElement('div'); d.innerHTML = html;
            inboxLinkify(d, target ? {target} : undefined);
            inboxLinkify(d);
            return {links: [...d.querySelectorAll('a')].map(a =>
                        [a.getAttribute('href'), a.textContent, a.getAttribute('target')]),
                    html: d.innerHTML};
        }""",
        [html, target],
    )


class Linkify(unittest.TestCase):
    def test_workday_verification_mail(self):
        # The shape of a Workday "Verify your candidate account" body: the link
        # is a text node between <br> tags, with no <a>.
        url = ("https://example.wd1.myworkdayjobs.com/Careers/activate/abc123/"
               "?redirect=%2Fen-US%2FCareers%2Fjob%2FHome%2FX_R-1%2Fapply")
        r = run(f"<div>Click this link to confirm<br>{url}<br>The link will expire after 24 hours.</div>")
        self.assertEqual(r["links"], [[url, url, None]])
        self.assertTrue(r["html"].startswith("<div>Click this link to confirm<br><a "))

    def test_bare_links(self):
        cases = [
            ("see https://x.com/a.", "https://x.com/a", "https://x.com/a"),
            ("(https://x.com/a)", "https://x.com/a", "https://x.com/a"),
            ("https://en.wikipedia.org/wiki/Foo_(bar)", "https://en.wikipedia.org/wiki/Foo_(bar)",
             "https://en.wikipedia.org/wiki/Foo_(bar)"),
            ("go to www.example.com, then", "http://www.example.com", "www.example.com"),
            ("mail help@example.co.uk today", "mailto:help@example.co.uk", "help@example.co.uk"),
            ("HTTPS://X.COM/Path?q=1&amp;r=2", "HTTPS://X.COM/Path?q=1&r=2", "HTTPS://X.COM/Path?q=1&r=2"),
        ]
        for text, href, shown in cases:
            with self.subTest(text=text):
                self.assertEqual(run(f"<p>{text}</p>")["links"], [[href, shown, None]])

    def test_url_with_at_sign_is_one_link(self):
        r = run("<p>https://x.com/u/a@b.com/profile</p>")
        self.assertEqual([lk[0] for lk in r["links"]], ["https://x.com/u/a@b.com/profile"])

    def test_left_alone(self):
        for html in [
            '<a href="https://x.com">https://x.com</a>',          # already a link
            '<a href="https://y.com"><b>https://x.com</b></a>',    # nested inside a link
            "<style>a{background:url(https://x.com/i.png)}</style>",
            "<p>xwww.example.com and a@b</p>",                     # mid-word, no TLD
            "<p>https:// alone</p>",
        ]:
            with self.subTest(html=html):
                self.assertEqual(len(run(html)["links"]), html.count("<a "))

    def test_markup_and_text_kept(self):
        r = run('<p class="k">A <b>bold</b> https://x.com/a <i>tail</i></p>')
        self.assertEqual(r["html"], '<p class="k">A <b>bold</b> <a href="https://x.com/a" '
                         'rel="noopener noreferrer">https://x.com/a</a> <i>tail</i></p>')

    def test_text_that_looks_like_markup_stays_text(self):
        r = run("<p>https://x.com/&lt;img src=x onerror=alert(1)&gt;</p>")
        self.assertNotIn("<img", r["html"])

    def test_target_option(self):
        self.assertEqual(run("<p>https://x.com</p>", target="_blank")["links"],
                         [["https://x.com", "https://x.com", "_blank"]])


if __name__ == "__main__":
    unittest.main()
