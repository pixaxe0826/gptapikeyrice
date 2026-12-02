# Included components

The browser libraries below are bundled locally so the app does not load them
from a runtime CDN. Their original license files are retained.

| Component | Version | License file |
| --- | --- | --- |
| marked | 18.1.2 | [marked.LICENSE.md](static/vendor/marked.LICENSE.md) |
| DOMPurify | 3.4.17 | [dompurify.LICENSE](static/vendor/dompurify.LICENSE) |
| highlight.js | 11.12.0 | [highlight.LICENSE](static/vendor/highlight.LICENSE) |

Download URLs and integrity values are in [versions.json](static/vendor/versions.json).

The verification modules in integrations/hallucheck were ported from the local
working copy of [pixaxe0826/hallucheck](https://github.com/pixaxe0826/hallucheck).
The source commit, per-module hashes and port changes are recorded in
[SOURCE.json](integrations/hallucheck/SOURCE.json). These modules are included
here; the original development directory is not required at runtime.

Optional Python dependencies are installed separately with
requirements-browser.txt and requirements-verification.txt. Downloaded
packages, model files and runtime data are not vendored into this repository.
