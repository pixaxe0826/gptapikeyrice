"""GitHub.com REST tools and scoped HTTPS Git credentials."""
import base64
import json
from pathlib import PurePosixPath
import re
from urllib import error, request
from urllib.parse import quote, urlencode, urlsplit

from provider import APIError
from runtime_paths import tls_context
from .evidence import clean, safe_url
from .files import register_secret, secret_name

API = 'https://api.github.com'
VERSION = '2026-03-10'
SEGMENT = re.compile(r'[A-Za-z0-9_.-]{1,100}\Z')
SHA = re.compile(r'[a-fA-F0-9]{40}\Z')


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        return None


def github_request(token, method, route, *, params=None, body=None):
    url = API + route + ('?' + urlencode(params) if params else '')
    req = request.Request(url, data=json.dumps(body).encode() if body is not None else None,
        headers={'Authorization':'Bearer '+token,'Accept':'application/vnd.github+json',
                 'Content-Type':'application/json','X-GitHub-Api-Version':VERSION,'User-Agent':'GPT-Local'},
        method=method)
    opener = request.build_opener(request.ProxyHandler({}),NoRedirect(),request.HTTPSHandler(context=tls_context()))
    try:
        with opener.open(req,timeout=25) as response:
            data=response.read(4_000_001)
        if len(data)>4_000_000:
            raise APIError('GitHub 응답이 너무 큽니다. 더 좁은 범위를 요청하세요.',413)
        return strip_secrets(json.loads(data))
    except error.HTTPError as exc:
        status=exc.code;exc.close()
        raise APIError(f'GitHub 요청 실패 (HTTP {status}). 토큰 범위와 대상 저장소를 확인하세요.',status) from None
    except (OSError,ValueError):
        raise APIError('GitHub 응답을 읽지 못했습니다.',502) from None


def strip_secrets(value):
    if isinstance(value,dict):
        return {key:strip_secrets(item) for key,item in value.items()
                if not re.search(r'token|secret|password|credential',key,re.I)}
    if isinstance(value,list):
        return [strip_secrets(item) for item in value]
    return clean(value)


def repo_parts(repo):
    parts=repo.split('/') if isinstance(repo,str) else []
    if len(parts)!=2 or any(not SEGMENT.fullmatch(part) or part in ('.','..') for part in parts):
        raise APIError('GitHub 저장소는 owner/repository 형식으로 입력하세요.')
    return '/'.join(parts)


def allowed_path(path):
    parts=PurePosixPath(path).parts
    return (bool(parts) and not path.startswith(('/','\\')) and '\\' not in path
            and not any(part in ('.','..') or part.lower()=='.git' or secret_name(part) for part in parts))


def short_repos(repos):
    return [{key:item.get(key) for key in ('full_name','private','html_url','default_branch','permissions')}
            for item in repos if isinstance(item,dict)]


# Only this shell builtin receives the expanded token. Git never writes it to config.
HELPER = r"""!f() { [ "$1" = get ] || exit 0; protocol=; host=; while IFS= read -r line && [ -n "$line" ]; do case "$line" in protocol=*) protocol=${line#protocol=};; host=*) host=${line#host=};; esac; done; [ "$protocol" = https ] && [ "$host" = github.com ] && printf 'username=x-access-token\npassword=%s\n\n' "$GPT_LOCAL_GITHUB_CREDENTIAL"; }; f"""


