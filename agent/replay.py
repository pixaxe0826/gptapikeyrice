"""Avoid exact echoes in model input; original receipts remain in the journal."""
from .files import redact
from .store import encode


def model_result(name,args,result,call_id,context_chars=None):
    if not isinstance(result,dict) or result.get('error'):return result
    output=dict(result)
    if name.startswith(('mcp__','github_')) or name in ('get_evidence','run_project_check','search_files','glob_files','linked_folder_search','linked_folder_glob','load_skill'):
        cap=min(16000,(context_chars or 32000)//2)
        serialized=encode(output)
        if len(encode(serialized))>cap:
            preview=serialized[:cap//2]
            while len(encode(encode(preview)))>cap-500:
                preview=preview[:len(preview)//2]
            return {'status':output.get('status'),'truncated':True,'preview':preview,
                    'evidence':output.get('evidence',[])}

    if name=='write_file' and args.get('expected_hash') is None and result.get('change_id') and 'diff' in result:
        output.pop('diff')
        output['diff_source']={'call_id':call_id,'field':'content','change_id':result['change_id'],
            'note':'New file content is in this call. Full diff remains in the change receipt.'}
    # Reference only THIS call, so normal complete-batch compaction cannot
    # retain a pointer after discarding the call that contains its value.
    if name=='linked_folder_read' and 'image_data_url' in output:
        output.pop('image_data_url', None)
        output['image_attached'] = True
    if name=='run_command' and isinstance(result.get('argv'),list) and \
            [redact(value) for value in args.get('argv',[])]==result['argv']:
        output.pop('argv')
        output['argv_source']={'call_id':call_id,'field':'argv'}
    return output
