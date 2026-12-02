"""Resolve file mentions in the originating message's workspace, without reading content."""
import os
from pathlib import Path
import re
from urllib.parse import parse_qs,unquote,urlsplit

from provider import APIError


def local_path(target):
    if not isinstance(target,str) or not target or len(target)>4096 or '\0' in target:
        raise APIError('파일 경로를 확인하세요.')
    if re.match(r'^[A-Za-z]:[\\/]',target):
        return unquote(target.split('#',1)[0])
    parts=urlsplit(target)
    if parts.scheme not in ('','file') or parts.netloc not in ('','localhost'):
        raise APIError('작업 파일 경로만 사용할 수 있습니다.',403)
    if parts.path=='/api/files/download':
        paths=parse_qs(parts.query).get('path',[])
        if len(paths)!=1:raise APIError('파일 경로를 확인하세요.')
        return paths[0]
    path=unquote(parts.path)
    if os.name=='nt' and parts.scheme=='file' and re.match(r'^/[A-Za-z]:/',path):
        path=path[1:]
    return path


def resolve_links(store,projects,files,vault,chat_id,message_id,targets):
    if not isinstance(targets,list) or len(targets)>60:
        raise APIError('파일 링크 개수를 확인하세요.')
    if any(not isinstance(value,str) or len(value)>4096 for value in targets):
        raise APIError('파일 링크 형식을 확인하세요.')
    chat=vault.get(chat_id)
    if not any(m['id']==message_id and m['role']=='assistant' for m in chat['messages']):
        raise APIError('파일 링크의 답변을 찾을 수 없습니다.',404)
    with store.connect() as db:
        row=db.execute('SELECT project_id FROM runs WHERE chat_id=? AND answer_id=? ORDER BY created_at DESC LIMIT 1',
                       (chat_id,message_id)).fetchone()
        if row is None:
            row=db.execute('SELECT project_id FROM chat_projects WHERE chat_id=?',(chat_id,)).fetchone()
    if not row or not row['project_id']:
        return {'links':[{'target':target,'status':'unavailable'} for target in targets]}
    project=projects.get(row['project_id']);root=Path(project['root']).resolve()
    results=[]
    for target in targets:
        value={'target':target}
        try:
            requested=local_path(target)
            raw=Path(requested)
            if raw.is_absolute() and not raw.is_relative_to(root):
                raise APIError('작업 폴더 밖의 파일입니다.',403)
            path=files.path(project['id'],requested)
            if not path.is_file():
                value['status']='missing'
            else:
                value.update(status='available',project_id=project['id'],
                             project_name=project['name'],path=path.relative_to(root).as_posix())
        except PermissionError:
            value['status']='blocked'
        except APIError as exc:
            value['status']='blocked' if exc.status==403 else 'invalid'
        except (OSError,ValueError):
            value['status']='unavailable'
        results.append(value)
    return {'links':results}
