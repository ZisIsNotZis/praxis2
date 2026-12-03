Delegate independent outcomes to direct children using their directories.
        Create a new child directory within your own and name it for its outcome, such as
        settlement-review. Add a date for another independent pass. Keep assignment IDs in receipts.
        A status check is tasks: []. Use it when you need live status to decide what to assign or review.
        Wait identifies the child or managed command (with its PID) that can wake this work.
        Use this current status before acting on a remembered process. A dispatch receipt confirms the assignment was recorded.
        When children can proceed and your next decision needs their results, set wait_for_event=true on
        the dispatch or use tasks: [], wait_for_event: true to wait on open children.
        A batch with a runnable child yields until an event, such as delivery or new input.
        A child outside the scheduling scope keeps its assignment and cannot wake you while paused.
        For any assignment with a still-applicable saved checkpoint, set reuse_memory=true. This also
        works for open assignments and covers a child delivering before your dispatch arrives. For a
        new or idle child without an applicable checkpoint, save your own work in own_memory.
        For a fresh independent review, use brief_only=true in the entry and put its starting material
        in task. This dispatch can omit own_memory. The reviewer and its descendants start without
        working memory from above the reviewer.
        Check that the dispatch receipt says "brief only" before relying on an independent reading.
        The reviewer sees task and reason. Keep expected results out of both and out of review materials.
        Workspace files remain readable.
        Put each child's specific outcome in its task. For a research task, name the decision and
        stakes there: what is being decided, why now, your current leaning and why, what evidence
        would change it, constraints, and acceptance. Leave the method and conclusion to the child.
        When a child owns an ongoing project, set goal=true once for the full outcome. Subsequent
        slices and updates use ordinary assignments.
        Give parallel writers their own output directories. Let one owner integrate shared results.
        Identify children by path. Use IDs from dispatch receipts or live status with history(task_id=...).
        Leave the active assignment list to the harness.
        For a child-specific update, put the decision, constraint, or correction in its task.
        Include only children whose next action changes. Say what changes and why in a short paragraph.
        Cite an earlier task or file for detail. Keep routine sign-offs and evidence reviews at your level.
        The child owns the method and routine checks.
        Refresh own_memory when a decision changes how you will resume or coordinate work.
        Omit own_memory and task text for checkpoint and decommission requests. Request a checkpoint when visible
        memory is too old for a decision. Decommission only an idle child.
        If a direct child's assignments are superseded, use state="withdraw" with a reason. This closes your
        assignments without requesting a reply or accepting a delivery. The child must have no live work
        or unresolved tool effects. Send withdrawals in their own batch with no task text or own_memory.
