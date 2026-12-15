// Markdown → HTML. Used by the web page (web/md.js) and the WeChat mini program (miniprogram/utils/md.js is a
// byte-for-byte copy: change both together).
//
// Everything from the input is escaped; the only markup in the output is what this file writes, so a transcript
// or a document cannot inject HTML. Links open only for http(s) and mailto. Paths to other .md files become
// "doc links" that the page opens in its document viewer.
//
//   render(text, opts) → html
//     opts.mp      true for the mini program's <rich-text>: a class on every element, no <pre>, links as spans
//     opts.breaks  false to join wrapped lines of a paragraph with a space (documents); default true (chat)
//     opts.docs    an array to collect the doc paths found, in order, without duplicates
//   isDoc(path), resolve(baseDir, path), dirname(path), escape(text)
(function (root) {
  "use strict";

  const ESC = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
  const escape = (s) => String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ESC[c]);

  const DOC_EXT = /\.(md|markdown|mdown|mkd)$/i;
  function isDoc(p) {
    p = String(p || "").replace(/[?#].*$/, "");
    return DOC_EXT.test(p) && !/^[a-z][a-z0-9+.-]*:\/\//i.test(p) && !/^mailto:/i.test(p);
  }

  const isAbs = (p) => /^(\/|~|[A-Za-z]:[\\/]|\\\\)/.test(p);
  function dirname(p) {
    const i = Math.max(p.lastIndexOf("/"), p.lastIndexOf("\\"));
    return i <= 0 ? (i === 0 ? p.slice(0, 1) : "") : p.slice(0, i);
  }
  // A path as written in a message or a document, made absolute against the directory it is relative to.
  function resolve(base, p) {
    p = String(p || "").trim().replace(/[?#].*$/, "");
    try { p = decodeURI(p); } catch (e) { /* keep as written */ }
    if (!base || isAbs(p)) return p;
    const sep = base.indexOf("\\") >= 0 && base.indexOf("/") < 0 ? "\\" : "/";
    const head = /^[A-Za-z]:[\\/]?/.test(base) ? base.slice(0, 2) + sep : (base[0] === "/" || base[0] === "\\") ? sep : "";
    const parts = base.slice(head.length).split(/[\\/]/).filter(Boolean);
    for (const seg of p.split(/[\\/]/)) {
      if (!seg || seg === ".") continue;
      if (seg === "..") parts.pop();
      else parts.push(seg);
    }
    return head + parts.join(sep);
  }

  // ---------------------------------------------------------------- inline
  // Spans that must not be touched by later rules (code, links, URLs, paths) are swapped out for
  // placeholders \u0000<n>\u0000 holding finished HTML, and swapped back at the end.
  const URL_RE = /\bhttps?:\/\/[^\s<>"'`\u3000-\u303f\uff01-\uff0f\uff1a-\uff20]+/g;
  // a bare path to a markdown file: /a/b.md, ~/x.md, ./x.md, C:\x\y.md, docs/x.md, README.md
  const PATH_RE = /(^|[\s(\[{"'“‘（【：:，,；;])((?:~|\.{1,2}|[A-Za-z]:)?[\\/]?(?:[\w\u00c0-\uffef@+.-]+[\\/])*[\w\u00c0-\uffef@+-][\w\u00c0-\uffef@+.-]*\.(?:md|markdown))(?=$|[\s)\]}"'”’）】。，,；;：:!！?？.])/g;

  function inline(src, o, depth) {
    const slots = [];
    const put = (html) => "\u0000" + (slots.push(html) - 1) + "\u0000";
    const cls = (name) => (o.mp ? ` class="${name}"` : "");
    let s = String(src);

    const docLink = (path, labelHtml) => {
      if (o.docs && o.docs.indexOf(path) < 0) o.docs.push(path);
      return o.mp ? `<span class="md-doc">${labelHtml}</span>`
                  : `<a href="#" class="doc-link" data-doc="${escape(path)}" title="打开文档">${labelHtml}</a>`;
    };
    const urlLink = (url, labelHtml) => o.mp ? `<span class="md-a">${labelHtml}</span>`
      : `<a href="${escape(url)}" target="_blank" rel="noopener noreferrer">${labelHtml}</a>`;
    const safeUrl = (u) => /^(https?:\/\/|mailto:)/i.test(u);

    // code spans: `x`, ``x ` y``
    s = s.replace(/(`+)([^`]|[^`][\s\S]*?[^`])\1(?!`)/g, (m, ticks, body) => {
      body = body.replace(/\n/g, " ");
      if (/^ .* $/.test(body)) body = body.slice(1, -1);
      const code = `<code${cls("md-code")}>${escape(body)}</code>`;
      return put(isDoc(body.trim()) && !/\s/.test(body.trim()) ? docLink(body.trim(), code) : code);
    });
    // backslash escapes
    s = s.replace(/\\([!-\/:-@\[-`{-~])/g, (m, c) => put(escape(c)));
    // inline html line breaks, common in tables
    s = s.replace(/<br\s*\/?>/gi, () => put(o.mp ? "<br/>" : "<br>"));
    // images: show as a link, never load them from here
    s = s.replace(/!\[([^\]\n]*)\]\(\s*<?([^)\s>]+)>?(?:\s+["'][^"'\n]*["'])?\s*\)/g, (m, alt, url) => {
      const label = escape("🖼 " + (alt || url.split(/[\\/]/).pop()));
      return put(safeUrl(url) ? urlLink(url, label) : `<span${cls("md-img")}>${label}</span>`);
    });
    // links
    s = s.replace(/\[([^\]\n]+)\]\(\s*<?([^)\s>]+)>?(?:\s+["'][^"'\n]*["'])?\s*\)/g, (m, label, url) => {
      const inner = depth < 2 ? inline(label, Object.assign({}, o, { docs: null }), depth + 1) : escape(label);
      if (safeUrl(url)) return put(urlLink(url, inner));
      if (isDoc(url)) return put(docLink(url, inner));
      return put(`<span${cls("md-a")} title="${escape(url)}">${inner}</span>`);
    });
    // <https://…> and bare URLs (trailing punctuation stays outside)
    s = s.replace(/<(https?:\/\/[^>\s]+)>/g, (m, url) => put(urlLink(url, escape(url))));
    s = s.replace(URL_RE, (url) => {
      const tail = (url.match(/[.,;:!?)\]}'"]+$/) || [""])[0];
      url = url.slice(0, url.length - tail.length);
      return put(urlLink(url, escape(url))) + tail;
    });
    // bare paths to markdown files
    s = s.replace(PATH_RE, (m, pre, path) => pre + put(docLink(path, escape(path))));

    s = escape(s);
    // emphasis, on escaped text (markers are ASCII, untouched by escaping)
    s = s.replace(/\*\*(?=\S)([\s\S]*?\S)\*\*/g, "<strong>$1</strong>");
    s = s.replace(/(^|[^\w])__(?=\S)([\s\S]*?\S)__(?!\w)/g, "$1<strong>$2</strong>");
    s = s.replace(/~~(?=\S)([\s\S]*?\S)~~/g, "<del>$1</del>");
    s = s.replace(/(^|[^\w*\\])\*(?=[^\s*])([^*\n]*?[^\s*\\])\*(?![\w*])/g, "$1<em>$2</em>");
    s = s.replace(/(^|[^\w*])\*([^\s*])\*(?![\w*])/g, "$1<em>$2</em>");
    s = s.replace(/(^|[^\w\\])_(?=[^\s_])([^_\n]*?[^\s_\\])_(?!\w)/g, "$1<em>$2</em>");

    for (let guard = 0; guard < 4 && s.indexOf("\u0000") >= 0; guard++) {
      s = s.replace(/\u0000(\d+)\u0000/g, (m, i) => slots[+i]);
    }
    return s;
  }

  // ---------------------------------------------------------------- blocks
  const FENCE = /^ {0,3}(`{3,}|~{3,})\s*([^`\s]*)[^`]*$/;
  const HR = /^ {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$/;
  const ATX = /^ {0,3}(#{1,6})(?:[ \t]+(.*?))?(?:[ \t]+#+)?[ \t]*$/;
  const QUOTE = /^ {0,3}> ?/;
  const ITEM = /^( *)([-*+]|\d{1,9}[.)])(?:[ \t]+(.*)|[ \t]*$)/;
  const DELIM = /^ *\|? *:?-+:? *(\| *:?-+:? *)*\|? *$/;

  const indent = (l) => l.match(/^ */)[0].length;
  const blank = (l) => !l.trim();

  function cells(row) {
    row = row.trim().replace(/^\|/, "");
    if (/[^\\]\|$/.test(row) || row === "|") row = row.slice(0, -1);
    const out = [];
    let cur = "", code = false;
    for (let i = 0; i < row.length; i++) {
      const c = row[i];
      if (c === "\\" && row[i + 1] === "|") { cur += "|"; i++; continue; }
      if (c === "`") code = !code;
      if (c === "|" && !code) { out.push(cur); cur = ""; continue; }
      cur += c;
    }
    out.push(cur);
    return out.map((x) => x.trim());
  }

  function isTableStart(lines, i) {
    const l = lines[i];
    if (l.indexOf("|") < 0) return false;
    if (i + 1 < lines.length && DELIM.test(lines[i + 1]) && lines[i + 1].indexOf("-") >= 0 &&
        (lines[i + 1].indexOf("|") >= 0 || cells(l).length > 1)) return true;
    return /^\s*\|.*\|\s*$/.test(l) && cells(l).length > 1;       // pipes on both ends, no delimiter row
  }

  function startsBlock(lines, i) {
    const l = lines[i];
    return FENCE.test(l) || ATX.test(l) || QUOTE.test(l) || HR.test(l) || isTableStart(lines, i) ||
      (ITEM.test(l) && !!(l.match(ITEM)[3] || "").trim());
  }

  function blocks(lines, o, depth) {
    const out = [];
    const cls = (name) => (o.mp ? ` class="${name}"` : "");
    let para = [];
    const flush = () => {
      if (!para.length) return;
      const text = para.map((l) => l.replace(/^ +/, "")).join("\n");
      const html = inline(o.breaks === false ? text.replace(/ {2,}\n|\\\n/g, "\u0001").replace(/\n/g, " ") : text, o, 0)
        .replace(/\n/g, o.mp ? "<br/>" : "<br>").replace(/\u0001/g, o.mp ? "<br/>" : "<br>");
      out.push(`<p${cls("md-p")}>${html}</p>`);
      para = [];
    };

    let i = 0;
    while (i < lines.length) {
      const line = lines[i];

      if (blank(line)) { flush(); i++; continue; }

      let m = line.match(FENCE);
      if (m) {
        flush();
        const fence = m[1], lang = m[2], ind = indent(line), body = [];
        i++;
        while (i < lines.length) {
          const close = lines[i].match(/^ {0,3}(`{3,}|~{3,})\s*$/);
          if (close && close[1][0] === fence[0] && close[1].length >= fence.length) { i++; break; }
          body.push(lines[i].replace(new RegExp("^ {0," + ind + "}"), ""));
          i++;
        }
        out.push(pre(body.join("\n"), lang, o));
        continue;
      }

      // setext headings: a paragraph line followed by === or ---
      if (para.length && /^ {0,3}(=+|-+)[ \t]*$/.test(line) && !(para.length === 1 && ITEM.test(para[0]))) {
        const level = line.trim()[0] === "=" ? 1 : 2;
        const text = para.join(" ");
        para = [];
        out.push(heading(level, text, o));
        i++;
        continue;
      }

      if (HR.test(line)) { flush(); out.push(o.mp ? '<hr class="md-hr"/>' : "<hr>"); i++; continue; }

      m = line.match(ATX);
      if (m) { flush(); out.push(heading(m[1].length, m[2] || "", o)); i++; continue; }

      if (QUOTE.test(line)) {
        flush();
        const body = [];
        while (i < lines.length && !blank(lines[i])) {
          if (QUOTE.test(lines[i])) body.push(lines[i].replace(QUOTE, ""));
          else if (body.length && !startsBlock(lines, i)) body.push(lines[i]);      // lazy continuation
          else break;
          i++;
        }
        const inner = depth < 8 ? blocks(body, o, depth + 1) : escape(body.join("\n"));
        out.push(`<blockquote${cls("md-quote")}>${inner}</blockquote>`);
        continue;
      }

      if (isTableStart(lines, i)) {
        flush();
        const rows = [];
        let align = [];
        while (i < lines.length && !blank(lines[i]) && lines[i].indexOf("|") >= 0) {
          if (DELIM.test(lines[i]) && lines[i].indexOf("-") >= 0) {
            if (!align.length) align = cells(lines[i]).map((c) => /^:-+:$/.test(c) ? "center" : /-:$/.test(c) ? "right" : /^:/.test(c) ? "left" : "");
          } else rows.push(cells(lines[i]));
          i++;
        }
        out.push(table(rows, align, o));
        continue;
      }

      m = line.match(ITEM);
      if (m && (para.length === 0 || (m[3] || "").trim())) {
        flush();
        const r = list(lines, i, o, depth);
        out.push(r.html);
        i = r.next;
        continue;
      }

      para.push(line);
      i++;
    }
    flush();
    return out.join("");
  }

  function heading(level, text, o) {
    const html = inline(text.trim(), o, 0);
    return o.mp ? `<div class="md-h md-h${level}">${html}</div>` : `<h${level}>${html}</h${level}>`;
  }

  function pre(code, lang, o) {
    const label = lang ? (o.mp ? `<div class="md-lang">${escape(lang)}</div>` : `<span class="lang">${escape(lang)}</span>`) : "";
    if (o.mp) {
      const body = escape(code).replace(/\t/g, "    ").replace(/ {2}/g, " &nbsp;").replace(/^ /gm, "&nbsp;").replace(/\n/g, "<br/>");
      return `<div class="md-pre">${label}${body}</div>`;
    }
    return `<pre>${label}<code>${escape(code)}</code></pre>`;
  }

  function table(rows, align, o) {
    if (!rows.length) return "";
    const n = Math.max.apply(null, rows.map((r) => r.length));
    const cell = (tag, text, j) => {
      const a = align[j] ? ` style="text-align:${align[j]}"` : "";
      return `<${tag}${o.mp ? ' class="md-td"' : ""}${a}>${inline(text, o, 0)}</${tag}>`;
    };
    const row = (r, tag) => "<tr>" + Array.from({ length: n }, (_, j) => cell(tag, r[j] || "", j)).join("") + "</tr>";
    const head = `<thead>${row(rows[0], "th")}</thead>`;
    const body = rows.length > 1 ? `<tbody>${rows.slice(1).map((r) => row(r, "td")).join("")}</tbody>` : "";
    const html = `<table${o.mp ? ' class="md-table"' : ""}>${head}${body}</table>`;
    return o.mp ? html : `<div class="table-wrap">${html}</div>`;
  }

  // A list starting at lines[start]. Lines indented deeper than the marker belong to the current item
  // (so 2-space nesting under "1. " works too); a lazy line right after item text continues it.
  function list(lines, start, o, depth) {
    const first = lines[start].match(ITEM);
    const base = first[1].length;
    const ordered = /\d/.test(first[2]);
    const delim = first[2].slice(-1);
    const items = [];
    let i = start, loose = false;
    while (i < lines.length) {
      const m = lines[i].match(ITEM);
      if (!m || m[1].length !== base || /\d/.test(m[2]) !== ordered || m[2].slice(-1) !== delim) break;
      const content = base + m[2].length + Math.min(4, (lines[i].slice(base + m[2].length).match(/^[ \t]*/)[0].length || 1));
      const body = [m[3] || ""];
      i++;
      let gap = false;
      while (i < lines.length) {
        const l = lines[i];
        if (blank(l)) { gap = true; body.push(""); i++; continue; }
        const ind = indent(l);
        if (ind > base) {
          if (gap) loose = true;
          body.push(l.slice(Math.min(ind, content)));
          gap = false;
          i++;
          continue;
        }
        if (!gap && !startsBlock(lines, i) && !ITEM.test(l)) { body.push(l); i++; continue; }  // lazy
        break;
      }
      while (body.length && blank(body[body.length - 1])) body.pop();
      items.push({ start: m[2], body });
      // a blank line before the next sibling makes the list loose
      if (gap && i < lines.length) {
        const nx = lines[i].match(ITEM);
        if (nx && nx[1].length === base && /\d/.test(nx[2]) === ordered && nx[2].slice(-1) === delim) loose = true;
      }
    }
    const cls = (name) => (o.mp ? ` class="${name}"` : "");
    const html = items.map((it) => {
      let body = it.body.slice();
      let box = "";
      const task = body[0].match(/^\[([ xX])\][ \t]+/);
      if (task) {
        box = task[1] === " " ? `<span${cls("md-task")}>☐</span> ` : `<span${cls("md-task md-done")}>☑</span> `;
        body[0] = body[0].slice(task[0].length);
      }
      let inner = depth < 8 ? blocks(body, o, depth + 1) : escape(body.join("\n"));
      if (!loose) inner = inner.replace(/^<p[^>]*>([\s\S]*?)<\/p>/, "$1");    // tight: no paragraph margins
      return `<li${cls("md-li")}>${box}${inner}</li>`;
    }).join("");
    const num = parseInt(first[2], 10);
    const tag = ordered ? "ol" : "ul";
    const startAttr = ordered && num !== 1 ? ` start="${num}"` : "";
    return { html: `<${tag}${cls("md-list")}${startAttr}>${html}</${tag}>`, next: i };
  }

  function render(text, opts) {
    const o = Object.assign({ mp: false, breaks: true, docs: null }, opts || {});
    const src = String(text == null ? "" : text).replace(/\u0000|\u0001/g, "").replace(/\r\n?/g, "\n")
      .replace(/^\t+/gm, (t) => "    ".repeat(t.length));
    return blocks(src.split("\n"), o, 0);
  }

  const api = { render, isDoc, resolve, dirname, escape };
  if (typeof module === "object" && module && module.exports) module.exports = api;
  else root.MD = api;
})(typeof window !== "undefined" ? window : this);
