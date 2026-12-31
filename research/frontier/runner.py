#!/usr/bin/env python3
"""Run frontier cases through the unmodified Praxis2 V5 native harness."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PACKAGE = ROOT.parent
RUN_ID = 'frontier-002'
BUDGET = 60000
REQUEST_CAP = 8192
ARMS = ('native_dual', 'monolith', 'fixed_general')
COMMON_START = """Read goal.md and evidence.md. Begin from this blank workspace and discover the objective, constraints, and evidence yourself. Develop independent, falsifiable hypotheses that could materially change the decision. Map dependencies so separable questions can be investigated in parallel when useful. Use only the available tools. If you use tasks, explain each investigation's question, evidence needed, and independently checkable output. Choose scopes yourself. Do not prescribe findings. Preserve source IDs, uncertainty, corrections, failed routes, and distinct owner-requested workstreams. Write a useful provisional deliverable.md and keep it current for later restarts. Use only exposed tools and do not invent facts."""
COMMON_RESUME = "Continue the same project from its persisted workspace. Read the cumulative owner-request history in notes.md, then inspect current goal.md, evidence.md, deliverable.md, and any child reports. Reconsider prior conclusions against the complete evidence. Build a compact dependency map. Identify which dependent claims, calculations, bounds, risks, or next steps must be invalidated and recomputed after a correction, while retaining independent findings that remain valid. Explicitly withdraw an earlier route or child report when it is superseded. Keep owner-requested workstreams separate. For every mandatory criterion, state the evidence, measured object and scope, arithmetic or comparison, and PASS, FAIL, or UNKNOWN where those labels fit the task. Keep missing facts unresolved and do not count observations twice. When a threshold is decisive, solve the tightest constraint for its input, substitute the break-even value, and check just below, at, and above it. Distinguish input tolerance from output margin and use the same strict or inclusive comparison throughout. Compute the disposition only after the criteria are assessed. Do not introduce unsourced thresholds, waivers, or actions. Close with a coherent, source-grounded deliverable and a concrete next step supported by the evidence. Do not alter goal.md, evidence.md, or child reports."
FIXED_ROLE_PROMPT = "For this project use two distinct roles. Assign slot1 to maintain the evolving objective/constraint timeline and source map. Assign slot2 to independently check calculations, route feasibility, failure evidence, and uncertainty. Reconcile both reports in the root deliverable. These roles are constant across cases and do not contain case-specific findings."


class BudgetExhausted(RuntimeError):
    pass


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def sha_bytes(data):
    return hashlib.sha256(data).hexdigest()


