Inspect Git status, diff, history, revisions, branches or line authorship.
        Options by action:
        status: path
        diff: path, staged, ref, context, stat
        log: path, ref, author, since, until
        show: path, ref (e.g. HEAD), stat, context
        blame: path (required), start, end
        branch: all
        Use ref for a revision in diff, log, or show. commit is an alias for ref.
        Limit bounds returned lines. An explicit path can select a repository anywhere on the filesystem.
        Without a path, file listings cover your own scope. Branch lists the repository at your directory.
