"""Compare headless GPT Local runs in disposable projects using an existing key store."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
from subprocess import run
from tempfile import TemporaryDirectory
import time

from agent.anthropic import ClaudeModels
from agent.store import TERMINAL
from agent.worker_checks import probe
from agent.workers import PROFILES, resolve
from app import ChatServer, SecretStore
from config import Settings, validate_effort, validate_model


PROMPTS = {
    'repo': (
        'Answer four independent questions about this inventory simulator by reading its code. '
        'What are the default intake concurrency (intake), shipping packing workspace basename '
        '(shipping), packing receipt prefix and hex length (ledger), and expiry in days for '
        'membership passes (members)? Cite file and line for each. Do not change files.'
    ),
    'review': (
        'Review the uncommitted changes in this rebate fixture against the module docstrings. '
        'List every distinct correctness regression in the diff with its file, trigger and '
        'effect. Leave all files unchanged.'
    ),
    'trivial': 'What is 3 plus 4? Reply with exactly the number.',
    'write': (
        'In this fixture update shipping.py so shipping is free on 5 or more items (otherwise 4), '
        'and update discount.py to use a 20% discount (return 80% of the price). '
        'These are independent changes. Use the project check before finishing. '
        'Do not change the check script.'
    ),
}

BEFORE = {
    'quantities.py': '"""Zero quantity is valid. Negative quantities are invalid."""\n'
                     'def valid(quantity):\n    return quantity >= 0\n',
    'rebate.py': '"""A positive rebate reduces the subtotal."""\n'
                 'def total(subtotal, rebate):\n    return subtotal - rebate\n',
}
AFTER = {
    'quantities.py': BEFORE['quantities.py'].replace('>=', '>'),
    'rebate.py': BEFORE['rebate.py'].replace('subtotal - rebate', 'subtotal + rebate'),
}
WRITE = {
    'shipping.py': 'def shipping(items):\n    return 0 if items >= 8 else 4\n',
    'discount.py': 'def discount(price):\n    return price * .9\n',
    'check.py': 'from shipping import shipping\nfrom discount import discount\n'
                'assert shipping(5) == 0 and shipping(4) == 4\n'
                'assert discount(100) == 80\n',
}


def git(root, *args):
    run(['git', '-C', str(root), *args], check=True, capture_output=True)


def seed(root, case):
    if case == 'repo':
        modules = ('intake', 'shipping', 'ledger', 'members', 'stock', 'returns', 'billing', 'suppliers')
        facts = {
            'intake': ('allocation', 'DEFAULT_INTAKE_WORKERS = 3'),
            'shipping': ('packing', "PACKING_WORKSPACE = 'packing-floor'"),
            'ledger': ('formatting', "RECEIPT_PREFIX = 'rcpt_'\nRECEIPT_HEX_LENGTH = 24"),
            'members': ('lifecycle', 'PASS_VALIDITY_SECONDS = 7 * 24 * 60 * 60'),
        }
        for module in modules:
            package = root / module
            package.mkdir()
            (package / '__init__.py').write_text(f'"""Inventory simulator: {module}."""\n')
            for section in ('allocation','packing','formatting','lifecycle','reconciliation','alerts'):
                lines = [f'"""Synthetic inventory simulator module for {module} {section}."""', '']
                fact = facts.get(module)
                if fact and fact[0] == section:
                    lines.extend((fact[1], ''))
                for kind in ('active','reserved','released','expired','pending','completed'):
                    lines.extend((f'def {section}_{kind}(entries):',
                                  f'    return [entry for entry in entries if entry.get("status") == "{kind}"]', ''))
                (package / f'{section}.py').write_text('\n'.join(lines))
        return
    if case in {'review', 'write'}:
        git(root, 'init', '-q')
        for name, content in (BEFORE if case == 'review' else WRITE).items():
            (root / name).write_text(content)
        git(root, 'add', '.')
        git(root, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'Fixture')
    if case == 'review':
        for name, content in AFTER.items():
            (root / name).write_text(content)


def score(case, answer, root):
    answer = answer.lower()
    if case == 'repo':
        return sum(bool(re.search(pattern, answer)) for pattern in
                   (r'(?<!\d)3(?!\d)', r'packing-floor', r'rcpt_.*\b24\b|\b24\b.*rcpt_', r'\b7\s*(?:days?|일)'))
    if case == 'review':
        return sum(('quantities.py' in answer and bool(re.search(r'\bzero\b|\b0\b', answer)),
                    'rebate.py' in answer and bool(re.search(r'add|increas|\+', answer))))
    if case == 'write':
        return int(run(['python3', 'check.py'], cwd=root, capture_output=True).returncode == 0
                   and (root/'check.py').read_text() == WRITE['check.py'])
    return int(answer.strip() == '7')


def counts(manager, state):
    public = manager.store.public(state['id'])
    usage = public['usage']
    with manager.store.connect() as db:
        row = db.execute("""SELECT payload FROM events WHERE run_id=? AND type='run.internal_error'
                            ORDER BY seq DESC LIMIT 1""",(state['id'],)).fetchone()
    return {'status':state['status'],'rounds':state['step'],'note':state['note'],
            'exception_class':json.loads(row[0])['exception_class'] if row else None,
            'input':usage.get('input_tokens'),'cached':usage.get('cached_input_tokens'),
            'output':usage.get('output_tokens'),'unknown_requests':public['unknown_usage_requests']}


def configure(instance, data, settings, workers):
    instance.agent.transport.openai.key_store = SecretStore(data)
    instance.agent.transport.anthropic.models = ClaudeModels(SecretStore(data, 'anthropic-key.dpapi'))
    instance.settings.save(settings)
    if workers:
        policy = instance.agent.router.projects.policy
        policy.configure({'execution':{'workers':workers}})
    instance.agent.router.organizer.set_enabled(False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('data', type=Path)
    parser.add_argument('--cases', nargs='+', choices=tuple(PROMPTS), default=['repo','review','trivial'])
    parser.add_argument('--modes', nargs='+', choices=('single','orchestrated'), default=['single','orchestrated'])
    parser.add_argument('--repeat', type=int, default=3)
    parser.add_argument('--parallel', type=int, default=3)
    parser.add_argument('--model', help='Override the chat model used for these trials.')
    parser.add_argument('--reasoning-effort', help='Override reasoning effort for the trial chat model.')
    parser.add_argument('--timeout', type=int, default=210)
    parser.add_argument('--skip-model-check', action='store_true')
    parser.add_argument('--require-write-workers', action='store_true',
                        help='In the orchestrated write trials, request one write worker per module.')
    args = parser.parse_args()
    production = Settings(args.data).load()
    try:
        model = validate_model(args.model) if args.model else production['model']
        efforts = production['reasoning_by_model']
        if args.reasoning_effort is not None:
            efforts = efforts | {model:validate_effort(args.reasoning_effort,model)}
    except ValueError as exc:
        parser.error(str(exc))
    production = production | {'model':model,'reasoning_by_model':efforts}
    with TemporaryDirectory(prefix='gpt-workers-probe-') as temp:
        disposable = ChatServer(0, Path(temp))
        try:
            policy = disposable.agent.router.projects.policy
            workers = type(policy)(args.data).execution().get('workers',{})
            configure(disposable,args.data,production,workers)
            model = production['model']
            effective = resolve({'model':model,'reasoning_effort':production['reasoning_by_model'].get(model,'default')},
                                {'workers':workers},{})
            for profile in PROFILES:
                selected = effective[profile]
                if not args.skip_model_check:
                    verdict = probe(disposable.agent.transport,selected['model'],selected['reasoning_effort'])
                    print(json.dumps({'probe':profile,**selected,**verdict}),flush=True)
        finally:
            disposable.server_close()

    def trial(spec):
        case, mode, repeat = spec
        delegated = mode == 'orchestrated'
        with TemporaryDirectory(prefix='gpt-workers-trial-') as temp:
            instance = ChatServer(0, Path(temp))
            try:
                configure(instance,args.data,production,workers)
                manager = instance.agent
                project = manager.router.projects.create('Worker benchmark fixture')
                root = Path(project['root'])
                seed(root,case)
                execution = {'internet':False, 'max_total_steps':22}
                if case == 'write':
                    execution.update(check_command=['python3','check.py'])
                    execution['workers']={'write_enabled':delegated}
                manager.router.projects.configure(project['id'],execution)
                start = time.monotonic()
                prompt = PROMPTS[case]
                if case == 'write' and delegated and args.require_write_workers:
                    prompt += (' Exercise delegated writes: assign two write-tier workers in one batch, '
                               'one with shipping.py and one with discount.py as its write scope. '
                               'Apply each committed worker branch with apply_worker_branch before the project check.')
                queued = manager.create_headless({'project':project['id'],'prompt':prompt,
                                                  'worker_options':{'enabled':delegated}})
                while True:
                    state = manager.store.get(queued['id'])
                    if state['status'] in TERMINAL:
                        break
                    if time.monotonic()-start >= args.timeout:
                        manager.cancel(queued['id'])
                        state = manager.store.get(queued['id'])
                        break
                    time.sleep(.2)
                children = manager.workers.children(state['id'])
                answer = state['content']
                with manager.store.connect() as db:
                    has_worktrees = db.execute("SELECT 1 FROM sqlite_master WHERE name='worker_worktrees'").fetchone()
                    applied = db.execute('''SELECT COUNT(*) FROM worker_worktrees w JOIN runs r ON r.id=w.run_id
                        WHERE r.parent_run_id=? AND w.state='cleaned' ''',(state['id'],)).fetchone()[0] if has_worktrees else 0
                return {'case':case,'mode':mode,'repeat':repeat,'model':state['config']['model'],
                        'reasoning_effort':state['config']['reasoning_effort'],
                        'seconds':round(time.monotonic()-start,2),'score':score(case,answer,root),'applied_worker_branches':applied,
                        'note':state['note'],'answer':answer,'parent':counts(manager,state),
                        'workers':[{'task':child['task_key'],'role':child['contract']['role'],
                                    'paths':child['contract']['read_paths'],'model':child['config']['model'],
                                    'generation':child['generation'],'tier':child['permission_tier'],
                                    'result':child['envelope']['summary'] if child['envelope'] else '',**counts(manager,child)} for child in children]}
            finally:
                instance.server_close()

    with ThreadPoolExecutor(max_workers=args.parallel) as parallel:
        work = [(case, mode, repeat) for case in args.cases for mode in args.modes
                for repeat in range(1,args.repeat+1)]
        for result in parallel.map(trial, work):
            print(json.dumps(result, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
