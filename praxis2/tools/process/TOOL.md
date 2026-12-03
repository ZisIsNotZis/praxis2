Run or manage a named process. Use file and Git tools for those operations.
        Respect ownership for writes made by the program. If a path belongs to another Agent,
        coordinate the change with its owner via tasks or your parent.
        Spawn returns immediately. If your next step needs a finite command's result, set
        wait_for_event=true on the spawn itself to continue from its exit in one round trip.
        Group cheap checks that answer the same question so you can judge their results together.
        With action omitted, argv starts a process; without argv, the tool checks status.
        Check status before launching a duplicate or scanning the host. Give a name to check one process,
        or omit it to list yours.
        Use action="resources" to sample RAM, CPU, disk space and configured shared process capacity.
        If a fork fails, check shared capacity before retrying. Rejections are group totals.
        This action accepts only reason.
        At spawn, choose a short name or use the process ID returned in the receipt.
        Use that name or ID to manage the running process.
        Spawn takes argv without a shell and path as cwd (default .).
        Each command gets its own temporary directory. Linux removes it on verified exit.
        Put results you need afterwards in your project and include their paths in the receipt.
        Start previews in the foreground. On Linux, the supervisor reaps adopted children during the run
        and cleans up remaining descendants on exit.
        Status updates default to 300s. A spawn with wait_for_event defaults to a 180s reminder.
        Other launches default to 3600s. A named status wait brings forward an implicit reminder
        to within 180s of that request. Explicit reminders keep their existing deadlines.
        The reminder leaves the process running.
        At spawn, use report_interval_s=0 for previews whose logs only show routine access, and soft_timeout_s=0
        if a reminder would be unnecessary. Use action="report" with report_interval_s to change periodic updates
        on a running process. Its logs and exit notification are still available.
        Periodic output uses the normal wake delay even with wait_for_event. A readiness check should
        exit when the service responds or its deadline expires. For checks that start browsers or other
        external processes, report the last completed step on failure and clean up the children.
        Give finite checks a wall-clock limit. On Linux use hard_timeout_s; otherwise set a limit in the program.
        Use soft_timeout_s for a reminder before that limit. Periodic progress receipts require new output.
        For programs that produce a report or verbose diagnostics, print the decisive result and its path.
        Successful exits default to a short log excerpt. Set output_chars on spawn for a specific excerpt size.
        Use output_chars=0 if you only need the exit code and log path.
        When a command must inspect private settings and you need only its exit status, set capture_output=false
        to discard stdout and stderr before recording. Keep credentials out of argv, stdin and tool messages.
        Each Agent can have one running process per name.
        For verification, run the check directly when possible and use output_chars to trim the preview.
        In a wrapper, capture each required check's exit status before printing logs or running diagnostics.
        Compare actual results with the expected outcomes, including controls expected to fail. Return
        failure when a required check fails unexpectedly or was never run.
        Read the log when the exit receipt omits a detail you need.
        A log read returns its current contents, even if empty. Two consecutive turns that only read the same
        unchanged live log can yield while a reminder or hard timeout is still due. Use wait_for_event to wait
        explicitly for a finite command, or continue the interaction with a preview.
        Interrupt requests graceful cancellation. Kill forces it. After a signal exit, the Linux
        supervisor's exit receipt confirms descendant cleanup when available.
        Handoff takes a direct parent (default)
        or engaged child path. The name gets the source path as seen by the recipient and a suffix on collision.
        Use the name returned by handoff.
        For a paused direct child, use status(path=...) to list its processes. Use action="reclaim"
        with the child path and one process name to take ownership without waking the child.
        Use the returned name to stop or keep the process. Its exit result goes to you.
        Use action="background" on a running preview or service you are keeping available.
        It stays managed and transferable. Its progress and exit do not wake you or hold your work.
        Use a separate finite check for readiness or other results you need.
