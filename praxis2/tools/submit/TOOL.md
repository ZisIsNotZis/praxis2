Save a complete working checkpoint or propose a wave of file changes for the next generation to review. Use Submit alone in the response.

First submit `compact` with a list of `ops` describing `write`, `edit`, `delete`, `move`, or `copy`. Review the stored operations against the task and evidence in the next generation; if sound, call `submit(ops=[{"op":"agree"}])`. Agree may include a revised `compact` but no other operation. Operations run in order; an error does not skip later operations. A checkpoint without operations leaves any pending proposal unchanged.

This tool does not accept Process, delegation, or Stop operations.
