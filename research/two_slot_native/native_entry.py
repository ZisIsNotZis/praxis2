#!/usr/bin/env python3
"""Two-slot native Praxis2 workspace entry for user-supplied goal and evidence."""
from __future__ import annotations
import argparse,hashlib,json,os,re,sys,time,zipfile
from pathlib import Path

ENDPOINT=os.environ.get('PRAXIS2_RESEARCH_URL','')
DEFAULT_BUDGET=60000
DEFAULT_CALL_CAP=8192
SLOTS=('slot1','slot2')
HARNESS_INTERNAL_FILES={'.gitignore','agents.json','children.json','harness.lock','trajectory.jsonl','work-root.json','work.sqlite3','work.sqlite3-shm','work.sqlite3-wal','work.sqlite3-journal'}

class BudgetExhausted(RuntimeError): pass

def reject_symlink_components(path):
    p=Path(path).expanduser()
    if not p.is_absolute(): p=Path.cwd()/p
    probe=Path(p.anchor)
    for part in p.parts[1:]:
        probe=probe/part
        if probe.is_symlink(): raise ValueError('path contains a symlink component')

def known_source_ids(evidence):
    return set(re.findall(r'^\[([^\]\s|]+)\s*\|',evidence,re.M))

def validate_harness_internal(directory):
    internal=Path(directory)
    if not internal.is_dir() or internal.is_symlink(): raise ValueError('Praxis2 internal state must be a real directory')
    for item in internal.iterdir():
        if item.is_symlink(): raise ValueError('Praxis2 internal state contains a symlink')
        if item.is_dir() or item.name not in HARNESS_INTERNAL_FILES: raise ValueError('Praxis2 internal state contains an unapproved entry: '+item.name)

def audit_source_ids(text,evidence):
    known=known_source_ids(evidence)
    cited=set()
    for source_id in known:
        if re.search(r'(?<![A-Za-z0-9_-])'+re.escape(source_id)+r'(?![A-Za-z0-9_-])',text): cited.add(source_id)
    prefixes={re.sub(r'\d+$','',x) for x in known if re.search(r'\d+$',x)}
    unknown=set()
    for prefix in prefixes:
        unknown.update(re.findall(r'(?<![A-Za-z0-9_-])'+re.escape(prefix)+r'\d+(?![A-Za-z0-9_-])',text))
    unknown-=known
    status='fail' if not known or not cited or unknown else 'pass'
    return {'known_source_ids':sorted(known),'cited_ids':sorted(cited),'unknown_ids':sorted(unknown),'status':status}

def check_new_source_handling(text,source_ids,unidentified_change=False):
    if unidentified_change:
        return {'new_source_ids':sorted(source_ids),'handled_with_context':[],'missing_context':sorted(source_ids),
                'status':'blocked_unidentified_evidence_change'}
    handled=[];missing=[]
    for source_id in source_ids:
        lines=[line for line in text.splitlines() if source_id in line]
        meaningful=False
        for line in lines:
            residue=re.sub(re.escape(source_id),'',line)
            if len(re.findall(r'[A-Za-z]{2,}',residue))>=3:
                meaningful=True;break
        (handled if meaningful else missing).append(source_id)
    return {'new_source_ids':sorted(source_ids),'handled_with_context':sorted(handled),'missing_context':sorted(missing),
            'status':'not_applicable' if not source_ids else ('needs_review' if not missing else 'blocked_missing_parent_handling')}

def source_update_state(previous,evidence_text):
    current=known_source_ids(evidence_text)
    before=set(previous.get('evidence_source_ids',[]))
    added=sorted(current-before) if previous else []
    pending=sorted(set(previous.get('pending_new_source_ids',previous.get('new_source_ids',[])))|set(added)) if previous else []
    sha=hashlib.sha256(evidence_text.encode()).hexdigest()
    changed=bool(previous and previous.get('evidence_sha256')!=sha)
    return {'current_source_ids':sorted(current),'new_source_ids':added,'pending_source_ids':pending,
            'evidence_sha256':sha,'evidence_changed':changed,'unidentified_change':changed and not added}