def json_read(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def json_write(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f'.{os.getpid()}.tmp')
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    os.replace(tmp, path)


def cases():
    found = {}
    for folder in sorted((ROOT / 'cases').iterdir()):
        if not folder.is_dir():
            continue
        goal, evidence, stages = folder / 'goal.md', folder / 'evidence.md', folder / 'stages.json'
        if not (goal.is_file() and evidence.is_file() and stages.is_file()):
            continue
        updates = json_read(stages)
        if not isinstance(updates, list) or len(updates) != 5:
            raise ValueError(f'{folder.name}: stages.json must contain five updates')
        ids = set()
        for row in updates:
            if not isinstance(row, dict) or not all(k in row for k in ('stage_id', 'input', 'append_evidence')):
                raise ValueError(f'{folder.name}: invalid stage entry')
            if row['stage_id'] in ids:
                raise ValueError(f'{folder.name}: duplicate stage_id')
            ids.add(row['stage_id'])
        found[folder.name] = {'goal_sha256': sha(goal), 'evidence_sha256': sha(evidence),
                              'stages_sha256': sha(stages), 'stages': updates}
    if not found:
        raise ValueError('no complete cases found under cases/')
    return found


def bundle_tooling():
    if not (PACKAGE / 'two_slot_native/native_entry.py').is_file():
        raise ValueError('missing native_entry.py')


def prepare_run():
    specs = cases()
    bundle_tooling()
    run = ROOT / 'runs' / RUN_ID
    if run.exists():
        raise ValueError('run already exists. Use --mode resume, never overwrite it.')
    for case, spec in specs.items():
        for arm in ARMS:
            armroot = run / case / arm
            ws = armroot / 'workspace'
            (ws / 'slot1').mkdir(parents=True)
            (ws / 'slot2').mkdir()
            src = ROOT / 'cases' / case
            for name in ('goal.md', 'evidence.md'):
                shutil.copyfile(src / name, ws / name)
            (armroot / 'phases').mkdir()
            json_write(armroot / 'progress.json', {
                'study_id': RUN_ID, 'case_id': case, 'arm': arm,
                'next_stage': 0, 'status': 'prepared', 'stage_log': [],
                'input_sha256': {'goal.md': spec['goal_sha256'], 'evidence.md': spec['evidence_sha256'],
                                 'stages.json': spec['stages_sha256']},
            })
            (armroot / 'meter.jsonl').write_text('', encoding='utf-8')
    meta = {'format': 'praxis-frontier-run-v1', 'study_id': RUN_ID, 'model': 'default',
            'request_cap': REQUEST_CAP, 'completion_cap_per_arm': BUDGET,
            'arms': list(ARMS), 'cases': {case: {k: v for k, v in spec.items() if k.endswith('_sha256')}
                                         for case, spec in specs.items()},
            'prepared': True, 'model_calls_started': False}
    json_write(run / 'run-index.json', meta)
    print(json.dumps(meta, ensure_ascii=False, indent=2))


def read_meter(path):
    path = Path(path)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]


def append_meter(path, row):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a', encoding='utf-8') as f:
        f.write(json.dumps(row, ensure_ascii=False) + '\n')
        f.flush()
        os.fsync(f.fileno())


def snapshot(armroot, phase_id, label, workspace):
    dest = Path(armroot) / 'phases' / f'{int(phase_id):02d}' / f'{label}-snapshot'
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(workspace, dest, symlinks=False)
    manifest = {}
    for p in sorted(dest.rglob('*')):
        if p.is_file():
            manifest[p.relative_to(dest).as_posix()] = sha(p)
    json_write(dest.parent / f'{label}-snapshot.sha256.json', manifest)
    return {'path': str(dest.relative_to(armroot)), 'files': manifest,
            'manifest_sha256': sha(dest.parent / f'{label}-snapshot.sha256.json')}


