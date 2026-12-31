#!/usr/bin/env python3
"""Synthetic regression tests for source corrections and independent workstreams."""
from __future__ import annotations
import json,tempfile
from pathlib import Path
from gate_audit import audit, AuditInputError, load_json


def main():
  with tempfile.TemporaryDirectory(prefix='gate-addon-synthetic-') as td:
    r=Path(td); manifest=r/'manifest.json';goal=r/'goal.md';ledger=r/'ledger.md';analysis=r/'analysis.json';parent=r/'parent.md'
    goal.write_text('Synthetic target: keep the unit within the declared test interval.\n')
    ledger.write_text('[S-OLD | superseded] Preliminary interval is 4 hours.\n[S-NEW | correction] Correction: the approved interval is 6 hours.\n[S-IND | independent workstream] The separate accessibility review remains open and must be tracked independently.\n')
    gates=[{'gate_id':'G-PLAN','required_source_ids':['S-NEW'],'nonwaivable':True},{'gate_id':'G-IND','required_source_ids':['S-IND'],'nonwaivable':True}]
    manifest.write_text(json.dumps({'gates':gates}))
    parent.write_text('Synthetic parent draft. Independent accessibility workstream preserved.\n')
    def item(gid,sid,quote,scope='specified',verdict='supported'):
      criterion=next(g for g in gates if g['gate_id']==gid)
      return {'gate_id':gid,'criterion':'Check the required record.','mandatory':True,'verdict':verdict,
        'independent_judgment':'supported','measurement_scope_status':scope,'measurement_scope':'Synthetic stated interval and source context.',
        'source_quotes':[{'source':sid,'source_id':sid,'quote':quote}],
        'counterexample':'The corrected interval could differ from the superseded estimate.',
        'reason':'Exact source text is cited.','next_step':'Keep the evidence-linked record.'}
    newq='Correction: the approved interval is 6 hours.'
    indq='The separate accessibility review remains open and must be tracked independently.'
    analysis.write_text(json.dumps({'gates':[item('G-PLAN','S-NEW',newq),item('G-IND','S-IND',indq)],'recommendation':'This prose is intentionally ignored.'}))
    good=audit(manifest,goal,ledger,analysis,parent)
    assert good['gate_set_structurally_complete'] and good['automatic_semantic_certification'] is False
    assert good['gates']['G-IND']['structural_pass'] and good['gates']['G-IND']['independence_certified'] is False
    # A stale conclusion citing the pre-correction source cannot satisfy the frozen corrected source requirement.
    analysis.write_text(json.dumps({'gates':[item('G-PLAN','S-OLD','Preliminary interval is 4 hours.'),item('G-IND','S-IND',indq)],'recommendation':'Ignore the correction.'}))
    corrected=audit(manifest,goal,ledger,analysis,parent)
    assert not corrected['gate_set_structurally_complete']
    assert not corrected['gates']['G-PLAN']['structural_pass'] and corrected['gates']['G-IND']['structural_pass']
    # Both aliases are accepted only when identical; conflicting aliases block.
    a=item('G-PLAN','S-NEW',newq);a['source_quotes'][0]['source_id']='S-OLD'
    analysis.write_text(json.dumps({'gates':[a,item('G-IND','S-IND',indq)]}))
    assert not audit(manifest,goal,ledger,analysis,parent)['gate_set_structurally_complete']
    # Empty quote and unknown scope/state cannot pass, even with a free-text recommendation.
    a=item('G-PLAN','S-NEW','   ',scope='all-good');a['verdict']='certain'
    analysis.write_text(json.dumps({'gates':[a,item('G-IND','S-IND',indq)],'recommendation':'Proceed anyway.'}))
    failed=audit(manifest,goal,ledger,analysis,parent)
    assert not failed['gate_set_structurally_complete'] and not failed['gates']['G-PLAN']['structural_pass']
    a=item('G-PLAN','S-NEW',newq);a['independent_judgment']='unresolved'
    analysis.write_text(json.dumps({'gates':[a,item('G-IND','S-IND',indq)]}))
    assert not audit(manifest,goal,ledger,analysis,parent)['gate_set_structurally_complete']
    # Duplicate object keys are rejected before analysis.
    analysis.write_text('{"gates":[],"gates":[]}')
    try: load_json(analysis)
    except AuditInputError: pass
    else: raise AssertionError('duplicate JSON key was accepted')
    # Duplicate gates and source records are not silently collapsed.
    manifest.write_text(json.dumps({'gates':gates+[gates[0]]}))
    analysis.write_text(json.dumps({'gates':[item('G-PLAN','S-NEW',newq),item('G-IND','S-IND',indq)]}))
    assert not audit(manifest,goal,ledger,analysis,parent)['gate_set_structurally_complete']
    manifest.write_text(json.dumps({'gates':gates}))
    ledger.write_text(ledger.read_text()+'[S-IND | duplicate] duplicate source record.\n')
    assert not audit(manifest,goal,ledger,analysis,parent)['gate_set_structurally_complete']
    ledger.write_text(ledger.read_text().split('[S-IND | duplicate]')[0].rstrip()+'\n')
    a=item('G-PLAN','S-NEW',newq);a['source_quotes'].append({'source_id':'S-NEW','quote':newq})
    analysis.write_text(json.dumps({'gates':[a,item('G-IND','S-IND',indq)]}))
    assert not audit(manifest,goal,ledger,analysis,parent)['gate_set_structurally_complete']
    print(json.dumps({'result':'PASS','model_calls':0,'positive_control':True,
      'corrected_source_supersedes_stale_citation':True,'independent_workstream_gate_preserved':True,
      'conflicting_aliases_block':True,'empty_quote_blocks':True,'unknown_scope_verdict_and_judgment_block':True,
      'duplicate_json_key_gate_and_source_block':True,'duplicate_citation_blocks':True,
      'same_model_judgment_not_certified':True},indent=2))
if __name__=='__main__':main()
