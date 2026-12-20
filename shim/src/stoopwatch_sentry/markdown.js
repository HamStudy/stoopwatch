/** Markdown parsing and sanitization are delegated to their maintained libraries. */
import {Marked} from "./vendor-marked.js";
import createDOMPurify from "./vendor-dompurify.js";

const escapeText = text => text.replace(/[&<>\"]/g, character => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '\"': "&quot;"})[character]);
const markdown = new Marked({gfm: true, async: false, renderer: {
  html({text}) { return escapeText(text); },
  image({text}) { return escapeText(text || "Image"); },
}});
const sanitizers = new WeakMap();
const options = {
  RETURN_DOM_FRAGMENT: true,
  ALLOWED_TAGS: ["p", "br", "strong", "em", "del", "code", "pre", "blockquote", "ul", "ol", "li", "a",
    "h1", "h2", "h3", "h4", "h5", "h6", "hr", "table", "thead", "tbody", "tr", "th", "td"],
  ALLOWED_ATTR: ["href", "title", "start", "align", "rel", "target"],
  ALLOW_DATA_ATTR: false, ALLOW_ARIA_ATTR: false,
};

export function renderMarkdown(target, value, {inline = false} = {}) {
  const win = target.ownerDocument.defaultView;
  let sanitizer = sanitizers.get(win);
  if (!sanitizer) {
    sanitizer = createDOMPurify(win);
    sanitizer.addHook("afterSanitizeAttributes", node => {
      if (node.nodeName !== "A") return;
      const href = node.getAttribute("href");
      if (!href) return;
      try {
        if (!["http:", "https:", "mailto:"].includes(new URL(href, win.document.baseURI).protocol)) {
          node.removeAttribute("href"); return;
        }
      } catch { node.removeAttribute("href"); return; }
      node.setAttribute("rel", "noopener noreferrer");
      node.setAttribute("target", "_blank");
    });
    sanitizers.set(win, sanitizer);
  }
  const text = String(value ?? "");
  const generated = inline ? markdown.parseInline(text) : markdown.parse(text);
  target.replaceChildren(sanitizer.sanitize(generated, options));
}
