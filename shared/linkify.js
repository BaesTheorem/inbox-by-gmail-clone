// Turn bare URLs and email addresses in a rendered message into links, the way
// Gmail does. Many senders (Workday, bank OTP mail, plain-text mail) put a link
// in the body as text, with no <a> tag, so without this the link can't be clicked.
//
// One copy for every client: the Mac reader loads it from /shared/linkify.js,
// and the iOS and Android readers inline it into their thread document (iOS
// bundles this file as a resource, Android as an asset). Edit it here only.
//
// It walks DOM text nodes, so markup and attributes are never touched, text
// already inside a link is skipped, and a second run changes nothing.
(function (root) {
  var SKIP = /^(A|SCRIPT|STYLE|TEXTAREA|TITLE|HEAD|BUTTON|SELECT|OPTION|NOSCRIPT|SVG|CODE)$/i;
  // A scheme URL, a www. host, or an email address. The lookbehinds stop a match
  // in the middle of a word (xwww.foo) or a longer address.
  var RX = /(?:\bhttps?:\/\/|(?<![\w@.\/-])www\.)[^\s<>"' 　]+|(?<![\w.%+\-\/:])[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}(?![\w@])/gi;

  // Drop the punctuation that ends a sentence, not a URL: "see https://x.com/a."
  // A closing bracket stays when the URL itself opened it (wikipedia /Foo_(bar)).
  function trimTail(s) {
    for (;;) {
      var c = s.charAt(s.length - 1);
      if (".,;:!?'\"*".indexOf(c) >= 0) { s = s.slice(0, -1); continue; }
      var open = { ")": "(", "]": "[", "}": "{" }[c];
      if (open && s.split(open).length <= s.split(c).length - 1) { s = s.slice(0, -1); continue; }
      return s;
    }
  }

  function hrefFor(m) {
    if (m.indexOf("@") >= 0 && !/^(https?:\/\/|www\.)/i.test(m)) return "mailto:" + m;
    return /^www\./i.test(m) ? "http://" + m : m;
  }

  function linkifyNode(doc, node, target) {
    var text = node.nodeValue;
    RX.lastIndex = 0;
    var m, last = 0, frag = null;
    while ((m = RX.exec(text))) {
      var hit = trimTail(m[0]);
      if (!hit || /^(https?:\/\/|www\.)$/i.test(hit)) continue;
      frag = frag || doc.createDocumentFragment();
      if (m.index > last) frag.appendChild(doc.createTextNode(text.slice(last, m.index)));
      var a = doc.createElement("a");
      a.href = hrefFor(hit);
      a.rel = "noopener noreferrer";
      if (target) a.target = target;
      a.textContent = hit;
      frag.appendChild(a);
      last = m.index + hit.length;
      RX.lastIndex = last;
    }
    if (!frag) return;
    if (last < text.length) frag.appendChild(doc.createTextNode(text.slice(last)));
    node.parentNode.replaceChild(frag, node);
  }

  // root: an element (or document). opts.target: set on each new link, for a
  // reader whose links must open a new browsing context.
  function inboxLinkify(el, opts) {
    if (!el) return;
    var doc = el.ownerDocument || el;
    var target = opts && opts.target;
    var walker = doc.createTreeWalker(el, 4 /* SHOW_TEXT */, {
      acceptNode: function (n) {
        if (!n.nodeValue || !/(:\/\/|www\.|@)/i.test(n.nodeValue)) return 2; // REJECT
        for (var p = n.parentNode; p && p !== el.parentNode; p = p.parentNode) {
          if (p.nodeType === 1 && (SKIP.test(p.nodeName) || p.isContentEditable)) return 2;
        }
        return 1; // ACCEPT
      },
    });
    var nodes = [];
    while (walker.nextNode()) nodes.push(walker.currentNode);
    nodes.forEach(function (n) { linkifyNode(doc, n, target); });
  }

  root.inboxLinkify = inboxLinkify;
  if (typeof module !== "undefined" && module.exports) module.exports = inboxLinkify;
})(typeof window !== "undefined" ? window : this);