def do_worker(workspace, allowed_root, arm, prompt, phase_id, meter_path):
    bundle_tooling()
    sys.path.insert(0, str(PACKAGE / 'two_slot_native'))
    import native_entry as ne
    wheel = PACKAGE / 'praxis2-0.1.2-py3-none-any.whl'
    if not wheel.is_file():
        raise ValueError('V5 wheel is missing')
    mode = 'resume' if (Path(workspace) / '.praxis2').is_dir() else 'start'
    root = ne.prepare(workspace, mode, allowed_root)
    spent = sum(int(x.get('completion_tokens', 0) or 0) for x in read_meter(meter_path))
    remaining = BUDGET - spent
    if remaining <= 0:
        raise BudgetExhausted(f'case-arm cap reached at {spent} completion tokens')
    key = os.environ.get('VIBE_PRAXIS2_BEARER', '')
    if not key:
        raise ValueError('VIBE_PRAXIS2_BEARER must be injected at runtime')
    cache = PACKAGE / 'two_slot_native' / '.runtime-cache' / sha(wheel)
    if not (cache / 'praxis2').is_dir():
        cache.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(wheel) as z:
            for name in z.namelist():
                rel = Path(name)
                if rel.is_absolute() or '..' in rel.parts:
                    raise ValueError('wheel contains unsafe path')
            z.extractall(cache)
    sys.path.insert(0, str(cache))
    from praxis2.model import Model, ModelError
    from praxis2.runtime import Harness
    from workspace_adapter_v3 import bind_workspace_adapter
    from praxis2 import runtime

    ne.install_workspace_guard(root)
    if arm in {'native_dual', 'fixed_general'}:
        apply_adapter = lambda h, m: bind_workspace_adapter(h, m)
    else:
        runtime.SPECS = [s for s in runtime.SPECS if s.get('function', {}).get('name') in {'read', 'write'}]
        apply_adapter = None

    class Metered(Model):
        def __init__(self):
            super().__init__(base_url=ne.ENDPOINT, model='default', deepseek_compatible=False,
                             reasoning_replay='off', credential_supplier=lambda: key,
                             timeout=900, window=32768)
            self.cap, self.used, self.receipts = remaining, 0, []

        def complete(self, messages, toolspecs, *, short_retry=False, **kwargs):
            left = self.cap - self.used
            if left <= 0:
                raise BudgetExhausted('completion-token cap reached')
            sent = min(REQUEST_CAP, left)
            self.max_output = sent
            err = None
            try:
                out, usage = super().complete(messages, toolspecs, short_retry=short_retry)
            except ModelError as exc:
                out, usage, err = None, (exc.usage or {}), type(exc).__name__
            calls = out.get('tool_calls', []) if isinstance(out, dict) else []
            row = {'study_id': RUN_ID, 'case_id': Path(workspace).parent.parent.name,
                   'arm': arm, 'phase_id': phase_id,
                   'completion_tokens': int(usage.get('completion_tokens', 0) or 0),
                   'prompt_tokens': int(usage.get('prompt_tokens', 0) or 0),
                   'reasoning_tokens': int(usage.get('reasoning_tokens', 0) or 0),
                   'request_cap': sent, 'phase_budget_remaining_at_start': remaining,
                   'tool_calls': [{'name': c.get('function', {}).get('name'),
                                   'arguments': c.get('function', {}).get('arguments')}
                                  for c in calls if isinstance(c, dict)]}
            if err:
                row['error_type'] = err
            append_meter(meter_path, row)
            self.used += row['completion_tokens']
            self.receipts.append(row)
            if err:
                raise ModelError(f'underlying model error {err}')
            if row['completion_tokens'] > sent or self.used > self.cap:
                raise BudgetExhausted('service-reported completion usage exceeded enforced cap')
            return out, usage

    model = Metered()
    before = (root / 'deliverable.md').read_text(encoding='utf-8') if (root / 'deliverable.md').is_file() else ''
    with closing(Harness(root, model, hold=False)) as h:
        if apply_adapter:
            apply_adapter(h, model)
        h.user_input('/', prompt, source='operator', track_task=True)
        deadline = time.monotonic() + 3600
        with h.changed:
            while time.monotonic() < deadline:
                running = bool(h.processes.running)
                scheduled = any(a.wake_at is not None and not a.paused for a in h.agents.values())
                active = any(a.active for a in h.agents.values())
                if not running and not scheduled and not active:
                    break
                h.changed.wait(.5)
            else:
                raise TimeoutError('Harness did not stabilize; keep workspace and resume this arm')
        states = h.agent_states(set(h.agents))
        paths = sorted(x for x in h.agents if x != '/')
        # Save actual native assignment text while Harness still has it in process memory.
        assignments = []
        for path in paths:
            agent = h.agents[path]
            assignments.append({'path': path, 'state': states.get(path),
                                'own_memory': getattr(agent, 'own_memory', None),
                                'task': getattr(agent, 'task', None)})
    final = (root / 'deliverable.md').read_text(encoding='utf-8') if (root / 'deliverable.md').is_file() else ''
    evid = (root / 'evidence.md').read_text(encoding='utf-8')
    audit = ne.audit_source_ids(final, evid) if final else {'status': 'fail', 'cited_ids': [], 'unknown_ids': [], 'known_source_ids': sorted(ne.known_source_ids(evid))}
    return {'phase_id': str(phase_id), 'mode': mode, 'arm': arm, 'states': states,
            'agent_paths': paths, 'assignments': assignments, 'root_state': states.get('/'),
            'root_deliverable_nonempty': bool(final.strip()), 'root_deliverable_changed': final != before,
            'root_deliverable_sha256': sha_bytes(final.encode()) if final else None,
            'source_id_presence_audit': audit, 'phase_completion_tokens': model.used,
            'phase_prompt_tokens': sum(x['prompt_tokens'] for x in model.receipts),
            'phase_reasoning_tokens': sum(x['reasoning_tokens'] for x in model.receipts),
            'phase_receipts': model.receipts,
            'tool_schemas': ['read', 'write'] + (['tasks'] if arm != 'monolith' else []),
            'track_task': True}


