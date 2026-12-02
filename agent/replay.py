"""Avoid exact echoes in model input; original receipts remain in the journal."""
from .files import redact


def model_result(name,args,result,call_id):
    if not isinstance(result,dict) or result.get('error'):return result
    output=dict(result)
    if name=='write_file' and args.get('expected_hash') is None and result.get('change_id') and 'diff' in result:
        output.pop('diff')
        output['diff_source']={'call_id':call_id,'field':'content','change_id':result['change_id'],
            'note':'New file content is in this call. Full diff remains in the change receipt.'}
    # Reference only THIS call, so normal complete-batch compaction cannot
    # retain a pointer after discarding the call that contains its value.
    if name=='run_command' and isinstance(result.get('argv'),list) and \
            [redact(value) for value in args.get('argv',[])]==result['argv']:
        output.pop('argv')
        output['argv_source']={'call_id':call_id,'field':'argv'}
    return output
