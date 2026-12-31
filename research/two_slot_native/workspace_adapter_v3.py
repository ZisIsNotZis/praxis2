"""Generic task-independent workspace protocol for Praxis2 native Harness runs."""
from __future__ import annotations
import copy
import threading
from pathlib import Path
from types import MethodType

_PROTOCOL_PREFIX = "[Praxis2 workspace protocol]"
_THREAD_CONTEXT = threading.local()


def available_direct_children(directory):
    """Return safe, existing direct-child directory names, excluding internal/hidden entries."""
    base = Path(directory).resolve()
    names = []
    try:
        entries = list(base.iterdir())
    except OSError:
        return names
    for entry in entries:
        try:
            if entry.name.startswith('.') or entry.name.casefold() in {'.git', '.praxis2'}:
                continue
            if entry.is_symlink() or not entry.is_dir():
                continue
            resolved = entry.resolve(strict=True)
            if resolved.parent != base or not resolved.is_relative_to(base):
                continue
            names.append(entry.name)
        except OSError:
            continue
    return sorted(names)


def _protocol_message(path, children):
    if path == '/':
        locations = ', '.join(f'`{name}`' for name in children) if children else '(none)'
        return (
            f"{_PROTOCOL_PREFIX} Current agent is the workspace root (`/`). Existing direct child "
            f"directories available for native tasks are {locations}. Use only an exact relative path "
            "listed in the tasks tool schema. For a new run assignment, set tasks.own_memory to your "
            "checkpoint so Harness can start the child. Supply a non-empty own_memory checkpoint with non-empty run assignments. Omit own_memory on tasks(tasks=[]) child-status checks. Only run assignments are exposed here. Use tasks(tasks=[]) for status only after a child is commissioned. The shared source ledger is `evidence.md` and "
            "is read-only. A child writes its own `deliverable.md`; the root can read it as "
            "`child-name/deliverable.md`. The root's final output belongs in its own top-level "
            "`deliverable.md`. Use the tasks tool to inspect child status and reconcile delivered reports."
        )
    return (
        f"{_PROTOCOL_PREFIX} Current agent is child `{path}`. Work only on your assigned slice. "
        "There are no direct child directories available to you, so do not call tasks or create nested "
        "assignments. Read shared `../goal.md` and the source ledger at `../evidence.md` without changing either. Write your "
        "own scoped report to `deliverable.md` in your current directory, cite source IDs, and deliver "
        "the report through the native Harness handoff. The root can inspect your report at "
        f"`{path.strip('/')}/deliverable.md`."
    )


def _inject_message(messages, path, children):
    updated = copy.deepcopy(messages)
    marker = _protocol_message(path, children)
    # Put the protocol immediately after the first system message, where it remains visible after compaction.
    system_at = next((i for i, item in enumerate(updated) if item.get('role') == 'system'), None)
    if system_at is None:
        updated.insert(0, {'role': 'system', 'content': marker})
    else:
        updated.insert(system_at + 1, {'role': 'system', 'content': marker})
    return updated


def _adapt_schemas(schemas, path, children):
    updated = copy.deepcopy(schemas)
    result = []
    for schema in updated:
        function = schema.get('function', {})
        name = function.get('name')
        if name == 'tasks':
            # Children have no existing direct child directories. Removing this schema prevents
            # invalid descendant assignments while preserving native dispatch at the root.
            if path != '/' or not children:
                continue
            params = function.get('parameters', {})
            props = params.get('properties', {})
            task_items = props.get('tasks', {}).get('items', {}).get('properties', {})
            path_spec = task_items.get('path', {})
            path_spec['enum'] = list(children)
            path_spec['description'] = (
                'Exact relative name of an existing direct-child directory from the current root. '
                'Choose one of the enumerated directories. Absolute paths, self, siblings, and new directory names are invalid.'
            )
            state_spec = task_items.get('state', {})
            state_spec['enum'] = ['run']
            state_spec['description'] = (
                'Only run assignments are exposed by this workspace adapter. Omit state or use state=run. '
                'Status checks use an empty tasks list after a child has been commissioned.'
            )
            own_memory = props.get('own_memory', {})
            own_memory['minLength'] = 1
            own_memory['description'] = (
                'Non-empty checkpoint required with run assignments, omitted on empty status checks. Summarize the root decision, '
                'evidence ledger location, shared file rules, child output name, and how you will reconcile delivery.'
            )
            function['description'] = (function.get('description', '') +
                '\nRoot-only workspace interface. Use enumerated direct-child paths and run assignments only. Save a useful own_memory checkpoint with new assignments. '
                'Children have no task tool because no nested child directories exist.')
        elif name == 'read':
            function['description'] = (function.get('description', '') +
                '\nWorkspace protocol: root reads `evidence.md` and child reports at `<child>/deliverable.md`. A child reads the shared ledger at `../evidence.md`.')
        elif name == 'write':
            function['description'] = (function.get('description', '') +
                '\nWorkspace protocol: root final file is top-level `deliverable.md`. A child writes only its own `deliverable.md`.')
        result.append(schema)
    return result


def bind_workspace_adapter(harness, model):
    """Bind generic path-enum, checkpoint, shared-ledger, and delivery guidance to one Harness."""
    original_tool_specs = harness.tool_specs
    original_complete = model.complete

    def tool_specs(self, agent, *args, **kwargs):
        children = available_direct_children(agent.directory)
        path = agent.path
        _THREAD_CONTEXT.agent_path = path
        _THREAD_CONTEXT.children = children
        specs = original_tool_specs(agent, *args, **kwargs)
        return _adapt_schemas(specs, path, children)

    def complete(messages, toolspecs, *args, **kwargs):
        path = getattr(_THREAD_CONTEXT, 'agent_path', '/')
        children = getattr(_THREAD_CONTEXT, 'children', [])
        return original_complete(_inject_message(messages, path, children), toolspecs, *args, **kwargs)

    harness.tool_specs = MethodType(tool_specs, harness)
    model.complete = complete
    return {'adapter': 'generic-workspace-protocol-v1', 'root_children': available_direct_children(harness.agents['/'].directory)}
