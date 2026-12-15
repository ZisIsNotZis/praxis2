Read UTF-8 or BOM-marked UTF-16 text in zero-based Python line slices, or open a small image.
        Pass ranges as an array of objects, for example ranges=[{"start":-1,"end":null}] for the last line.
        Start is inclusive, end is exclusive, and null or omitted bounds are open.
        A read with no ranges or limit previews the first 80 lines by default. Use limit=0 to read
        without a line limit, subject to the output size cap. Displayed line numbers are one-based.
        Read the ranges needed for the next decision. Batch independent reads and reuse unchanged evidence.
        Set fingerprint=true to return only byte size and SHA-256 when comparing file versions.
        Fingerprinting works on text and binary files and does not take ranges. Image reads include SHA-256.
        For whole-image layout, use image_preview=320 to attach a compact JPEG of the first frame.
        The value is the maximum side in pixels (64–1024). The receipt identifies the source and preview.
        For a closer look, use image_region=[x, y, width, height] from the top-left, with optional zoom
        as a fifth integer (1–8). It attaches a PNG crop of the first frame and identifies the source.
        Read one image per batch when you need pixels. A metadata-only receipt does not establish what is visible.
        Files may be anywhere on the filesystem. Internal `.praxis2` and `.git` records remain protected.