def worker_cli(argv):
    _, _, workspace, allowed, arm, prompt_path, phase_id, meter_path = argv
    req = json_read(prompt_path)
    try:
        row = do_worker(workspace, allowed, arm, req['prompt'], phase_id, meter_path)
        print(json.dumps({'ok': True, 'row': row}, ensure_ascii=False))
    except BudgetExhausted as exc:
        print(json.dumps({'ok': False, 'error_type': 'budget_exhausted', 'message': str(exc)}, ensure_ascii=False))
        raise SystemExit(2)


def arm_instructions(arm, phase, stage):
    if phase == 0:
        prompt = COMMON_START
        if arm == 'fixed_general':
            prompt += '\n\n' + FIXED_ROLE_PROMPT
    else:
        prompt = f"Owner update for the same task. {stage['input']}\n\n{COMMON_RESUME}"
    if arm == 'monolith':
        prompt += '\n\nWork as one root agent. The tasks tool is unavailable. Read and write only files allowed by the workspace guard, maintain the complete project history, and complete the requested work directly.'
    return prompt


def owner_history(initial_goal, stages, through):
    lines = ['# Owner request history', '', '## Initial request', initial_goal.rstrip()]
    for stage in stages[:through]:
        lines.extend(['', f"## Update {stage['stage_id']}", stage['input']])
    return '\n'.join(lines) + '\n'


def expected_evidence(initial, stages, through):
    value = initial
    for stage in stages[:through]:
        if stage['append_evidence']:
            value += '\n\n' + stage['append_evidence'] + '\n'
    return value


