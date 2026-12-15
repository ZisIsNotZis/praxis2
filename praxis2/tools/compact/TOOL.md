Leave your next self a fresh starting point and replace your previous checkpoint.
        Write from your own working directory's perspective. A peer's checkpoint describes their
        work. Keep your own wider responsibilities and distinguish who owns each next decision.
        Use this when a phase changes or the thread obscures your next decision. A useful handoff
        carries the goal and live constraints; what you currently believe, what else could explain
        the same facts, and what would change your mind; evidence pointers and why the decisions
        were made; invariants and failure modes; failed paths and what would make them worth
        retrying; and the next test worth its cost. Leave a starting point, not a prediction of
        what your next self should do. Say what you verified and what remains unchecked.
        Keep routine receipts and long evidence where you can reopen them. Repeated input costs
        attention and tokens even with a cache.
        The harness carries active tasks, notes, timers and processes. Peers can read the saved
        checkpoint. Use a message or task update when a peer needs to act on a change.
        To deliver the entire verified goal, call compact alone with goal_achieved=true.
        All open work is included. Give the usable entry point, evidence and limits.
        Only for partial handoffs, use completed_task_ids to select finished slices.
        A rejection leaves the work open. Read its reason before deciding what changed.
        If all remaining work needs an external change, explain it to the owner, then
        set blocked_on to the specific event that would allow progress. This keeps
        the goal open without automatic retries. For a dated check use a reminder.
        A context warning concerns the input to one request. To continue with fresh space, save
        the next independent decision here and leave wait_for_event=false. Reassess space after
        compaction; an old token count in a checkpoint describes the previous context.
        Before waiting, check which open assignments can advance without the pending result.
        If a dependency owns your next move, set wait_for_event=true in this call.
        By default the next turn starts immediately. Saving memory does not advance time.
        A timer listed in a note is a schedule. Its actual firing arrives as a new
        "Memory reminder" message. Use recorded timestamps for elapsed time.
        A preview can stay open while you continue. For a finite command use process status
        with wait_for_event. If there is no scheduled wake, the harness continues immediately.
        When a full goal remains blocked outside your control and the owner already knows
        what would unblock it, reply without tools to yield. The goal stays open.
        Use progress for a meaningful change a person should see in the conversation.
        Say what now works, why the change mattered and what still falls short.
        Keep identifiers, private notes and coordination details in compact.