def prepare(workspace,mode,allowed_root):
    reject_symlink_components(workspace);reject_symlink_components(allowed_root)
    scope=Path(allowed_root).expanduser().resolve(strict=True)
    root=Path(workspace).expanduser().resolve(strict=True)
    if not root.is_dir() or root==scope or not root.is_relative_to(scope): raise ValueError('workspace must be a real child directory of the explicitly allowed root')
    for name in ('goal.md','evidence.md'):
        p=root/name
        if not p.is_file() or p.is_symlink(): raise ValueError(f'{name} must be an existing regular file')
    if not known_source_ids((root/'evidence.md').read_text()): raise ValueError('evidence.md must contain at least one [SOURCE-ID | ...] source heading')
    for slot in SLOTS:
        p=root/slot
        if not p.is_dir() or p.is_symlink(): raise ValueError(f'{slot} must be a pre-created empty real directory')
    ledger=root/'.native-workbench-ledger.json'; internal=root/'.praxis2'; final=root/'deliverable.md'
    if mode=='start':
        if internal.exists() or ledger.exists() or final.exists(): raise ValueError('start requires a new workspace without a Harness state, run ledger, or deliverable; use resume for saved work')
        if any(any((root/slot).iterdir()) for slot in SLOTS): raise ValueError('both task slots must be empty on first start')
        expected_dirs=set(SLOTS)
    else:
        if not internal.is_dir() or internal.is_symlink(): raise ValueError('resume requires the existing Praxis2 Harness state directory')
        validate_harness_internal(internal)
        expected_dirs=set(SLOTS)|{'.praxis2'}
    dirs={p.name for p in root.iterdir() if p.is_dir()}
    if dirs!=expected_dirs: raise ValueError('workspace contains unapproved directories')
    allowed_files={'goal.md','evidence.md','.native-workbench-ledger.json'}
    if mode=='resume': allowed_files|={'deliverable.md','analysis.md','notes.md'}
    extras=[p.name for p in root.iterdir() if p.is_file() and p.name not in allowed_files]
    if extras: raise ValueError('workspace contains unapproved files: '+', '.join(sorted(extras)))
    if any(p.is_symlink() for p in root.iterdir()): raise ValueError('workspace contains a symlink entry')
    for slot in SLOTS:
        for child in (root/slot).iterdir():
            if child.is_symlink(): raise ValueError(f'{slot} contains a symlink')
            if child.name=='.praxis2' and mode=='resume':
                validate_harness_internal(child)
                continue
            if not child.is_file() or child.name not in {'deliverable.md'}: raise ValueError(f'{slot} contains an unapproved entry')
    return root

def install_workspace_guard(root):
    from praxis2 import runtime,tools
    old=tools.WorkspaceTools.resolve
    root=Path(root)
    def safe(self,name,**kw):
        p=Path(os.fspath(name));base=Path(self.base)
        lexical=p if p.is_absolute() else base/p
        probe=Path(lexical.anchor) if lexical.is_absolute() else Path('.')
        parts=lexical.parts[1:] if lexical.is_absolute() else lexical.parts
        for part in parts:
            if part in {'','.','..'}:
                if part=='..': probe=probe.parent
                continue
            probe=probe/part
            if probe.is_symlink(): raise tools.ToolError('symlink paths are not permitted')
        target=lexical.resolve(strict=False)
        read_only=bool(kw.get('read_only',False));agent_path=self.agent.path
        if not target.is_relative_to(root): raise tools.ToolError('path is outside the authorized workspace')
        rel=target.relative_to(root).as_posix()
        shared={'goal.md','evidence.md'}
        if agent_path=='/':
            readable=shared|{'deliverable.md','analysis.md','notes.md','slot1/deliverable.md','slot2/deliverable.md'}
            writable={'deliverable.md','analysis.md','notes.md'}
            if read_only and rel not in readable: raise tools.ToolError('root read is outside the workspace whitelist')
            if not read_only and rel not in writable: raise tools.ToolError('root write is outside the workspace output whitelist')
        else:
            try: slot=agent_path.strip('/');slot=slot if slot in SLOTS else ''
            except Exception: slot=''
            if not slot: raise tools.ToolError('child path is not one of the two assigned slots')
            expected_base=root/slot
            if rel in shared and read_only: pass
            elif target.is_relative_to(expected_base):
                local=target.relative_to(expected_base).as_posix()
                if local!='deliverable.md': raise tools.ToolError('child access is limited to its own deliverable.md')
                if not read_only and local!='deliverable.md': raise tools.ToolError('child can only write its own deliverable.md')
            else: raise tools.ToolError('child access is limited to its own slot and read-only goal/evidence')
            if rel in shared and not read_only: raise tools.ToolError('goal.md and evidence.md are read-only')
        if p.is_absolute():
            if target.is_relative_to(base): p=target.relative_to(base)
            elif agent_path=='/' and target.is_relative_to(root): p=target.relative_to(root)
            else: raise tools.ToolError('absolute paths are permitted only inside the assigned directory')
        return old(self,os.fspath(p),**kw)
    tools.WorkspaceTools.resolve=safe
    runtime.SPECS=[spec for spec in runtime.SPECS if spec.get('function',{}).get('name') in {'read','write','tasks'}]