class GitHub:
    def __init__(self, store):
        self.store=store

    def available(self):
        return bool(self.store and self.store.path.exists())

    def token(self, optional=False):
        if not self.available():
            if optional:return None
            raise APIError('설정에서 GitHub 토큰을 연결하세요.',401)
        token=self.store.load()
        register_secret(token)
        return token

    def save(self, token):
        if not isinstance(token,str) or not re.fullmatch(r'github_pat_[A-Za-z0-9_]{20,490}',token.strip()):
            raise APIError('Fine-grained GitHub 개인 액세스 토큰을 입력하세요.')
        token=token.strip()
        register_secret(token)
        profile=self.profile(token)
        self.store.save(token)
        return profile

    def profile(self, token=None, page=1):
        token=token or self.token(optional=True)
        if not token:return {'connected':False,'repos':[]}
        user=github_request(token,'GET','/user')
        repos=github_request(token,'GET','/user/repos',params={'per_page':30,'page':page,'sort':'updated'})
        return {'connected':True,'login':user.get('login'),'url':safe_url(user.get('html_url','')),
                'repos':short_repos(repos),'page':page}

    def credential_env(self,url):
        try:
            parsed=urlsplit(url)
            valid=(parsed.scheme=='https' and parsed.netloc.lower()=='github.com'
                   and not parsed.query and not parsed.fragment)
        except (ValueError,TypeError):
            valid=False
        if not valid:
            return {}
        token=self.token(optional=True)
        if not token:return {}
        settings=[('credential.helper',''),('credential.https://github.com.helper',HELPER),
                  ('http.followRedirects','false'),('http.sslVerify','true'),('core.hooksPath','/dev/null')]
        env={'GIT_CONFIG_COUNT':str(len(settings)),'GPT_LOCAL_GITHUB_CREDENTIAL':token}
        for index,(key,value) in enumerate(settings):
            env[f'GIT_CONFIG_KEY_{index}']=key
            env[f'GIT_CONFIG_VALUE_{index}']=value
        return env

    def execute(self,name,args):
        token=self.token()
        method='GET'
        params,body=None,None
        if name=='github_list_repos':
            route='/user/repos';params={'page':max(1,args['page']),'per_page':30,'sort':'updated'}
            return {'url':'https://github.com','repos':short_repos(github_request(token,method,route,params=params))}
        if name=='github_search_repos':
            route='/search/repositories';params={'q':args['query'][:500],'page':max(1,args['page']),'per_page':25}
            data=github_request(token,method,route,params=params)
            return {'url':'https://github.com/search?'+urlencode({'q':args['query'][:500],'type':'repositories'}),
                    'total':data.get('total_count'),'repos':short_repos(data.get('items',[]))}
        repo=repo_parts(args['repo'])
        route='/repos/'+repo
        url='https://github.com/'+repo
        number=args.get('number')
        if number is not None and not 1<=number<=10_000_000:
            raise APIError('PR 번호를 확인하세요.')
        ref=quote(args.get('ref',''),safe='')
        page={'per_page':args.get('page_size',30),'page':max(1,args.get('page',1))}
        if name=='github_read_file':
            path=args['path']
            if not allowed_path(path):raise APIError('GitHub 파일 경로 또는 인증 파일 제한을 확인하세요.',403)
            result=github_request(token,'GET',route+'/contents/'+quote(path),params={'ref':args['ref']})
            if not isinstance(result,dict) or result.get('type')!='file':
                raise APIError('GitHub에서 파일 하나를 선택하세요.')
            content=result.get('content','')
            if result.get('encoding')=='base64':
                decoded=base64.b64decode(content)
                content=clean(decoded.decode('utf-8',errors='replace')) if b'\0' not in decoded else '[binary]'
            return {'url':safe_url(result.get('html_url','')) or url,'path':path,'sha':result.get('sha'),'content':content}
        if name=='github_read_tree':
            result=github_request(token,'GET',route+'/git/trees/'+ref,params={'recursive':'1'} if args['recursive'] else None)
            return {'url':url+'/tree/'+ref,'sha':result.get('sha'),'truncated':result.get('truncated',False),
                    'tree':[item for item in result.get('tree',[]) if allowed_path(item['path'])]}
        if name=='github_create_branch':
            branch=args['branch']
            if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._/-]{0,180}',branch) or '..' in branch:
                raise APIError('GitHub 브랜치 이름을 확인하세요.')
            base=args['ref']
            if not SHA.fullmatch(base):
                base=github_request(token,'GET',route+'/commits/'+ref).get('sha','')
            if not SHA.fullmatch(base):raise APIError('기준 커밋 SHA를 확인하세요.')
            method,route,body='POST',route+'/git/refs',{'ref':'refs/heads/'+branch,'sha':base}
            url+='/tree/'+quote(branch,safe='')
        elif name=='github_list_prs':
            route+='/pulls';params=page | {'state':args['state']};url+='/pulls'
        elif name=='github_create_pr':
            body={key:args[key] for key in ('title','body','head','base','draft')}
            method='POST';route+='/pulls';url+='/pulls'
        elif name=='github_checks':
            checks=github_request(token,'GET',route+'/commits/'+ref+'/check-runs',params=page)
            status=github_request(token,'GET',route+'/commits/'+ref+'/status',params=page)
            return {'url':url+'/commit/'+ref,'checks':checks,'status_summary':status}
        else:
            route+='/pulls/'+str(number);url+='/pull/'+str(number)
            if name=='github_update_pr':
                method='PATCH'
                body={key:args[key] for key in ('title','body','base','state') if args[key] is not None}
                if not body:raise APIError('수정할 PR 필드를 입력하세요.')
            elif name=='github_comments':
                route='/repos/'+repo+'/issues/'+str(number)+'/comments';params=page
            elif name=='github_add_comment':
                method='POST';route='/repos/'+repo+'/issues/'+str(number)+'/comments';body={'body':args['body']}
            elif name=='github_pr_files':
                result = github_request(token, 'GET', route+'/files', params=page)
                fields = ('filename','previous_filename','status','additions','deletions','patch')
                files = [{key:item[key] for key in fields if key in item}
                         for item in result if allowed_path(item.get('filename',''))
                         and (not item.get('previous_filename') or allowed_path(item['previous_filename']))]
                return {'url':url+'/files', 'data':files, 'next_page':page['page']+1 if len(result)==page['per_page'] else None}
            elif name=='github_reviews':
                route+='/reviews';params=page
            elif name=='github_add_review':
                method='POST';route+='/reviews';body={key:args[key] for key in ('body','event','commit_id') if args[key] is not None}
            elif name=='github_merge_pr':
                if not SHA.fullmatch(args['expected_head']):raise APIError('PR 헤드 커밋의 전체 SHA를 입력하세요.')
                method='PUT';route+='/merge';body={'merge_method':args['method'],'sha':args['expected_head']}
        data=github_request(token,method,route,params=params,body=body)
        actual=safe_url(data.get('html_url','')) if isinstance(data,dict) else ''
        return {'url':actual or url,'data':data}
