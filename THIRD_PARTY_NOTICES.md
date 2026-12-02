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


## Native application dependencies

Native bundles include Python, OpenAI SDK, pypdf (BSD-3-Clause), cryptography, certifi, Playwright and their runtime dependencies. Their distribution license files and installed version inventory are preserved inside THIRD_PARTY_LICENSES in each application bundle. PyMuPDF is optional for source installs and is not redistributed in native applications or the Docker image. Playwright includes its Node driver and corresponding upstream notices. PyInstaller bootloader is used under its distribution exception; see https://pyinstaller.org/en/stable/license.html. This notice does not change the license of the application source.