def instruction(mode):
    if mode=='start':
        return ('Read goal.md and evidence.md. You have two empty independent task slots, slot1 and slot2. Decide how to divide the work from the goal and evidence, then use the native tasks tool to assign both slots distinct, useful scopes that you choose. Do not duplicate the same analysis. Give each child a checkpoint that includes its scope, need to cite exact source IDs, and requirement to write slotN/deliverable.md. You will independently read both reports, verify cited IDs and important claims against evidence.md, resolve any conflicts, and write one complete final deliverable.md. Do not alter goal.md or evidence.md. Do not invent evidence. Keep uncertainty and dependencies explicit. Finish only after both child reports are available, both are checked, and the final is written.')
    return ('Resume from the existing Harness state and saved work. Inspect native status for the existing slot1 and slot2 assignments. Do not duplicate or replace a completed assignment. Continue pending work, read both child deliverables, verify source IDs and material claims against goal.md and evidence.md, reconcile conflicts, and write the complete root deliverable.md. Do not alter goal.md or evidence.md. Finish only after both slot reports and the root deliverable are available.')

def completion_status(states,assigned_slots,child_texts,final_text,source_audits,tasks_calls,new_source_handling=None):
    if tasks_calls<1 or set(assigned_slots)!=set(SLOTS): return 'incomplete'
    if any(states.get('/'+slot,{}).get('status')!='done' for slot in SLOTS) or states.get('/',{}).get('status')!='done': return 'incomplete'
    if any(not child_texts.get(slot,'').strip() for slot in SLOTS) or not final_text.strip(): return 'incomplete'
    if any(a.get('status')!='pass' for a in source_audits.values()): return 'validation_blocked'
    if new_source_handling and new_source_handling.get('status') in {'blocked_missing_parent_handling','blocked_unidentified_evidence_change'}: return 'validation_blocked'
    if new_source_handling and new_source_handling.get('status')=='needs_review': return 'needs_review_new_sources'
    return 'complete'

def process_exit_code(status): return {'complete':0,'incomplete':2,'validation_blocked':3,'needs_review_new_sources':3}.get(status,3)