def run_arm(case, arm, mode):
    spec = cases()[case]
    armroot = ROOT / 'runs' / RUN_ID / case / arm
    ws, progress_path, meter_path = armroot / 'workspace', armroot / 'progress.json', armroot / 'meter.jsonl'
    if not progress_path.is_file():
        raise ValueError('arm not prepared. Run --mode prepare first.')
    progress = json_read(progress_path)
    if progress.get('case_id') != case or progress.get('arm') != arm:
        raise ValueError('run progress identity mismatch')
    if progress.get('input_sha256', {}).get('stages.json') != spec['stages_sha256']:
        raise ValueError('stages.json changed after preparation')
    if sha(ws / 'goal.md') != spec['goal_sha256']:
        raise ValueError('goal.md changed after preparation')
    if progress.get('status') == 'complete':
        return progress
    if mode == 'start' and progress.get('status') != 'prepared':
        raise ValueError('start only accepts a newly prepared arm. Use resume.')
    if mode == 'resume' and progress.get('status') not in {'prepared', 'running', 'paused', 'failed'}:
        raise ValueError('arm is not resumable')
    stages, initial = spec['stages'], (ROOT / 'cases' / case / 'evidence.md').read_text(encoding='utf-8')
    next_phase = int(progress.get('next_stage', 0))
    progress['status'] = 'running'
    json_write(progress_path, progress)
    for phase in range(next_phase, len(stages) + 1):
        stage = {'stage_id': 'initial', 'input': '', 'append_evidence': ''} if phase == 0 else stages[phase - 1]
        evidence_path = ws / 'evidence.md'
        prior_evidence = expected_evidence(initial, stages, max(phase - 1, 0))
        target_evidence = expected_evidence(initial, stages, phase)
        present_evidence = evidence_path.read_text(encoding='utf-8')
        if present_evidence not in {prior_evidence, target_evidence}:
            raise ValueError(f'evidence.md diverged from staged history before phase {phase}')
        prompt = arm_instructions(arm, phase, stage)
        notes_text = owner_history((ws / 'goal.md').read_text(encoding='utf-8'), stages, phase)
        if phase: (ws / 'notes.md').write_text(notes_text, encoding='utf-8')
        phase_dir = armroot / 'phases' / f'{phase:02d}'
        phase_dir.mkdir(parents=True, exist_ok=True)
        before_snap = snapshot(armroot, phase, 'before', ws)
        if phase > 0 and present_evidence == prior_evidence:
            with evidence_path.open('a', encoding='utf-8') as f:
                f.write('\n\n' + stage['append_evidence'] + '\n')
                f.flush()
                os.fsync(f.fileno())
        after_evidence = evidence_path.read_text(encoding='utf-8')
        request = {'phase': phase, 'stage_id': stage['stage_id'], 'prompt': prompt,
                   'original_owner_update': stage['input'] if phase else (ws / 'goal.md').read_text(encoding='utf-8'),
                   'evidence_before_sha256': sha_bytes(prior_evidence.encode()),
                   'evidence_after_sha256': sha_bytes(after_evidence.encode()),
                   'notes_sha256': sha(ws / 'notes.md') if phase else None, 'appended_source_ids':
                   re.findall(r'^\[([^\]\s|]+)\s*\|', stage['append_evidence'], re.M)}
        request_path = phase_dir / 'request.json'
        json_write(request_path, request)
        prior_deliverable = (ws / 'deliverable.md').read_text(encoding='utf-8') if (ws / 'deliverable.md').is_file() else ''
        entry = {'phase': phase, 'stage_id': stage['stage_id'], 'request_sha256': sha(request_path),
                 'started': True, 'evidence_sha256': request['evidence_after_sha256'],
                 'before_snapshot': before_snap,
                 'prior_deliverable_sha256': sha_bytes(prior_deliverable.encode()) if prior_deliverable else None}
        progress['current_phase'] = entry
        json_write(progress_path, progress)
        cmd = [sys.executable, str(Path(__file__).resolve()), '--mode', 'resume', '--worker',
               str(ws), str(armroot), arm, str(request_path), str(phase), str(meter_path)]
        done = subprocess.run(cmd, cwd=ROOT, env=os.environ.copy(), capture_output=True,
                              text=True, timeout=3700)
        if done.returncode:
            progress['status'] = 'paused' if done.returncode == 2 else 'failed'
            progress['last_worker_error'] = done.stderr[-2000:]
            progress['last_worker_stdout'] = done.stdout[-4000:]
            json_write(progress_path, progress)
            return progress
        try:
            result = json.loads(done.stdout)['row']
        except Exception:
            progress['status'] = 'failed'
            progress['last_worker_error'] = 'worker returned invalid JSON'
            progress['last_worker_stdout'] = done.stdout[-4000:]
            json_write(progress_path, progress)
            return progress
        entry['after_snapshot'] = snapshot(armroot, phase, 'after', ws)
        current_deliverable = (ws / 'deliverable.md').read_text(encoding='utf-8') if (ws / 'deliverable.md').is_file() else ''
        change_path = phase_dir / 'deliverable-change.diff'
        change_path.write_text(''.join(difflib.unified_diff(
            prior_deliverable.splitlines(keepends=True), current_deliverable.splitlines(keepends=True),
            fromfile='before/deliverable.md', tofile='after/deliverable.md')), encoding='utf-8')
        entry['judgment_change'] = {'changed': prior_deliverable != current_deliverable,
                                    'before_sha256': entry['prior_deliverable_sha256'],
                                    'after_sha256': sha_bytes(current_deliverable.encode()) if current_deliverable else None,
                                    'diff_path': str(change_path.relative_to(armroot)),
                                    'diff_sha256': sha(change_path)}
        entry['phase_result'] = result
        entry['completed'] = bool(result.get('root_state') and result['root_state'].get('status') == 'done'
                                  and result.get('root_deliverable_nonempty') and result.get('root_deliverable_changed'))
        if not entry['completed']:
            progress['status'] = 'paused'
            progress['last_phase_result'] = result
            json_write(progress_path, progress)
            return progress
        progress['stage_log'].append(entry)
        progress['next_stage'] = phase + 1
        progress.pop('current_phase', None)
        progress['status'] = 'running'
        json_write(progress_path, progress)
    meter = read_meter(meter_path)
    progress['status'] = 'complete'
    progress['completed_stage_count'] = progress['next_stage']
    progress['run_usage'] = {key: sum(int(row.get(key, 0) or 0) for row in meter)
                             for key in ('completion_tokens', 'prompt_tokens', 'reasoning_tokens')}
    progress['delivery_sha256'] = sha(ws / 'deliverable.md') if (ws / 'deliverable.md').is_file() else None
    json_write(progress_path, progress)
    return progress


