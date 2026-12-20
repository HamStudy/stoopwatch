# Browser dependencies

These pinned ES module distributions belong to the separately installed shim.
They require no runtime package manager, CDN or Sentry frontend rebuild.

- [Marked](https://github.com/markedjs/marked), 18.0.2, MIT license: Markdown parsing.
- [DOMPurify](https://github.com/cure53/DOMPurify), 3.4.17, Apache-2.0 or MPL-2.0 license: sanitizing the generated document fragment.

`vendor-manifest.json` records exact distribution paths, versions, hashes and
license files. Update the distributions and manifest together, retain licenses,
and run the browser presentation checks. The renderer escapes raw HTML, removes
active/resource-loading elements and allows ordinary safe links. Images are
represented by their alt text, so model text never causes an automatic network
request. Downloaded Markdown retains its original content.
