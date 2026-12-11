"""Command-line access to the durable run manager and authenticated server."""
import argparse
import getpass
from http.cookies import SimpleCookie
import json
from pathlib import Path
import sys
import time
from urllib import error, request
from urllib.parse import urlsplit
from uuid import UUID

from provider import APIError
from runtime_paths import default_data_dir, tls_context
from .store import TERMINAL


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def authenticated_request(origin):
    url = urlsplit(origin)
    if (url.scheme != 'https' and not (url.scheme == 'http' and url.hostname == '127.0.0.1')
            or not url.hostname or url.username or url.password or url.query or url.fragment
            or url.path not in ('', '/')):
        raise APIError('Use an HTTPS server origin or an HTTP origin on 127.0.0.1.')
    origin = origin.rstrip('/')
    opener = request.build_opener(request.ProxyHandler({}), NoRedirect(),
                                  request.HTTPSHandler(context=tls_context()))
    headers = {'Origin': origin, 'X-GPT-Request': '1', 'Content-Type': 'application/json'}

    def call(path, value=None):
        message = request.Request(origin + path, headers=headers,
                                  data=json.dumps(value).encode() if value is not None else None)
        try:
            with opener.open(message, timeout=20) as response:
                return json.load(response), response.headers
        except error.HTTPError as exc:
            status = exc.code
            exc.close()
            raise APIError(f'GPT Local HTTP request failed ({status}).', status) from None

    _, auth = call('/api/auth/login', {'password': getpass.getpass('GPT Local password: ')})
    cookie = SimpleCookie(auth.get('Set-Cookie', ''))
    if 'gpt_local_session' not in cookie:
        raise APIError('The server did not issue a session cookie.')
    headers['Cookie'] = 'gpt_local_session=' + cookie['gpt_local_session'].value
    return call


def remote(origin, body):
    call = authenticated_request(origin)
    run, _ = call('/api/runs/headless', body)
    run_id = run['run']['id']
    return wait(run_id, lambda: call('/api/runs/' + run_id)[0]['run'],
                lambda: call('/api/runs/' + run_id + '/result')[0])


def wait(run_id, status, result):
    try:
        while status()['status'] not in TERMINAL:
            time.sleep(.25)
        return result()
    except KeyboardInterrupt:
        print('Run ID ' + run_id, file=sys.stderr)
        raise


def checkpoint(args, create_server):
    run_id = args.checkpoint
    token = args.restore_checkpoint
    if args.server:
        body = {'preview_token': token} if token is not None else None
        return authenticated_request(args.server)(f'/api/runs/{run_id}/checkpoint', body)[0]
    server = create_server(None, args.data_dir.expanduser().resolve())
    try:
        checkpoints = server.agent.router.checkpoints
        return checkpoints.restore(run_id, token) if token is not None else checkpoints.preview(run_id)
    finally:
        server.server_close()


def main(argv, create_server):
    parser = argparse.ArgumentParser(prog='GPT Local run')
    parser.add_argument('--project')
    parser.add_argument('--prompt')
    parser.add_argument('--checkpoint', metavar='RUN_ID', help='Preview a run’s file checkpoint')
    parser.add_argument('--restore-checkpoint', metavar='PREVIEW_TOKEN', help='Restore the previewed file checkpoint')
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--model')
    parser.add_argument('--subagents',action='store_true',help='Allow the main run to delegate to workers under the project policy')
    parser.add_argument('--plan', action='store_true', help='Generate a read-only plan')
    parser.add_argument('--worktree',action='store_true')
    parser.add_argument('--branch',help='Optional branch name for --worktree')
    parser.add_argument('--server', help='Origin of a running password-protected GPT Local server')
    parser.add_argument('--data-dir', type=Path, default=default_data_dir())
    parser.add_argument('--interactive-approvals', action='store_true', help='Approve tools in the running server UI')
    args = parser.parse_args(argv)
    if args.checkpoint:
        if args.project or args.prompt or args.plan or args.worktree or args.branch or args.model or args.subagents:
            parser.error('--checkpoint uses a previous run and cannot start a new one')
        try:
            args.checkpoint = str(UUID(args.checkpoint))
        except ValueError:
            parser.error('--checkpoint requires a valid run ID')
    elif not args.project or not args.prompt or args.restore_checkpoint is not None:
        parser.error('provide --project and --prompt, or --checkpoint')
    if args.interactive_approvals and not args.server:
        parser.error('--interactive-approvals requires --server')
    body = {'project': args.project, 'prompt': args.prompt, 'unattended': not args.interactive_approvals,
            'plan': args.plan,'worker_options':{'enabled':args.subagents}}
    if args.worktree or args.branch:
        body.update(worktree=True,branch=args.branch)
    if args.model:
        body['model'] = args.model
    try:
        if args.checkpoint:
            result = checkpoint(args, create_server)
        elif args.server:
            result = remote(args.server, body)
        else:
            server = create_server(None, args.data_dir.expanduser().resolve())
            try:
                run = server.agent.create_headless(body)
                run_id = run['id']
                try:
                    result = wait(run_id, lambda: server.agent.store.get(run_id), lambda: server.agent.result(run_id))
                except KeyboardInterrupt:
                    server.agent.cancel(run_id)
                    raise
            finally:
                server.server_close()
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        if not isinstance(exc, (APIError, OSError)) and not hasattr(exc, 'message'):
            raise
        message = getattr(exc, 'message', str(exc))
        if args.json:
            print(json.dumps({'error': message, 'exit_status': 1}, ensure_ascii=False))
        else:
            print(message, file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    elif args.checkpoint:
        if 'restored' in result:
            print('Restored ' + ', '.join(result['restored']))
        else:
            for file in result['files']:
                print(file['path'] + (' (changed after the run)' if file['conflict'] else ''))
                if file['diff']:
                    print(file['diff'])
                if file['truncated']:
                    print('Diff abbreviated.')
            if result['can_restore']:
                print('Preview token ' + result['preview_token'])
    else:
        if result['answer']:
            print(result['answer'])
        if result.get('worktree'):
            print('Worktree branch '+result['worktree']['branch'])
            if result['worktree'].get('diff'):print(result['worktree']['diff'])
        if result['run']['note']:
            print(result['run']['note'], file=sys.stderr)
    return result.get('exit_status', 0)
