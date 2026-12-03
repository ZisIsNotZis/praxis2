Fetch one public page and return its title, URL, and text.

Use it after search or when the user supplies a confirmed link. The URL must be public HTTP or HTTPS without credentials. `limit` caps returned characters and defaults to 12000, at most 32000; long pages end with a note showing how much was omitted. A 404 means the address moved or was mistyped: search for the source title instead of guessing another link.
