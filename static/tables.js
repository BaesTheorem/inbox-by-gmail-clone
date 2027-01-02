// Tables for the compose, reply and signature editors.
//
// A table in mail must carry its look on the elements themselves. Outlook for Windows
// renders with Word and reads the legacy attributes (border, cellpadding, bgcolor).
// Gmail and most web readers drop <style> blocks and class names but keep inline
// styles. So every table made here has both, and no class, no stylesheet rule and no
// CSS shorthand that a reader could refuse.
//
// No dependency on app.js: the tests load this file alone into a blank page.
(function (root) {
  const BORDER = "#bdbdbd";
  const HEAD_BG = "#f1f3f4";
  const TABLE_STYLE = "border-collapse:collapse;border:1px solid " + BORDER;
  const CELL_STYLE = "border:1px solid " + BORDER + ";padding:6px 10px;text-align:left;vertical-align:top";
  const HEAD_STYLE = CELL_STYLE + ";background-color:" + HEAD_BG + ";color:#202124;font-weight:bold";

  function dressCell(cell) {
    const head = cell.tagName === "TH";
    cell.setAttribute("style", head ? HEAD_STYLE : CELL_STYLE);
    cell.setAttribute("align", "left");
    cell.setAttribute("valign", "top");
    if (head) cell.setAttribute("bgcolor", HEAD_BG);
    else cell.removeAttribute("bgcolor");
  }
  function dressTable(table) {
    table.setAttribute("border", "1");
    table.setAttribute("cellpadding", "6");
    table.setAttribute("cellspacing", "0");
    table.setAttribute("style", TABLE_STYLE);
    [...table.rows].forEach((r) => [...r.cells].forEach(dressCell));
  }

  // cellHtml(r, c) supplies a cell's content; an empty cell needs a <br> to hold a caret.
  function html(rows, cols, header, cellHtml) {
    const t = document.createElement("table");
    const body = t.appendChild(document.createElement("tbody"));
    for (let r = 0; r < rows; r++) {
      const tr = body.appendChild(document.createElement("tr"));
      for (let c = 0; c < cols; c++) {
        const cell = tr.appendChild(document.createElement(header && r === 0 ? "th" : "td"));
        cell.innerHTML = (cellHtml && cellHtml(r, c)) || "<br>";
      }
    }
    dressTable(t);
    return t.outerHTML;
  }

  // A pasted table that brings no border of its own (its look lived in a stylesheet
  // that did not come along) gets ours. One with a border attribute or bordered cells
  // is left alone: a spreadsheet's own look, or a layout table with border="0".
  function isBare(table) {
    if (table.hasAttribute("border")) return false;
    if (/border/i.test(table.getAttribute("style") || "")) return false;
    return ![...table.rows].some((r) => [...r.cells].some((c) => /border/i.test(c.getAttribute("style") || "")));
  }
  function normalize(el) {
    el.querySelectorAll("table").forEach((t) => { if (isBare(t)) dressTable(t); });
    return el;
  }
  function normalizeHtml(h) {
    const d = document.createElement("div");
    d.innerHTML = h;
    return normalize(d).innerHTML;
  }

  // ---------- Structure edits ----------
  const tableOf = (cell) => cell.closest("table");
  // Cells of this table only, in reading order (a nested table's cells are not ours).
  const cellsOf = (table) => [...table.rows].flatMap((r) => [...r.cells]);

  function blankLike(ref) {
    let cell = ref.cloneNode(false);               // keeps the source's own style and width
    if (cell.tagName === "TH") {
      cell = document.createElement("td");
      dressCell(cell);
    }
    cell.removeAttribute("id");
    cell.innerHTML = "<br>";
    return cell;
  }
  function addRow(cell) {
    const row = cell.parentElement;
    const tr = document.createElement("tr");
    [...row.cells].forEach((c) => tr.appendChild(blankLike(c)));
    row.after(tr);
    return tr.cells[Math.min(cell.cellIndex, tr.cells.length - 1)];
  }
  function addCol(cell) {
    const at = cell.cellIndex;
    let made = null;
    [...tableOf(cell).rows].forEach((r) => {
      const ref = r.cells[Math.min(at, r.cells.length - 1)];
      if (!ref) return;
      let n;
      if (ref.tagName === "TH") {
        n = document.createElement("th");
        dressCell(n);
        n.innerHTML = "<br>";
      } else n = blankLike(ref);
      ref.after(n);
      if (r === cell.parentElement) made = n;
    });
    return made;
  }
  // Both return the cell that takes the caret, or null when the table itself went.
  function delRow(cell) {
    const table = tableOf(cell), row = cell.parentElement;
    if (table.rows.length <= 1) { table.remove(); return null; }
    const i = row.rowIndex, at = cell.cellIndex;
    row.remove();
    const next = table.rows[Math.min(i, table.rows.length - 1)];
    return next.cells[Math.min(at, next.cells.length - 1)];
  }
  function delCol(cell) {
    const table = tableOf(cell), row = cell.parentElement, at = cell.cellIndex;
    if (Math.max(...[...table.rows].map((r) => r.cells.length)) <= 1) { table.remove(); return null; }
    [...table.rows].forEach((r) => { if (r.cells[at]) r.cells[at].remove(); });
    [...table.rows].forEach((r) => { if (!r.cells.length) r.remove(); });
    if (!row.isConnected) return table.rows.length ? table.rows[0].cells[0] : null;
    return row.cells[Math.min(at, row.cells.length - 1)];
  }
  // First row: heading cells <-> body cells. Returns the replacement for `cell` when
  // that cell was in the first row, because its element is new.
  function toggleHeader(cell) {
    const table = tableOf(cell), first = table.rows[0];
    const toHead = ![...first.cells].some((c) => c.tagName === "TH");
    let keep = cell;
    [...first.cells].forEach((c) => {
      const n = document.createElement(toHead ? "th" : "td");
      while (c.firstChild) n.appendChild(c.firstChild);
      ["colspan", "rowspan", "width"].forEach((a) => { if (c.hasAttribute(a)) n.setAttribute(a, c.getAttribute(a)); });
      dressCell(n);
      c.replaceWith(n);
      if (c === cell) keep = n;
    });
    return keep;
  }
  function nextCell(cell, back) {
    const all = cellsOf(tableOf(cell));
    return all[all.indexOf(cell) + (back ? -1 : 1)] || null;
  }

  // ---------- Markdown ----------
  // Pasted plain text that holds a pipe table (the kind a chat assistant or a README
  // gives you) becomes a real table. Returns null when the text has none, so the
  // caller keeps its normal paste. inline(text) turns one run of text into HTML.
  function splitRow(line) {
    const HOLD = "\u0000";
    let s = line.trim().split("\\|").join(HOLD);
    if (s.startsWith("|")) s = s.slice(1);
    if (s.endsWith("|")) s = s.slice(0, -1);
    return s.split("|").map((c) => c.split(HOLD).join("|").trim());
  }
  const isRule = (line) => line.includes("|") && line.includes("-")
    && splitRow(line).every((c) => /^:?-+:?$/.test(c));

  function markdownToHtml(text, inline) {
    const lines = text.replace(/\r\n?/g, "\n").split("\n");
    const out = [];
    let plain = [], found = false;
    const flush = () => { if (plain.length) { out.push(inline(plain.join("\n"))); plain = []; } };
    for (let i = 0; i < lines.length; i++) {
      const head = lines[i];
      if (head.includes("|") && i + 1 < lines.length && isRule(lines[i + 1])
          && splitRow(head).length === splitRow(lines[i + 1]).length) {
        const grid = [splitRow(head)];
        let j = i + 2;
        while (j < lines.length && lines[j].trim() && lines[j].includes("|")) grid.push(splitRow(lines[j++]));
        const cols = grid[0].length;
        // Blank lines around a table only spaced the source out; the table is a block.
        while (plain.length && !plain[plain.length - 1].trim()) plain.pop();
        flush();
        out.push(html(grid.length, cols, true, (r, c) => inline(grid[r][c] || "")));
        found = true;
        i = j - 1;
        while (i + 1 < lines.length && !lines[i + 1].trim()) i++;
      } else plain.push(head);
    }
    if (!found) return null;
    flush();
    return out.join("");
  }

  // The editor gives back every colour as rgb(), whatever went in. Outlook's Word
  // renderer drops a declaration with rgb() in it, so the body goes out with hex.
  // Only style attributes change: "rgb(1, 2, 3)" typed as text stays as typed.
  function wireHtml(h) {
    if (!/rgb\(/i.test(h)) return h;
    const d = document.createElement("div");
    d.innerHTML = h;
    d.querySelectorAll("[style]").forEach((el) => {
      const st = el.getAttribute("style");
      const out = st.replace(/rgb\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})\s*\)/gi,
        (_m, r, g, b) => "#" + [r, g, b].map((n) => Math.min(255, +n).toString(16).padStart(2, "0")).join(""));
      if (out !== st) el.setAttribute("style", out);
    });
    return d.innerHTML;
  }

  root.InboxTables = {
    html, normalize, normalizeHtml, isBare, wireHtml,
    addRow, addCol, delRow, delCol, toggleHeader, nextCell,
    markdownToHtml,
  };
})(window);
