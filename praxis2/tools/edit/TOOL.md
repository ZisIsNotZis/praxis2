Set literal=true in each replacement when matching text copied from the file. Use regex only for patterns you intentionally wrote as regex.
        Replace matches in the original file. Literal patterns and replacements keep backslashes. An empty replacement deletes the match.
        Regex replacements use Python references like \g<1> or \g<name>; $1 is literal text.
        Each entry must match once unless replace_all=true.
        For regex patterns, use (?s) to let dot match newlines. Escape a dot to match it literally.
        Match line breaks across LF and CRLF with \r?\n. Use (?=\r?$) to check a line end without consuming it.
        Valid independent entries are saved even if another entry fails. Retry only failed entries.
