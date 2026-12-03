"""Small, source-preserving memory selection rules. No model or GPU dependency."""
import re

from provider import APIError
from .store import encode


SEPARATOR = '\n[…]\n'
BOUNDARY = re.compile(r'\.(?=\s|$)|[!?。！？;；\n]')
QUALIFIERS = re.compile(
    r'아니|않|못|없|금지|제외|취소|경우|조건|때만|아직|미정|예정|안\s|말아|하지\s*마|단[,，:]|'
    r'\b(?:not|never|unless|only|except|without|maybe|might|if)\b', re.I)


def compress_quotes(content, evidence, fragments):
    """Only whole, ordered sentences/lines may be combined. Keep every quote."""
    if not isinstance(fragments, list) or not 1 <= len(fragments) <= 6:
        raise APIError('압축 인용은 1~6개의 원문 문장이어야 합니다.')
    if content != content.strip():
        raise APIError('압축 내용의 앞뒤 공백을 확인하세요.')
    edges = {0, len(evidence)} | {m.end() for m in BOUNDARY.finditer(evidence)}
    cursor = 0
    spans = []
    for quote in fragments:
        if not isinstance(quote, str) or not quote.strip():
            raise APIError('압축 인용을 확인하세요.')
        start = evidence.find(quote, cursor)
        end = start + len(quote)
        if start < 0:
            raise APIError('압축 인용의 원문과 순서가 일치하지 않습니다.')
        # Whitespace is immaterial at boundaries, but never cut within a sentence.
        left = max(edge for edge in edges if edge <= start)
        right = max(edge for edge in edges if edge <= end)
        if evidence[left:start].strip():
            raise APIError('압축 시 문장의 앞부분을 자를 수 없습니다.')
        if evidence[right:end].strip():
            raise APIError('압축 시 문장의 뒷부분을 자를 수 없습니다.')
        spans.append({'start': start, 'end': end})
        cursor = end
    if content != SEPARATOR.join(fragments):
        raise APIError('압축 내용은 선택한 원문 문장과 일치해야 합니다.')
    return {'method': 'extractive-v1', 'spans': spans,
            'source_chars': len(evidence), 'content_chars': len(content)}


def qualifier_loss(content, evidence, fragments=None):
    """A conservative review gate, not a claim of semantic entailment."""
    if fragments:
        # An omitted qualification may change the meaning of a kept sentence.
        omitted = evidence
        for quote in fragments:
            omitted = omitted.replace(quote, '', 1)
        return bool(QUALIFIERS.search(omitted))
    start = evidence.find(content)
    if start < 0:
        return False
    end = start + len(content)
    left = list(BOUNDARY.finditer(evidence[:start]))
    right = BOUNDARY.search(evidence[end:])
    sentence = evidence[left[-1].end() if left else 0:
                        end + right.end() if right else len(evidence)]
    return set(QUALIFIERS.findall(sentence.casefold())) != set(QUALIFIERS.findall(content.casefold()))


def projection(row):
    """No duplicated evidence/hash text in the working context; IDs allow rereading."""
    return {key: row[key] for key in
            ('id', 'scope', 'key', 'content', 'version', 'updated_at',
             'source_chat_id', 'source_message_id', 'section', 'topic_key', 'fact_type')
            if key in row}


def pack(rows, budget, query_terms, get_terms, limit=28):
    """Keep core preferences, query matches and diverse topics within valid JSON."""
    ranked = []
    for row in rows:
        text = ' '.join(str(row.get(k, '')) for k in ('key', 'content', 'topic_key', 'topic_title'))
        hits = len(query_terms & get_terms(text))
        score = 8 * hits + 2 * row.get('importance', 2) + (row.get('scope') == 'project')
        ranked.append((score, row))
    ranked.sort(key=lambda value: (value[0], value[1]['updated_at'], value[1]['id']), reverse=True)
    core = [r for _, r in ranked if r['scope'] == 'global' and
            r.get('fact_type') == 'preference'][:4]
    remaining = [r for _, r in ranked if r not in core]
    scores = {r['id']: s for s, r in ranked}
    selected = []
    seen = set()
    topics = {}
    used = 2
    # Soft diversity penalty: relevant second facts still beat unrelated topics.
    while core or remaining:
        if core:
            row = core.pop(0)
        else:
            row = max(remaining, key=lambda r: (
                scores[r['id']] - 2 * topics.get((r['scope'], r.get('topic_key', r['key'])), 0),
                r['updated_at'], r['id']))
            remaining.remove(row)
        signature = (row['scope'], row.get('project_id'), row['content'].casefold().strip())
        if signature in seen:
            continue
        value = projection(row)
        cost = len(encode(value)) + bool(selected)
        if used + cost > budget:
            continue  # Try smaller complete records, never slice JSON or a fact.
        selected.append(value)
        used += cost
        seen.add(signature)
        topic = (row['scope'], row.get('topic_key', row['key']))
        topics[topic] = topics.get(topic, 0) + 1
        if len(selected) == limit:
            break
    return selected
