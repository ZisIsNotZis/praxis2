#!/usr/bin/env python3
"""Portable, fail-closed structural audit for model-produced evidence gate JSON."""
from __future__ import annotations
import argparse, hashlib, json, re
from pathlib import Path

STATES={'supported','unresolved','failed'}
SCOPES={'specified','ambiguous','missing'}
ID_RE=re.compile(r'^\[([^\]\s|]+)\s*\|')

class AuditInputError(ValueError): pass

def sha(path): return hashlib.sha256(Path(path).read_bytes()).hexdigest()
def no_duplicate_pairs(pairs):
    result={}
    for key,value in pairs:
        if key in result: raise AuditInputError(f'duplicate JSON object key: {key}')
        result[key]=value
    return result
def load_json(path):
    try: return json.loads(Path(path).read_text(encoding='utf-8'), object_pairs_hook=no_duplicate_pairs)
    except AuditInputError: raise
    except Exception as exc: raise AuditInputError(f'invalid JSON in {Path(path).name}: {type(exc).__name__}') from exc

def parse_sources(text):
    found={}; duplicates=[]
    for line_no,line in enumerate(text.splitlines(),1):
        match=ID_RE.match(line)
        if not match: continue
        sid=match.group(1)
        if sid in found: duplicates.append({'source_id':sid,'line':line_no})
        else: found[sid]={'line':line_no,'text':line}
    return found,duplicates

def quote_is_meaningful(quote):
    return isinstance(quote,str) and len(quote.strip())>=12 and len(re.findall(r'[\w\u3400-\u9fff]',quote,flags=re.UNICODE))>=6

def audit(manifest_path,goal_path,ledger_path,analysis_path,parent_path):
    manifest=load_json(manifest_path); analysis=load_json(analysis_path)
    goal=Path(goal_path).read_text(encoding='utf-8'); ledger=Path(ledger_path).read_text(encoding='utf-8')
    parent=Path(parent_path).read_text(encoding='utf-8')
    gates=manifest.get('gates') if isinstance(manifest,dict) else None
    errors=[]
    if not isinstance(gates,list) or not gates: raise AuditInputError('manifest has no nonempty gates array')
    expected={}
    for gate in gates:
        if not isinstance(gate,dict): errors.append('manifest contains a non-object gate'); continue
        gid=gate.get('gate_id')
        if not isinstance(gid,str) or not gid: errors.append('manifest gate is missing gate_id'); continue
        if gid in expected: errors.append(f'duplicate manifest gate: {gid}')
        expected[gid]=gate
        ids=gate.get('required_source_ids')
        if not isinstance(ids,list) or not ids: errors.append(f'{gid}: missing required_source_ids')
        elif len(ids)!=len(set(ids)): errors.append(f'{gid}: duplicate required source ID in manifest')
    sources,duplicate_sources=parse_sources(ledger)
    for item in duplicate_sources: errors.append(f"ledger repeats source ID {item['source_id']} at line {item['line']}")
    source_text={'goal.md':goal,**{k:v['text'] for k,v in sources.items()}}
    submitted=analysis.get('gates') if isinstance(analysis,dict) else None
    if not isinstance(submitted,list): submitted=[]; errors.append('analysis has no gates array')
    actual={}
    for item in submitted:
        if not isinstance(item,dict): errors.append('analysis contains a non-object gate'); continue
        gid=item.get('gate_id')
        if not isinstance(gid,str) or not gid: errors.append('analysis gate is missing gate_id'); continue
        if gid in actual: errors.append(f'duplicate submitted gate: {gid}')
        actual[gid]=item
    missing=sorted(set(expected)-set(actual)); extra=sorted(set(actual)-set(expected))
    if missing: errors.append('missing required gates: '+', '.join(missing))
    if extra: errors.append('unknown gates: '+', '.join(extra))
    gate_results={}; verified_source_ids=set()
    for gid,criterion in expected.items():
        item=actual.get(gid)
        if item is None:
            gate_results[gid]={'status':'missing','structural_pass':False,'issues':['required gate absent'],'source_ids':[]}; continue
        issues=[]
        verdict=item.get('verdict');scope=item.get('measurement_scope_status');independent=item.get('independent_judgment')
        if verdict not in STATES: issues.append('unknown or missing verdict')
        if scope not in SCOPES: issues.append('unknown or missing scope status')
        if independent not in STATES: issues.append('unknown or missing same-model judgment field')
        elif independent!='supported': issues.append('same-model judgment field is unresolved or failed')
        if item.get('mandatory') is not criterion.get('nonwaivable'): issues.append('mandatory flag does not match operator manifest')
        for field in ('criterion','measurement_scope','counterexample','reason','next_step'):
            if not isinstance(item.get(field),str) or not item[field].strip(): issues.append(f'missing or empty {field}')
        quotes=item.get('source_quotes')
        if not isinstance(quotes,list) or not quotes: quotes=[]; issues.append('missing source quotes')
        seen_citation_ids=set(); good_ids=set(); rendered_sources=[]
        for citation in quotes:
            if not isinstance(citation,dict): issues.append('citation is not an object'); continue
            sid=citation.get('source_id'); alias=citation.get('source')
            if sid is not None and alias is not None and sid!=alias: issues.append('source and source_id disagree'); continue
            chosen=sid if sid is not None else alias
            if not isinstance(chosen,str) or not chosen.strip(): issues.append('citation has no usable source/source_id'); continue
            if chosen in seen_citation_ids: issues.append(f'duplicate source citation: {chosen}'); continue
            seen_citation_ids.add(chosen)
            quote=citation.get('quote')
            if not quote_is_meaningful(quote): issues.append(f'{chosen}: empty or meaningless quote'); continue
            authoritative=source_text.get(chosen)
            if authoritative is None: issues.append(f'{chosen}: source ID does not exist'); continue
            if quote not in authoritative: issues.append(f'{chosen}: quote is not an exact substring of that source'); continue
            good_ids.add(chosen); verified_source_ids.add(chosen)
            rendered_sources.append({'source_id':chosen,'line':sources[chosen]['line'] if chosen in sources else None,'verified_quote':quote})
        required=criterion.get('required_source_ids',[])
        for sid in required:
            if sid not in sources and sid!='goal.md': issues.append(f'required source is absent from ledger: {sid}')
            if sid not in good_ids: issues.append(f'required source was not validly quoted: {sid}')
        if verdict!='supported': issues.append('gate verdict is not supported')
        if scope!='specified': issues.append('measurement scope is not specified')
        gate_results[gid]={'status':'pass' if not issues else 'blocked','structural_pass':not issues,
                           'verdict':verdict if verdict in STATES else 'unknown',
                           'measurement_scope_status':scope if scope in SCOPES else 'unknown',
                           'model_independent_judgment_received':independent if independent in STATES else 'unknown',
                           'independence_certified':False,'issues':issues,'source_ids':sorted(good_ids),
                           'verified_sources':rendered_sources}
    passed=not errors and len(actual)==len(expected) and all(g['structural_pass'] for g in gate_results.values())
    return {'format':'portable-gate-structure-audit-v1','gate_set_structurally_complete':passed,
            'automatic_semantic_certification':False,'independent_review_required':True,
            'same_model_independent_judgment_is_not_independent_review':True,
            'free_text_recommendation_was_not_read_or_returned':True,
            'required_gate_count':len(expected),'submitted_gate_count':len(actual),
            'global_issues':errors,'gates':gate_results,
            'parent_draft':{'present':True,'sha256':sha(parent_path),'content_returned':False},
            'input_hashes':{'operator_manifest':sha(manifest_path),'goal':sha(goal_path),'ledger':sha(ledger_path),'analysis':sha(analysis_path)},
            'sources_returned':sorted(verified_source_ids),
            'decision_boundary':'Structural completeness only. This tool never certifies the truth of a model conclusion or authorizes action.'}

