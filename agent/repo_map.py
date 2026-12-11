"""Rank bounded source signatures without importing or executing repository code."""
import ast
from collections import Counter, OrderedDict, defaultdict
from functools import lru_cache
from hashlib import sha256
from importlib import import_module
import os
from pathlib import Path
import re
import stat
import threading

from .files import SKIP, redact, secret_name


LANGUAGES = {'.py':'python', '.js':'javascript', '.jsx':'javascript', '.ts':'typescript',
             '.tsx':'typescript', '.go':'go', '.rs':'rust', '.java':'java',
             '.rb':'ruby', '.c':'c', '.h':'c', '.cpp':'cpp', '.swift':'swift'}
MARKERS = ('.git', 'pyproject.toml', 'package.json', 'Cargo.toml', 'go.mod', 'CMakeLists.txt')
WORDS = re.compile(r'[^\W\d]\w*', re.UNICODE)
DEFINITION = re.compile(
    r'^\s*(?:(?:pub|public|private|protected|static|async|export|default|abstract)\s+)*'
    r'(?:function\s*\*?|fn|func|struct|trait|class|interface|enum|type|def|module)\s+(\w+)'
)
DEFINITION_NODES = frozenset({
    'function_definition', 'function_declaration', 'function_item', 'method_definition',
    'method_declaration', 'class_definition', 'class_declaration', 'struct_item',
    'trait_item', 'interface_declaration', 'type_alias_declaration', 'enum_item',
    'struct_specifier', 'type_spec',
})


@lru_cache(maxsize=16)
def tree_parser(language):
    try:
        from tree_sitter_languages import get_parser
        return get_parser(language)
    except (ImportError, TypeError, ValueError, AttributeError):
        pass
    try:
        from tree_sitter import Language, Parser
        grammar = import_module('tree_sitter_' + language)
        factory = getattr(grammar, 'language', None) or getattr(grammar, 'language_typescript')
        return Parser(Language(factory()))
    except (ImportError, TypeError, ValueError, AttributeError):
        return None


def parse_source(source, data, language):
    parser = tree_parser(language)
    if parser:
        tree = parser.parse(data)
        definitions, references = [], Counter()
        stack = [tree.root_node]
        while stack:
            node = stack.pop()
            name = node.child_by_field_name('name') if node.type in DEFINITION_NODES else None
            if name:
                symbol = data[name.start_byte:name.end_byte].decode('utf-8','replace')
                first = data[node.start_byte:node.end_byte].split(b'\n', 1)[0].decode('utf-8','replace').strip()
                definitions.append((symbol, node.start_point[0]+1, first.split('{',1)[0]))
            if node.type in ('identifier', 'type_identifier', 'field_identifier'):
                references[data[node.start_byte:node.end_byte].decode('utf-8','replace')] += 1
            stack.extend(reversed(node.named_children))
        return definitions, references
    if language == 'python':
        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError, RecursionError):
            pass
        else:
            definitions, references = [], Counter()
            for node in ast.walk(tree):
                if isinstance(node,(ast.FunctionDef,ast.AsyncFunctionDef)):
                    parameters = ', '.join(arg.arg for arg in (*node.args.posonlyargs,*node.args.args,*node.args.kwonlyargs))
                    definitions.append((node.name, node.lineno, f'def {node.name}({parameters})'))
                elif isinstance(node, ast.ClassDef):
                    definitions.append((node.name, node.lineno, 'class '+node.name))
                elif isinstance(node, ast.Name):
                    references[node.id] += 1
                elif isinstance(node, ast.Attribute):
                    references[node.attr] += 1
            return definitions, references
    definitions = [(match[1], index, line.split('{',1)[0].strip())
                   for index,line in enumerate(source.splitlines(),1) if (match:=DEFINITION.match(line))]
    return definitions, Counter(WORDS.findall(source))