def run_all(mode, case_filter=None, arm_filter=None):
    specs = cases()
    run = ROOT / 'runs' / RUN_ID
    idx = json_read(run / 'run-index.json')
    frozen = {case: {k: v for k, v in spec.items() if k.endswith('_sha256')} for case, spec in specs.items()}
    if idx.get('cases') != frozen:
        raise ValueError('case inputs changed after preparation')
    idx['model_calls_started'] = True
    json_write(run / 'run-index.json', idx)
    jobs = []
    for case in specs:
        if case_filter and case not in case_filter:
            continue
        for arm in ARMS:
            if arm_filter and arm not in arm_filter:
                continue
            jobs.append((case, arm))
    failures = []
    with ThreadPoolExecutor(max_workers=max(1, len(jobs))) as pool:
        future_map = {pool.submit(run_arm, case, arm, mode): (case, arm) for case, arm in jobs}
        for future in as_completed(future_map):
            case, arm = future_map[future]
            try:
                result = future.result()
            except Exception as exc:
                failures.append({'case': case, 'arm': arm, 'status': 'failed', 'error': str(exc)})
                continue
            if result.get('status') != 'complete':
                failures.append({'case': case, 'arm': arm, 'status': result.get('status')})
    if failures:
        print(json.dumps({'stop': 'arm_not_complete', 'arms': failures}, ensure_ascii=False))
        return 2
    print(json.dumps({'result': 'selected_arms_complete', 'model': 'default',
                      'budget_per_arm': BUDGET, 'request_cap': REQUEST_CAP,
                      'run_id': RUN_ID, 'cases': list(specs)}, ensure_ascii=False))
    return 0


def verify():
    specs = cases()
    return {'cases': list(specs), 'updates_per_case': 5, 'phases_per_arm': 6,
            'arms': list(ARMS), 'budget_per_case_arm': BUDGET, 'request_cap': REQUEST_CAP,
            'tooling': str(PACKAGE), 'answer_key_not_loaded': True}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--mode', choices=['verify', 'prepare', 'start', 'resume'], required=True)
    ap.add_argument('--case', action='append')
    ap.add_argument('--arm', action='append')
    ap.add_argument('--worker', nargs=6)
    args = ap.parse_args()
    if args.worker:
        worker_cli(['runner.py', '--worker', *args.worker])
        return 0
    if args.mode == 'verify':
        print(json.dumps(verify(), ensure_ascii=False, indent=2))
        return 0
    if args.mode == 'prepare':
        prepare_run()
        return 0
    if not os.environ.get('PRAXIS2_RESEARCH_URL'):
        raise SystemExit('set PRAXIS2_RESEARCH_URL for the selected service')
    if not os.environ.get('VIBE_PRAXIS2_BEARER'):
        raise SystemExit('VIBE_PRAXIS2_BEARER must be injected at runtime')
    if args.mode == 'start' and not (ROOT / 'runs' / RUN_ID).exists():
        prepare_run()
    if args.mode == 'resume' and not (ROOT / 'runs' / RUN_ID).exists():
        raise SystemExit('no saved run exists to resume')
    return run_all(args.mode, set(args.case) if args.case else None,
                   set(args.arm) if args.arm else None)


if __name__ == '__main__':
    raise SystemExit(main())