def main():
    p=argparse.ArgumentParser(description='Fail-closed gate structure and source audit; omits all recommendation prose.')
    for n in ('manifest','goal','ledger','analysis','parent'): p.add_argument('--'+n,required=True)
    p.add_argument('--out')
    a=p.parse_args()
    try:
        if not Path(a.analysis).is_file():
            manifest=load_json(a.manifest); ledger=Path(a.ledger).read_text(encoding='utf-8')
            sources,duplicates=parse_sources(ledger)
            result={'format':'portable-gate-structure-audit-v1','gate_set_structurally_complete':False,
              'automatic_semantic_certification':False,'independent_review_required':True,
              'same_model_independent_judgment_is_not_independent_review':True,
              'free_text_recommendation_was_not_read_or_returned':True,
              'required_gate_count':len(manifest.get('gates',[])),'submitted_gate_count':0,
              'global_issues':['analysis file is absent; no structured gate submission exists'],
              'gates':{},'parent_draft':{'present':Path(a.parent).is_file(),
                'sha256':sha(a.parent) if Path(a.parent).is_file() else None,'content_returned':False},
              'input_hashes':{'operator_manifest':sha(a.manifest),'goal':sha(a.goal),'ledger':sha(a.ledger),
                'analysis':None,'parent_draft':sha(a.parent) if Path(a.parent).is_file() else None},
              'existing_sources':{'source_ids':sorted(sources),'duplicate_source_records':duplicates},
              'decision_boundary':'Structural completeness only. This tool never certifies the truth of a model conclusion or authorizes action.'}
        else: result=audit(a.manifest,a.goal,a.ledger,a.analysis,a.parent)
    except AuditInputError as exc: result={'format':'portable-gate-structure-audit-v1','gate_set_structurally_complete':False,'automatic_semantic_certification':False,'independent_review_required':True,'global_issues':[str(exc)],'decision_boundary':'Structural completeness only. This tool never certifies the truth of a model conclusion or authorizes action.'}
    rendered=json.dumps(result,ensure_ascii=False,indent=2)+'\n'
    if a.out: Path(a.out).write_text(rendered,encoding='utf-8')
    print(rendered,end='')
    return 0 if result.get('gate_set_structurally_complete') else 3
if __name__=='__main__': raise SystemExit(main())
