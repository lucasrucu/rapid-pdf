Bundled language data for Enhance for Search (OCR)

Source: https://github.com/tesseract-ocr/tessdata_fast/releases/tag/4.1.0
License: Apache License 2.0, copied verbatim into LICENSE-APACHE-2.0.txt.

eng.traineddata (English)
SHA-256: 7d4322bd2a7749724879683fc3912cb542f19906c83bcc1a52132556427170b2

spa.traineddata (Spanish)
SHA-256: 6f2e04d02774a18f01bed44b1111f2cd7f3ba7ac9dc4373cd3f898a40ea6b464

The model files are unchanged from the official release. Both were checked
against the file sizes and Git blob IDs exposed by GitHub for the 4.1.0 tag.

PyMuPDF includes the Tesseract engine. PyInstaller copies this directory as
part of assets and Inno Setup installs the bundle recursively. OCR uses these
models without a separate Tesseract installation. An explicit TESSDATA_PREFIX
overrides the bundle and must contain every model requested for a scan.
