#!/usr/bin/env python3
from __future__ import annotations
import importlib.util,json,tempfile,shutil,sys
from pathlib import Path
HERE=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('continuity_plugin_tested',HERE/'continuity_plugin.py')
p=importlib.util.module_from_spec(spec);spec.loader.exec_module(p)

def check(condition,message):
    if not condition: raise AssertionError(message)

def main():
    prompt=(HERE/'freeze/review_prompt.txt').read_bytes()
    check(p.sha_bytes(prompt)==p.PROMPT_SHA256,'frozen prompt hash')
    with tempfile.TemporaryDirectory(prefix='continuity-plugin-notes-') as td:
        r=Path(td);requests=['Keep the independent review as a separate workstream.','When an input is corrected, retain the old record and update dependent work.']
        notes=r/'notes.md';manual=b'Handwritten context must remain byte-for-byte unchanged.\n'
        notes.write_bytes(manual)
        first=p.append_owner_requests(r,requests)
        after=notes.read_bytes()
        check(first['status']=='appended' and after.startswith(manual),'manual notes preserved and appended')
        second=p.append_owner_requests(r,requests)
        check(second['status']=='already_present' and notes.read_bytes()==after,'same request list is idempotent')
        try: p.append_owner_requests(r,requests+['new, conflicting history'])
        except p.PluginError: pass
        else: raise AssertionError('different block must be refused')
        empty=r/'empty';empty.mkdir()
        made=p.append_owner_requests(empty,requests)
        check(made['status']=='appended' and (empty/'notes.md').is_file(),'absent notes created')
        symlink=r/'linked';target=r/'target.md';target.write_text('protected')
        try: symlink.symlink_to(target)
        except OSError: symlink=None
        if symlink is not None:
            (r/'notes.md').unlink();symlink.rename(r/'notes.md')
            try:p.append_owner_requests(r,requests)
            except p.PluginError: pass
            else:raise AssertionError('symlink notes must be refused')
        bad=r/'bad.json';bad.write_text('{"request":"not a list"}')
        try:p.load_owner_requests(bad)
        except p.PluginError:pass
        else:raise AssertionError('non-list request input must be refused')
    with tempfile.TemporaryDirectory(prefix='continuity-plugin-entry-') as td:
        r=Path(td);workspace=r/'workspace';workspace.mkdir();allowed=r/'allowed';allowed.mkdir()
        request_file=r/'requests.json';request_file.write_text(json.dumps(['synthetic user request']))
        wheel=r/'praxis2.whl';wheel.write_bytes(b'fixture')
        captured={}
        class FakeEntry:
            instruction=None
            def prepare(self,ws,mode,root):
                check(mode=='resume','plugin uses existing resume mode');return Path(ws)
            def main(self):
                captured['prompt']=self.instruction('resume')
                captured['argv']=list(sys.argv)
                return 0
        fake=FakeEntry();old_loader=p.load_v5;p.load_v5=lambda _path:fake
        old_argv=list(sys.argv)
        try:
            code=p.main(['--owner-requests',str(request_file),'--workspace',str(workspace),
              '--allowed-root',str(allowed),'--mode','resume','--wheel',str(wheel),
              '--completion-budget','60000','--request-cap','8192'])
        finally:
            p.load_v5=old_loader;sys.argv=old_argv
        check(code==0 and captured['prompt'].encode('utf-8')==prompt,'original V5 main receives byte-identical frozen prompt')
        check('--owner-requests' not in captured['argv'] and '--mode' in captured['argv'],'new option removed and V5 args preserved')
    print(json.dumps({'result':'PASS','model_calls':0,'frozen_prompt_sha256':p.PROMPT_SHA256,
      'manual_notes_preserved':True,'first_append':True,'same_payload_idempotent':True,
      'different_existing_plugin_block_refused':True,'missing_notes_created':True,'symlink_refused':True,
      'malformed_request_list_refused':True,'native_main_reuse_and_frozen_prompt_forwarding':True},indent=2))

if __name__=='__main__':main()
