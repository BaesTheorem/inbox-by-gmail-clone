"""A table in the body reaches the wire whole, next to a plain text part."""
import os
import sys
from base64 import urlsafe_b64decode
from email import message_from_bytes, policy

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app  # noqa: E402

TABLE = ('<table border="1" cellpadding="6" cellspacing="0" style="border-collapse:collapse;border:1px solid #bdbdbd">'
         '<tbody><tr><th bgcolor="#f1f3f4" style="border:1px solid #bdbdbd;padding:6px 10px">Item</th></tr>'
         '<tr><td style="border:1px solid #bdbdbd;padding:6px 10px">Caf\u00e9</td></tr></tbody></table>')


def test_the_sent_message_has_the_table_and_a_text_part():
    raw = app._build_raw_message("a@example.com", "t", "Item\nCaf\u00e9", body_html=TABLE)
    msg = message_from_bytes(urlsafe_b64decode(raw), policy=policy.default)
    assert msg.get_content_type() == "multipart/alternative"
    assert msg.get_body(("html",)).get_content().strip() == TABLE
    assert msg.get_body(("plain",)).get_content().strip() == "Item\nCaf\u00e9"
