Search file content with a multiline regex. Use globs=["src/*.py"] to select files.
        Relative globs start in your directory, or in path when it names another workspace directory.
        For one named file, set path to the file. This also works for a readable process log.
        Optional globs filter only its basename. Use read for process logs with mixed encodings.
        A directory path searches visible files recursively. Add globs to narrow it.
        Result paths stay relative to your directory.
        Escape a dot to match it literally. Use (?s) to let dot match newlines. Limit bounds output lines.
        By default return matching lines only. Request context_before or context_after if useful.
