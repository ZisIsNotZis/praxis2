#!/usr/bin/env python3
"""Minimal continuation plugin that delegates execution to V5 native_entry.main."""
from __future__ import annotations
import argparse, hashlib, importlib.util, json, os, re, stat, sys
from pathlib import Path

PROMPT_PATH=Path(__file__).resolve().parent/'freeze/review_prompt.txt'
PROMPT_SHA256='9dff94caa9c90d66cf5bfffabc38bbba0c41758b8ead1e91a2ca668eef8ff1a1'
OPEN='<!-- continuity-kit:owner-requests:v1 sha256='
CLOSE='<!-- /continuity-kit:owner-requests:v1 -->'

class PluginError(ValueError): pass

def sha_bytes(data:bytes)->str: return hashlib.sha256(data).hexdigest()
def load_owner_requests(path):
    p=Path(path).expanduser()
    if p.is_symlink() or not p.is_file(): raise PluginError('owner request input must be a regular non-symlink file')
    try: value=json.loads(p.read_text(encoding='utf-8'))
    except Exception as exc: raise PluginError('owner request input is not valid JSON') from exc
    if not isinstance(value,list) or not value: raise PluginError('owner request input must be a nonempty JSON list of strings')
    if any(not isinstance(x,str) or not x.strip() for x in value): raise PluginError('each owner request must be a nonempty string')
    return [x.strip() for x in value]

def render_owner_block(requests):
    payload=json.dumps({'owner_requests_oldest_first':requests},ensure_ascii=False,separators=(',',':'))
    digest=sha_bytes(payload.encode('utf-8'))
    return f'{OPEN}{digest} -->\n{payload}\n{CLOSE}\n'

def append_owner_requests(workspace,requests):
    root=Path(workspace)
    notes=root/'notes.md'
    if notes.is_symlink(): raise PluginError('refusing symlink notes.md')
    block=render_owner_block(requests)
    before=notes.read_bytes() if notes.exists() else b''
    try: current=before.decode('utf-8')
    except UnicodeDecodeError as exc: raise PluginError('existing notes.md is not UTF-8, refusing to change it') from exc
    if OPEN in current or CLOSE in current:
        if current.count(OPEN)!=1 or current.count(CLOSE)!=1 or block not in current:
            raise PluginError('existing continuity-kit request block is different or malformed; refusing to replace it')
        return {'status':'already_present','notes_sha256':sha_bytes(before),'owner_request_sha256':sha_bytes(json.dumps({'owner_requests_oldest_first':requests},ensure_ascii=False,separators=(',',':')).encode('utf-8')),'existing_bytes_preserved':True}
    prefix=b'' if not before or before.endswith(b'\n') else b'\n'
    addition=prefix+block.encode('utf-8')
    flags=os.O_WRONLY|os.O_APPEND|os.O_CREAT
    if hasattr(os,'O_NOFOLLOW'): flags|=os.O_NOFOLLOW
    try: fd=os.open(notes,flags,0o600)
    except OSError as exc: raise PluginError(f'cannot append notes.md safely: {type(exc).__name__}') from exc
    try:
        st=os.fstat(fd)
        if not stat.S_ISREG(st.st_mode): raise PluginError('notes.md is not a regular file')
        os.write(fd,addition);os.fsync(fd)
    finally: os.close(fd)
    after=notes.read_bytes()
    if not after.startswith(before) or block.encode('utf-8') not in after[len(before):]: raise PluginError('notes.md append verification failed')
    return {'status':'appended','notes_sha256':sha_bytes(after),'owner_request_sha256':sha_bytes(json.dumps({'owner_requests_oldest_first':requests},ensure_ascii=False,separators=(',',':')).encode('utf-8')),'existing_bytes_preserved':after.startswith(before)}

def load_v5(native_entry_path):
    path=Path(native_entry_path).resolve(strict=True)
    if path.name!='native_entry.py' or not path.is_file(): raise PluginError('expected the V5 two_slot_native/native_entry.py entry')
    sys.path.insert(0,str(path.parent))
    spec=importlib.util.spec_from_file_location('continuity_v5_native_entry',path)
    if not spec or not spec.loader: raise PluginError('cannot load the V5 native entry')
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    return module

def main(argv=None):
    prompt_bytes=PROMPT_PATH.read_bytes()
    if sha_bytes(prompt_bytes)!=PROMPT_SHA256: raise SystemExit('frozen review prompt hash mismatch; refusing to continue')
    parser=argparse.ArgumentParser(add_help=False)
    parser.add_argument('--owner-requests',required=True,help='JSON list of authorized synthetic original owner requests')
    plugin_args, native_args=parser.parse_known_args(argv)
    # Parse only the existing V5 arguments needed for safe preflight. All remaining options are passed unchanged to V5 main.
    pre=argparse.ArgumentParser(add_help=False)
    pre.add_argument('--workspace',required=True);pre.add_argument('--allowed-root',required=True);pre.add_argument('--mode',required=True)
    check,_=pre.parse_known_args(native_args)
    if check.mode!='resume': raise SystemExit('continuity plugin only resumes an existing V5 Harness workspace')
    wheel_parser=argparse.ArgumentParser(add_help=False);wheel_parser.add_argument('--wheel',required=True)
    wheel_args,_=wheel_parser.parse_known_args(native_args)
    wheel=Path(wheel_args.wheel).resolve(strict=True)
    native=wheel.parent/'two_slot_native'/'native_entry.py'
    entry=load_v5(native)
    # Exercise the original V5 workspace and resume guard before appending anything.
    try: root=entry.prepare(check.workspace,'resume',check.allowed_root)
    except Exception as exc: raise PluginError(f'V5 resume preflight refused workspace: {type(exc).__name__}: {exc}') from exc
    requests=load_owner_requests(plugin_args.owner_requests)
    append_owner_requests(root,requests)
    prompt=prompt_bytes.decode('utf-8')
    if prompt.encode('utf-8')!=prompt_bytes: raise SystemExit('frozen prompt decoding changed bytes')
    entry.instruction=lambda _mode:prompt
    sys.argv=[sys.argv[0],*native_args]
    return entry.main()

if __name__=='__main__':
    try: raise SystemExit(main())
    except PluginError as exc:
        print(json.dumps({'delivery_status':'setup_error','error':str(exc)},ensure_ascii=False))
        raise SystemExit(1)