def run(workspace,wheel,mode,allowed_root,budget,request_cap):
    key=os.environ.get('VIBE_PRAXIS2_BEARER','')
    if not ENDPOINT: raise ValueError('PRAXIS2_RESEARCH_URL is required')
    if not key: raise ValueError('VIBE_PRAXIS2_BEARER must be supplied at runtime')
    reject_symlink_components(wheel)
    wheel=Path(wheel).expanduser().resolve(strict=True)
    if not wheel.is_file(): raise ValueError('Praxis2 wheel must be a regular file')
    wheel_hash=hashlib.sha256(wheel.read_bytes()).hexdigest()
    cache=Path(__file__).resolve().parent/'.runtime-cache'/wheel_hash
    if not (cache/'praxis2').is_dir():
        cache.mkdir(parents=True,exist_ok=True)
        with zipfile.ZipFile(wheel) as z:
            for name in z.namelist():
                p=Path(name)
                if p.is_absolute() or '..' in p.parts: raise ValueError('wheel contains an unsafe path')
            z.extractall(cache)
    sys.path.insert(0,str(cache))
    from praxis2.model import Model,ModelError
    from praxis2.runtime import Harness
    from contextlib import closing
    from workspace_adapter_v3 import bind_workspace_adapter
    root=prepare(workspace,mode,allowed_root)
    ledger_path=root/'.native-workbench-ledger.json'
    prior=json.loads(ledger_path.read_text()) if ledger_path.is_file() else {'completion_tokens':0,'runs':[]}
    previous=prior.get('runs',[])[-1] if prior.get('runs') else {}
    spent_before=int(prior.get('completion_tokens',0)); remaining=budget-spent_before
    if remaining<=0: raise BudgetExhausted(f'cumulative completion budget exhausted at {spent_before}; use resume with a larger total cap')
    goal_sha_before=hashlib.sha256((root/'goal.md').read_bytes()).hexdigest()
    evidence_text_before=(root/'evidence.md').read_text()
    source_state=source_update_state(previous,evidence_text_before)
    evidence_sha_before=source_state['evidence_sha256'];evidence_ids_now=set(source_state['current_source_ids'])
    new_source_ids=source_state['new_source_ids'];pending_source_ids=source_state['pending_source_ids']
    evidence_changed_from_previous=source_state['evidence_changed'];unidentified_evidence_change=source_state['unidentified_change']
    root_output_before=(root/'deliverable.md').read_text() if (root/'deliverable.md').is_file() else ''
    root_sha_before=hashlib.sha256(root_output_before.encode()).hexdigest() if root_output_before else None
    child_text_before={slot:(root/slot/'deliverable.md').read_text() if (root/slot/'deliverable.md').is_file() else '' for slot in SLOTS}
    child_hash_before={slot:(hashlib.sha256(child_text_before[slot].encode()).hexdigest() if child_text_before[slot] else None) for slot in SLOTS}
    class Metered(Model):
        def __init__(self):
            super().__init__(base_url=ENDPOINT,model='default',deepseek_compatible=False,reasoning_replay='off',credential_supplier=lambda:key,timeout=900,window=32768)
            self.cap=remaining;self.used=0;self.receipts=[]
        def complete(self,messages,toolspecs,*,short_retry=False,**kwargs):
            left=self.cap-self.used
            if left<=0: raise RuntimeError('cumulative completion budget exhausted')
            sent=min(request_cap,left);self.max_output=sent
            try: out,usage=super().complete(messages,toolspecs,short_retry=short_retry)
            except ModelError as exc:
                usage=exc.usage or {};self.used+=int(usage.get('completion_tokens',0) or 0)
                self.receipts.append({'usage':usage,'output_cap':sent,'error':type(exc).__name__});raise
            self.used+=int(usage.get('completion_tokens',0) or 0)
            calls=out.get('tool_calls',[]) if isinstance(out,dict) else []
            self.receipts.append({'usage':usage,'output_cap':sent,'tool_calls':[c.get('function',{}).get('name') for c in calls if isinstance(c,dict)]})
            return out,usage
    meter=Metered();install_workspace_guard(root);start=time.time()
    from workspace_adapter_v3 import bind_workspace_adapter
    with closing(Harness(root,meter,hold=False)) as h:
        adapter=bind_workspace_adapter(h,meter)
        h.user_input('/',instruction(mode),source='operator',track_task=True)
        deadline=time.monotonic()+3600
        with h.changed:
            while time.monotonic()<deadline:
                running=bool(h.processes.running);scheduled=any(a.wake_at is not None and not a.paused for a in h.agents.values());active=any(a.active for a in h.agents.values())
                if not running and not scheduled and not active: break
                h.changed.wait(.5)
            else: raise TimeoutError('Harness stability timeout; the saved workspace remains resumable')
        states=h.agent_states(set(h.agents));paths=sorted(p for p in h.agents if p!='/')
        children={slot:(root/slot/'deliverable.md').read_text() if (root/slot/'deliverable.md').is_file() else '' for slot in SLOTS}
    final=(root/'deliverable.md').read_text() if (root/'deliverable.md').is_file() else ''
    evidence=(root/'evidence.md').read_text()
    audits={'/':audit_source_ids(final,evidence),**{slot:audit_source_ids(children[slot],evidence) for slot in SLOTS}}
    calls=sum('tasks' in r.get('tool_calls',[]) for r in meter.receipts)
    total_calls=calls+sum(int(r.get('model_originated_tasks_calls',0)) for r in prior.get('runs',[]))
    assigned=[slot for slot in SLOTS if '/'+slot in paths]
    new_source_handling=check_new_source_handling(final,pending_source_ids,unidentified_evidence_change)
    evidence_sha=hashlib.sha256((root/'evidence.md').read_bytes()).hexdigest()
    final_sha=hashlib.sha256(final.encode()).hexdigest() if final else None
    child_hashes={slot:(hashlib.sha256(children[slot].encode()).hexdigest() if children[slot] else None) for slot in SLOTS}
    status=completion_status(states,assigned,children,final,audits,total_calls,new_source_handling)
    row={'mode':mode,'model_alias':'default','endpoint':ENDPOINT,'track_task':True,'adapter':adapter,'completion_tokens':meter.used,'prompt_tokens':sum(int(r.get('usage',{}).get('prompt_tokens',0) or 0) for r in meter.receipts),'usd_cost':'not exposed by local service','states':states,'agent_paths':paths,'assigned_slots':assigned,'model_originated_tasks_calls':calls,'cumulative_model_originated_tasks_calls':total_calls,'source_id_audits':audits,'evidence_source_ids':sorted(evidence_ids_now),'new_source_ids':new_source_ids,'pending_new_source_ids':pending_source_ids,'new_source_handling':new_source_handling,'goal_sha256':goal_sha_before,'evidence_sha256':evidence_sha,'evidence_sha256_before_resume':previous.get('evidence_sha256'),'evidence_changed_from_prior_run':bool(previous and previous.get('evidence_sha256')!=evidence_sha),'unidentified_evidence_change':unidentified_evidence_change,'root_deliverable_sha256_before_run':root_sha_before,'root_deliverable_sha256':final_sha,'root_deliverable_changed_from_prior_run':bool(previous and previous.get('root_deliverable_sha256')!=final_sha),'child_deliverable_sha256_before_run':child_hash_before,'child_deliverable_sha256':child_hashes,'child_deliverables_preserved_from_prior_run':bool(previous and all(previous.get('child_deliverable_sha256',{}).get(k)==v for k,v in child_hashes.items())),'delivery_status':status,'seconds':round(time.time()-start,2),'receipts':meter.receipts}
    prior['completion_tokens']=spent_before+meter.used;prior['runs'].append(row);ledger_path.write_text(json.dumps(prior,ensure_ascii=False,indent=2)+'\n')
    return row

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workspace',required=True);parser.add_argument('--allowed-root',required=True);parser.add_argument('--wheel',required=True)
    parser.add_argument('--mode',choices=('start','resume'),required=True)
    parser.add_argument('--completion-budget',type=int,default=DEFAULT_BUDGET);parser.add_argument('--request-cap',type=int,default=DEFAULT_CALL_CAP)
    args=parser.parse_args()
    try: row=run(args.workspace,args.wheel,args.mode,args.allowed_root,args.completion_budget,args.request_cap)
    except BudgetExhausted as exc:
        print(json.dumps({'delivery_status':'incomplete','error':str(exc)[:500]},ensure_ascii=False));print('Saved Harness state may be resumed with a larger total completion cap.',file=sys.stderr);raise SystemExit(2)
    except TimeoutError as exc:
        print(json.dumps({'delivery_status':'incomplete','error':str(exc)[:500]},ensure_ascii=False));print('Harness did not stabilize. Inspect and resume the same workspace.',file=sys.stderr);raise SystemExit(2)
    except Exception as exc:
        print(json.dumps({'delivery_status':'setup_error','error':str(exc)[:500]},ensure_ascii=False));print('Input, permission, wheel, credential, or runtime setup failed. No completion is claimed.',file=sys.stderr);raise SystemExit(1)
    print(json.dumps(row,ensure_ascii=False,indent=2))
    code=process_exit_code(row['delivery_status'])
    if code==2: print('Not all native slot assignments and root delivery reached a completed state. Resume the same workspace with a larger total cap only if budget exhaustion is confirmed.',file=sys.stderr)
    elif code==3: print('A terminal Harness run has failed source-ID verification. Inspect the output and do not treat it as complete.',file=sys.stderr)
    if code: raise SystemExit(code)

if __name__=='__main__': main()
