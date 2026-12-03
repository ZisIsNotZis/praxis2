Create UTF-8 text or modify UTF-8 and BOM-marked UTF-16 text in its existing encoding.
        Use text for the whole file and ranges for selected lines. If existing text uniquely identifies
        a partial change, use edit with literal=true to avoid recalculating line bounds.
        Replace displayed line 4 in an existing file with overwrite=true and
        ranges=[{"start":3,"end":4,"text":"new line\n"}]. Bounds are zero-based Python slices in the original file.
        Use start=-1, end=null for the last line. Equal bounds insert.
        For a partial edit give a concrete bound. An unbounded range replaces the whole file.
        Use expected with the current text to catch stale or incorrect bounds. The receipt shows the
        normalized ranges applied to the original file.
        Include any trailing line break. LF and CRLF compare equally. A mismatch leaves the file untouched.
        Use append by itself to add at the end. Include a leading newline if the file does not end with one.
        End replacement text with a newline to keep the following line separate.
