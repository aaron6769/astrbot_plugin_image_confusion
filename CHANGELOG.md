# Changelog

All notable changes to this project are documented in this file.

## 0.2.0 - 2026-12-30

- Process multiple attached or quoted images in order with one command and a configurable batch limit (default 9, maximum 20). Direct attachments take precedence.
- Send batches as QQ merged forwards by default, with numbered results, per-image errors and ordinary-message fallback. Keep single-image replies inline.
- Read replies to the bot's own QQ image forwards when available. Run transforms off the event loop and split large result messages without resampling the images.

## 0.1.5 - 2026-11-12

- Refresh the plugin icon and add artwork attribution.
- Clarify the marketplace summary and usage guide, including how to preserve scrambled images for exact restoration.
- Document interoperability with the default Xiaofanqie Web mapping and replace the demo with an actual two-pass scramble and pixel-verified restoration.

## 0.1.4 - 2026-08-12

- Bound input files to 25 MiB and decoded images to 12 million pixels before allocating the Gilbert curve and output buffer.
- Reject unsupported transformation modes and remove partial output files after failed writes.
- Separate the image transformation core from the AstrBot integration for isolated testing.
- Add round-trip, input-limit, mode-validation, and Gilbert-curve regression tests.
- Add GitHub Actions CI, Dependabot configuration, minimum AstrBot version metadata, and a security policy.

## 0.1.3 - 2026-06-10

- Initial public release with reversible Gilbert Curve image shuffling and timed output cleanup.