def estimate(text):
    return sum(max(1,(len(token.encode('utf-8'))+3)//4)
               for token in re.findall(r'\w+|[^\w\s]|\n', text))


def page_rank(edges, weights):
    total = sum(weights.values())
    personalization = {key:value/total for key,value in weights.items()}
    scores = personalization.copy()
    transitions = {}
    for key, row in edges.items():
        weight = sum(row.values())
        transitions[key] = [(target,value/weight) for target,value in row.items()]
    for _ in range(16):
        sink = sum(value for key,value in scores.items() if key not in transitions)
        nxt = {key:(.15+.85*sink)*value for key,value in personalization.items()}
        for key, row in transitions.items():
            for target, weight in row:
                nxt[target] += .85 * scores[key] * weight
        scores = nxt
    return scores


class RepoMap:
    def __init__(self, projects):
        self.projects = projects
        self.cache = OrderedDict()
        self.lock = threading.RLock()

    @staticmethod
    def is_repo(root):
        return any((root / name).exists() for name in MARKERS)

    def scan(self, path):
        try:
            with os.fdopen(os.open(path, os.O_RDONLY | getattr(os,'O_NOFOLLOW',0) | getattr(os,'O_NONBLOCK',0)), 'rb') as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size > 128_000:
                    return [], Counter()
                stamp = (info.st_mtime_ns, info.st_ctime_ns, info.st_size)
                old = self.cache.get(path)
                if old and old[0] == stamp:
                    self.cache.move_to_end(path)
                    return old[2]
                data = stream.read(128_001)
        except OSError:
            return [], Counter()
        if len(data) > 128_000 or b'\0' in data:
            return [], Counter()
        digest = sha256(data).digest()
        if old and old[1] == digest:
            result = old[2]
        else:
            definitions, refs = parse_source(data.decode('utf-8','replace'), data, LANGUAGES[path.suffix.lower()])
            result = (definitions[:80], Counter(dict(refs.most_common(400))))
        self.cache[path] = (stamp, digest, result)
        self.cache.move_to_end(path)
        if len(self.cache)>1024:
            self.cache.popitem(last=False)
        return result

    def render(self, project_id, query='', paths=(), cancelled=lambda:False):
        project = self.projects.get(project_id)
        root = Path(project['root']).resolve()
        budget = project['config']['repo_map_tokens']
        if not self.is_repo(root):
            return {'map':'', 'estimated_tokens':0, 'files':0}
        names = set(word.lower() for word in WORDS.findall(query[:15000]))
        preferred = set(paths[:64])
        definitions, refs = {}, {}
        with self.lock:
            for directory, dirs, files in os.walk(root):
                if cancelled() or len(refs)>=240:
                    break
                dirs[:] = sorted(name for name in dirs if not name.startswith('.') and name.lower() not in SKIP
                                  and not secret_name(name) and not (Path(directory)/name).is_symlink())
                for name in sorted(files):
                    path = Path(directory) / name
                    if path.suffix.lower() not in LANGUAGES or name.startswith('.') or secret_name(name):
                        continue
                    if path.is_symlink() or not path.resolve().is_relative_to(root):
                        continue
                    relative = path.relative_to(root).as_posix()
                    definitions[relative], refs[relative] = self.scan(path)
                    if len(refs)>=240:
                        break
        if not refs:
            return {'map':'', 'estimated_tokens':0, 'files':0}

        by_name, weights, edges, signatures = defaultdict(list), {}, defaultdict(Counter), {}
        for path, symbols in definitions.items():
            file_node = (path, 0, '')
            weights[file_node] = 12 if path in preferred or path in query or Path(path).stem.lower() in names else 1
            for name, line, signature in symbols:
                node = (path, line, name)
                weights[node] = 8 if name.lower() in names else .5
                signatures[node] = redact(signature.strip())[:180]
                by_name[name].append(node)
                edges[file_node][node] += 2
                edges[node][file_node] += 1
        for path, counts in refs.items():
            source = (path, 0, '')
            for name, count in counts.items():
                targets = by_name.get(name, ())
                if 0 < len(targets) <= 16:
                    for target in targets:
                        if target[0] != path:
                            edges[source][target] += min(4,count)/len(targets)
        scores = page_rank(edges, weights)
        sections = {}
        tokens = 0
        for node in sorted(weights, key=lambda n:(-scores[n], n)):
            path, line, _ = node
            signature = f'  {line} {signatures[node]}\n' if line else ''
            heading = f'{path}\n' if path not in sections else ''
            cost = estimate(heading+signature)
            if tokens+cost <= budget:
                sections.setdefault(path,[]).append(signature)
                tokens += cost
        output = ''.join(path+'\n'+''.join(items) for path,items in sections.items())
        return {'map':output.rstrip(),'estimated_tokens':tokens,'files':len(refs)}
