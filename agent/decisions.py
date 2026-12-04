"""Grounded before/after decisions: the selected model judges meaning, the harness checks authority/order."""
import hashlib
from provider import APIError
from knowledge import VaultError
from .chronology import Chronology,decisive
from .memory_policy import compress_quotes

POLICY='''Project decision policy: compare statements about the SAME subject and scope.
The latest explicit USER decision wins over an earlier user decision and over stale memory summaries.
Order within a chat comes from message_index; across chats use submitted_at from actual run submissions.
Do not use chat save time, extraction time, UUID order, search rank, assistant suggestions, quoted documents,
questions or hypothetical proposals as a newer decision. Unknown cross-chat order stays unresolved.
If there is a conflict/change, finish with finish_with_decisions (not plain finish_answer), recording BOTH
original user quotes/evidence IDs, what changed, and updated or unresolved. Cite the latest decision in
the answer. If needed search/read further before deciding. Current user instructions take precedence.
No irreversible memory rewriting is performed by reporting a change.'''


class Decisions:
    def __init__(self,router):self.router=router;self.clock=Chronology(router.store)
    def source(self,run,ref):
        evidence=self.router.evidence.get(ref['id'],run);meta=evidence['metadata']
        if evidence['kind']!='chat_message':raise APIError('결정 비교에는 대화 원문 근거를 사용하세요.')
        try:chat,message,index=self.router.manager.server.vault.message(meta['chat_id'],meta['message_id'])
        except VaultError:raise APIError('결정 출처를 현재 읽을 수 없습니다. 원문을 다시 확인하세요.',409) from None
        assignments=self.router.projects.assignments();blocked={cid for cid,_ in self.router.memory.blocked_sources()}
        if not chat['shared'] or chat['id'] in blocked or (chat['id']!=run['chat_id'] and assignments.get(chat['id'])!=run['project_id']):raise APIError('현재 프로젝트에서 공유할 수 없는 결정 출처입니다.',403)
        if message['status']!='complete' or hashlib.sha256(message['content'].encode()).hexdigest()!=meta.get('source_hash'):raise APIError('결정 출처가 변경됐습니다. 원문을 다시 읽으세요.',409)
        self.router.evidence.reference(evidence,ref['quote'],False)
        source=dict(chat_id=chat['id'],message_id=message['id'],message_index=index,role=message['role'],source_hash=meta['source_hash'])
        source=self.clock.annotate(source,self.clock.times({chat['id']}))
        return source,message,evidence
    def validate(self,run,changes):
        if not run['config'].get('use_knowledge',True) or not self.router.projects.get(run['project_id'])['config']['memory']:raise APIError('이 작업의 기억 사용이 꺼져 있습니다.',403)
        if not isinstance(changes,list) or not 1<=len(changes)<=16:raise APIError('결정 변경은 1~16개로 정리하세요.')
        checked=[]
        for change in changes:
            current_instruction=False
            if any(not isinstance(change.get(k),str) or not change[k].strip() or len(change[k])>limit for k,limit in [('topic',160),('change',1200)]):raise APIError('결정 주제와 변경 내용을 확인하세요.')
            before,before_msg,_=self.source(run,change['previous']);after,after_msg,_=self.source(run,change['latest'])
            if (before['chat_id'],before['message_id'])==(after['chat_id'],after['message_id']):raise APIError('서로 다른 원문 발언 두 개를 지정하세요.')
            if change['status']=='updated':
                if change['previous']['quote'].strip().casefold()==change['latest']['quote'].strip().casefold():raise APIError('동일한 발언의 반복은 결정 변경으로 표시할 수 없습니다.')
                if before['role']!='user' or after['role']!='user':raise APIError('모델 답변은 사용자 결정을 변경하는 근거가 될 수 없습니다.')
                quote=change['latest']['quote']
                compress_quotes(quote,after_msg['content'],[quote])
                start=after_msg['content'].index(quote)
                # A cited/code block is source material, not a fresh user decision.
                prefix=after_msg['content'][:start]
                line=after_msg['content'][prefix.rfind('\n')+1:start+len(quote)]
                if prefix.count('```')%2 or prefix.count('~~~')%2 or line.lstrip().startswith(('>','```','~~~')) or not decisive(quote):raise APIError('질문·가정·제안·인용문은 최신 확정 결정으로 처리할 수 없습니다. unresolved로 표시하세요.')
                current_instruction=after['chat_id']==run['chat_id'] and after['message_id']==run['config']['source_message_id']
                if not current_instruction and not self.clock.after(before,after):raise APIError('최신 결정의 선후 관계를 확인할 수 없습니다. 원문을 더 확인하거나 unresolved로 표시하세요.')
            elif change['status']!='unresolved':raise APIError('결정 상태를 확인하세요.')
            checked.append(dict(change,previous_source=before,latest_source=after,order_basis='current_instruction' if change['status']=='updated' and current_instruction else 'source_order' if change['status']=='updated' else 'unresolved'))
        return checked
    def finish(self,run,sections,changes):
        return self.router.evidence.finish(run,sections,decision_changes=self.validate(run,changes))
