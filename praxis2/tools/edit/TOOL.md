Replace regex matches in the original file. Each item must match once unless replace_all=true.
        Use (?s) to let dot match newlines. Escape a dot to match it literally.
        Match line breaks across LF and CRLF with \r?\n. Use (?=\r?$) to check a line end without consuming it.
        Regex replacements support numbered and named group references. Set literal=true inside each
        replacement object that should match and insert exact text, including backslashes.
        Valid independent entries are saved even if another entry fails. Retry only failed entries.
