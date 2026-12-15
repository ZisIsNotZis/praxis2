Run and manage named commands. Use file and Git tools for their operations. Commands must respect each project's write boundary.
        To stop a named command, pass action="interrupt" and name. A name and reason alone check status.
        Spawn takes argv without a shell and path as cwd (default .). With action omitted, argv spawns, no argv checks status.
        Pass arguments directly. Avoid nested shells; use a project script for multi-line wrappers. For Python source on stdin use argv=["python", "-"].
        Name a process or use its returned ID. Each Agent can have one running process per name.
        Spawn returns immediately. For a finite command whose result you need, set wait_for_event=true on spawn.
        To wait for a running command, use status with name, optional path, reason and wait_for_event=true.
        Status takes no spawn options. Omit name to list managed processes. If a recent check found no process, pass the actual argv directly. A status call does not prepare a command.
        Check a named process before retrying it.
        Do not launch a no-op to wait for another process.
        Use action="resources" with optional reason to sample RAM, CPU, disk and shared process capacity. Check group rejections before retrying a failed fork.
        Give finite work a wall-clock limit, including publication and network reads. Use hard_timeout_s on Linux or bound it in the program.
        Soft reminders leave work running. Spawn with wait defaults to 180s, other spawns to 3600s.
        Status wait advances implicit reminders to within 180s and keeps explicit deadlines. Periodic output defaults to 300s.
        Set soft_timeout_s=0 or report_interval_s=0 on spawn to disable that notification. Use action="report" and report_interval_s to change periodic output.
        Logs and exits stay available. Periodic progress receipts require new output and use the normal wake delay.
        Put retained results in your own project. Each command gets a disposable temp directory, removed on verified Linux exit.
        Start previews in the foreground. Use action="background" for a preview you only need to keep available. It remains transferable but no longer wakes or blocks you.
        Use a separate finite readiness check that exits on success or deadline. On repeated failure, isolate the dependency or change routes.
        When new input or a reminder arrives, confirm the result is still needed and the remaining wait is reasonable. Verify possible side effects before retrying elsewhere.
        Check known paths first; widen a search only if evidence warrants it. Print the decisive result and preserve exit codes in wrappers. Compare expected outcomes including negative controls.
        Use output_chars to bound the exit excerpt; 0 keeps the code and log path. Read the log when it holds decisive details.
        capture_output=false discards stdout and stderr. Keep credentials out of arguments, stdin and messages.
        Two turns reading the same unchanged live log can yield if a reminder or hard timeout is due. Wait explicitly for finite commands.
        Wait for a stopped command to exit before reusing its name. Use action="kill" only for forced cancellation of that managed process. Avoid host-wide name matching, which can stop other projects or the command itself.
        Report the last completed browser or external step on failure and clean up its children. Linux supervises descendants and records cleanup in the exit receipt when available.
        Handoff transfers to the direct parent (default) or an engaged child. Use its returned name.
        For a paused direct child, list with status(path=...), then reclaim one named process without waking the child. Its exit goes to you under the returned name.
