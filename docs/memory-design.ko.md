# 기억 선정·압축·온톨로지 유지와 긴 채팅 보존

조사·소스 확인: 2026-12-04. 기준 구현: GPT Local 자체 실행기.
이번 변경은 기존 SQLite·Markdown·선택 모델을 유지한다. 외부 기억 서비스나 GPU 모델을 설치하지 않는다.
연구의 결과 수치를 이 앱의 정확도·속도 향상 수치로 사용하지 않는다.

## 1. 서로 다른 세 가지 압축

| 대상 | 목적 | 이 앱에서의 처리 |
| --- | --- | --- |
| 모델 내부 KV 텐서 | GPU 메모리·추론 연산 절감 | 현재 OpenAI API 요청 인터페이스는 텐서·attention score를 노출하지 않으므로 직접 적용 불가 |
| 모델 입력 문맥 | 필요한 사실을 제한된 입력 안에 배치 | 최근 대화와 실행 상태 요약, 질문 관련 기억, 원문 재검색 |
| 대화 원본 파일 | 저장 용량·조회 비용 절감 | 현재 원본 Markdown 유지. 아래의 분할·무손실 보관은 논의안이며 자동 적용하지 않음 |

KV에서 제외한 토큰이 중요하지 않다는 것과, 사용자 발언을 영구 삭제해도 된다는 것은 다른 판단이다.
H2O·SnapKV의 선택 원칙은 참고하되 attention을 측정한 것처럼 표현하거나 동일한 품질 보장을 주장하지 않는다.

## 2. 논문·공식 프로젝트와 적용 판단

| 연구·공식 소스 | 확인한 핵심 | 적용 |
| --- | --- | --- |
| [H2O, 2023](https://arxiv.org/abs/2306.14048), [공식 코드](https://github.com/FMInference/H2O) | 최근 토큰과 중요 토큰을 함께 유지 | 최근 문맥 + 중요한 기억이라는 배치 원칙에 응용. attention 기반 KV eviction 구현은 이식하지 않음 |
| [StreamingLLM, 2023](https://arxiv.org/abs/2309.17453), [공식 코드](https://github.com/mit-han-lab/streaming-llm) | attention sink와 최근 window로 스트리밍 안정성 확보. 처음 토큰의 높은 attention이 의미상 중요성과 같지는 않음 | 입력의 안정적인 핵심과 최근 문맥을 분리하는 참고. 첫 발언을 무조건 중요한 사실로 저장하지 않음 |
| [SnapKV, 2024](https://arxiv.org/abs/2404.14469), [공식 코드](https://github.com/FasterDecoding/SnapKV) | 관찰 window에서 중요한 과거 위치를 선택하고 최근 위치 유지 | 질문에 관련된 과거 기억을 우선 배치. 실제 attention 또는 KV cache 제어는 하지 않음 |
| [MemGPT, 2023](https://arxiv.org/abs/2310.08560), [Letta](https://github.com/letta-ai/letta) | 빠른 문맥과 장기 저장을 계층으로 관리 | 원문·영구 기억·작업 문맥을 구분하고 필요할 때 원문을 읽는 경로 |
| [Mem0, 2025](https://arxiv.org/abs/2504.19413), [공식 코드](https://github.com/mem0ai/mem0) | 중요한 정보를 추출·통합·검색하는 기억 계층 | 이미 있는 추출·중복 검사·갱신 흐름을 보강. 실제 저장 성공 후에만 저장 성공으로 처리 |
| [Zep, 2025](https://arxiv.org/abs/2501.13956), [Graphiti](https://github.com/getzep/graphiti) | 사실의 유효 시점과 시스템 기록 시점을 구분하는 시간 그래프 | 기억을 정리한 시각보다 원래 발언 순서를 우선. 오래된 발언으로 최신 정정을 덮지 않음 |
| [A-MEM, 2025](https://arxiv.org/abs/2502.12110), [공식 코드](https://github.com/agiresearch/A-mem) | 구조화한 개별 기억과 관련 기억의 연결·진화 | 한 사실당 안정적인 키, 기존 주제 ID 재사용, 근거·충돌·변경 이력. 자유로운 자동 재서술은 미적용 |
| [LightMem, 2025/ICLR 2026](https://arxiv.org/abs/2510.18866), [공식 코드](https://github.com/zjunlp/LightMem) | 필터·주제별 정리·비동기 통합을 분리 | 답변 이후 기존 백그라운드 작업 사용. 프로젝트별 배치와 기존 입력 처리표로 중복 유료 재호출 방지 |
| [LLMLingua-2, 2024](https://arxiv.org/abs/2403.12968), [공식 코드](https://github.com/microsoft/LLMLingua) | 원문에서 필요한 내용을 선택하는 추출식 prompt compression | 원문 문장 선택이라는 방향만 적용. 한국어 조건·부정 보호를 위해 문장 단위로 검증. 압축용 모델·가중치·CUDA 의존성은 도입하지 않음 |
| [RAPTOR, 2024](https://arxiv.org/abs/2401.18059), [공식 코드](https://github.com/parthsarthi03/raptor) | 원문 조각과 여러 추상화 수준의 요약을 함께 검색 | 아래 장기 채팅의 segment → episode → chat 요약 설계에 사용. 계층 요약 저장은 이번 패치 범위 밖 |
| [LongMemEval, 2024/ICLR 2025](https://arxiv.org/abs/2410.10813), [공식 코드](https://github.com/xiaowu0162/LongMemEval) | 추출, 여러 세션 연결, 시간, 지식 갱신, 모를 때 유보를 평가 | 회귀 검사의 분류 기준으로 사용. 공개 벤치마크 전체 성능은 아직 측정하지 않음 |
| [W3C PROV-O](https://www.w3.org/TR/prov-o/) | 유래·수정·책임 주체를 명시하는 provenance 모델 | 원문 채팅/메시지, 인용, 버전, 변경 사건 보존. RDF 직렬화·PROV-O 준수 구현을 주장하지 않음 |
| [W3C SHACL](https://www.w3.org/TR/shacl/) | 그래프의 타입·관계·값 제약 검증 | 기존 분류와 범위·출처·버전 제약을 Python/SQLite에서 검사. SHACL 엔진이나 OWL reasoner는 추가하지 않음 |

### 실제 읽은 구현 위치

프로젝트 전체를 실행·도입한 것이 아니라 관련 구현 경로를 직접 읽었다. 아래 버전과 파일이 조사 근거다.
코드 자체를 복제하거나 새로운 런타임 의존성으로 추가하지 않았다.

| 소스 | 확인 버전 | 파일과 확인 지점 |
| --- | --- | --- |
| SnapKV | commit `e216ddc84c5bd210378cbdbbba12ba02102aa640` | [snapkv_utils.py](https://github.com/FasterDecoding/SnapKV/blob/e216ddc84c5bd210378cbdbbba12ba02102aa640/snapkv/monkeypatch/snapkv_utils.py): `SnapKVCluster.update_kv`, attention pooling/top-k와 최근 window |
| Mem0 | commit `cae3d8cda89437863e047a311688d7f44cceef60` | [memory/main.py](https://github.com/mem0ai/mem0/blob/cae3d8cda89437863e047a311688d7f44cceef60/mem0/memory/main.py): `_add_to_vector_store`, 추출과 실제 저장 확인·history 기록의 분리. 최신 경로는 additive extraction을 사용하므로 논문의 초기 구현과 동일시하지 않음 |
| Graphiti | commit `736cc2a1bf96a375242c94d2642b5ecb1b1fe1e2` | [edges.py](https://github.com/getzep/graphiti/blob/736cc2a1bf96a375242c94d2642b5ecb1b1fe1e2/graphiti_core/edges.py): `valid_at`, `invalid_at`, `expired_at`; [edge_operations.py](https://github.com/getzep/graphiti/blob/736cc2a1bf96a375242c94d2642b5ecb1b1fe1e2/graphiti_core/utils/maintenance/edge_operations.py): 추출·중복·무효화 처리 |
| RAPTOR | commit `7da1d48a7e1d7dec61a63c9d9aae84e2dfaa5767` | [cluster_tree_builder.py](https://github.com/parthsarthi03/raptor/blob/7da1d48a7e1d7dec61a63c9d9aae84e2dfaa5767/raptor/cluster_tree_builder.py): `construct_tree`의 계층 구성 |
| A-MEM | 확인 파일 blob `594b2f94c2bbdccc439f8294aa797a1e22d9db56` | [memory_system.py](https://github.com/agiresearch/A-mem/blob/main/agentic_memory/memory_system.py): `MemoryNote`의 주제·관계·시간·evolution 속성, `AgenticMemorySystem`의 관련 기억 갱신 |
| LLMLingua | 확인 파일 blob `5a674f085f709a8411b3ce120af8bf676cda22ae` | [prompt_compressor.py](https://github.com/microsoft/LLMLingua/blob/main/llmlingua/prompt_compressor.py): 압축 모델을 별도로 로드하는 구조와 LLMLingua-2 초기화 |
| LightMem | 확인 README blob `d8ee15a351d2f765eab6311713f4f56918fee86e` | [README](https://github.com/zjunlp/LightMem): offline memory update와 평가 경로. README의 KV pre-computation TODO를 구현 완료 기능으로 취급하지 않음 |

## 3. 기존 로직에서 확인한 문제와 패치

1. **선정과 압축**: 기존 content는 한 덩어리의 직접 인용만 허용했다. 떨어져 있는 핵심 문장은 합칠 수 없었다.
   - `fragments`에 순서대로 선택한 원문 문장/행을 넣고 `\n[…]\n`으로 합친다.
   - 문장 중간 자르기, 순서 뒤집기, 원문에 없는 문장, 임의 재서술을 거부한다.
   - SQLite `memory_compressions`에 원문 인용 내 범위와 원문/압축 글자 수를 저장한다.
   - 원문 Markdown과 근거 인용은 남는다. content의 정보 밀도를 높이는 압축이며, 디스크 전체의 압축률을 의미하지 않는다.
2. **조건·부정 손실**: 원문의 일부만 인용하면 부정이나 예외가 빠질 수 있었다.
   - 빠진 주변 문장에 부정·조건 단서가 있으면 자동 확정 대신 후보로 저장한다.
   - 기존 확정 기억을 이런 후보로 직접 덮지 않는다. 의미 보존을 완전히 증명하는 장치는 아니므로 애매한 사례는 검토가 필요하다.
3. **질문과 무관한 고정 snapshot**: 중요도와 고정 개수만으로 문맥을 구성했다.
   - 기본 선호 일부 + 질문 관련도 + 중요도 + 주제 다양성으로 선별한다.
   - 근거 본문·hash 같은 중복 메타데이터를 작업 문맥에서 제외하고, 출처 ID로 다시 읽는다.
   - 각 사실을 통째로 넣어 12,000자 JSON 예산을 지킨다. 문자열을 중간에서 자르지 않는다.
4. **시간 역전**: 오래된 대화를 나중에 정리할 때 최신 정정을 덮을 수 있었다.
   - 같은 채팅은 메시지 순서, 다른 채팅은 해당 발언의 기존 실행 생성 시각을 비교한다.
   - 오래된 출처의 정정은 충돌 후보가 되며 직접 갱신 도구도 최신 사실 덮어쓰기를 거부한다.
   - 발언 시각을 알 수 없는 서로 다른 채팅의 완전한 시간 추론은 구현되지 않았다. 기록 시각으로 사실의 유효 시점을 꾸미지 않는다.
5. **온톨로지의 주제 분산·프로젝트 혼합**:
   - 한 사실당 안정적인 키와 기존 주제 이름/키 재사용을 추출 규칙에 명시한다.
   - 프로젝트별 추출 배치를 분리하고, 추출 모델에는 전체 공통 기억과 해당 프로젝트 기억만 보여준다.
   - 기존 동일 주제 ID를 재사용한다. 임의의 의미적 관계를 만들어내는 완전한 지식 그래프는 아니다.
6. **같은 채팅 원문 검색 누락**:
   - `search_chats`에 현재 채팅의 이전 메시지도 포함하고, 현재 질문·답변 자리표시는 제외한다.
   - 여러 이전 메시지와 메시지 위치를 반환해 `read_chat`으로 주변 원문을 읽을 수 있게 한다.
   - 공유 제외·기억 비활성·잊은 출처의 차단 정책은 유지한다.
7. **불필요한 반복 읽기**:
   - 한 snapshot의 출처 검사에서 같은 채팅 파일을 반복 읽지 않는다.
   - 현재 채팅 검색은 해당 Markdown만 읽는다. 변경되지 않은 입력의 유료 재추출은 하지 않는다.

기존 메모리는 새 정책으로 일괄 재작성하지 않는다. 원문·직접 편집·삭제 표식·버전·기존 모델/추론 수준을 유지한다.
새 데이터는 추가 테이블로 저장하므로 기존 memory row를 갈아엎는 마이그레이션이 필요하지 않다.

### 확인한 동작과 한계

- Windows에서 관련 단위·실행기·HTTP 회귀 검사 66개 통과 후, 원문 범위를 좁혀 부정을 숨기는 경우와 소수점/파일명 중간 잘림 검사 2개를 추가했다. 변경 영향 범위의 기억·문맥 검사 49개가 통과했다.
- 실제 Chromium에서 압축 기억 표시 → 원문 보기 → 전체 사용자 발언 표시를 임시 데이터로 확인했다. 이 검사는 API 호출을 하지 않는다.
- 기존 선택 `gpt-6.1-sol` / `xhigh`의 실제 추출 호출 1회: 합성 발언 153자 → 기억 본문 합계 89자, 활성 기억 4개. 언어 선호·프로젝트 포트 추출, 인용문 프로필 오인 방지, 원문 보존 검사 통과.
- 해당 API 사용량: 입력 900, 출력 1,048, 합계 1,948토큰. 이 작은 사례의 글자 감소를 일반적인 압축률이나 기억 정확도로 일반화하지 않는다.
- 논문의 전체 benchmark, 임베딩 기반 의미 검색, 완전한 시간 지식 그래프는 NOT RUN 또는 미구현이다. 현재 검색은 한국어 부분어·키워드·별칭·FTS 기반이며 다른 표현의 모든 의미를 찾는다고 보장하지 않는다.

## 4. 저장 한도 도달 시 처리: 제안, 미적용

현재 4,000개 메시지 또는 300만 자를 넘으면 저장을 거부한다.
입력 문맥 요약이나 gzip만으로 이 검사 조건이 바뀌지는 않는다. logical chat의 저장 형식과 reader를 함께 바꿔야 한다.
원본을 요약으로 덮어쓰면 정확한 인용과 검증, 기억의 source hash가 손상되므로 그 방식은 권하지 않는다.

### 제안하는 세 계층

| 계층 | 내용 | 손실·조회 |
| --- | --- | --- |
| 원본 보관 | 완료된 메시지 묶음을 Markdown segment로 나누고 gzip으로 보관 | 무손실. 메시지 ID와 원문 그대로, 필요할 때 해제 |
| 에피소드 요약·기억 | 결정, 조건, 변경, 남은 작업, 중요한 발언과 원문 위치 | 요약은 손실 가능. 인용과 원문으로 확인 가능한 보조 색인 |
| 작업 문맥 | 최근 대화 + 핵심/관련 기억 + 검색된 옛 원문 | 모델 입력 예산 안에서 선택. 과거 전체를 항상 보내지 않음 |

gzip은 저장 바이트를 줄이고, 에피소드 요약은 모델 입력을 줄인다. 두 결과를 같은 압축률로 보고하지 않는다.

### 구체적인 전환안

1. 현 한도의 90%인 **3,600개 또는 270만 자 이전**에 다음 segment를 준비한다. 경계값은 구현 시 실제 파일·본문 예산으로 확정한다.
2. 실행 중인 메시지·도구 호출 묶음을 자르지 않고 완료된 대화 단위로 segment를 닫는다.
3. 같은 채팅 ID와 기존 메시지 ID를 유지한다. manifest에 segment, 메시지 범위, 원문 크기, checksum을 기록한다.
4. gzip 원문을 새 경로에 먼저 쓰고 fsync → 읽기/파싱/정확한 본문 확인 후 manifest를 원자적으로 전환한다.
   동시 답변·메모리 작업은 채팅 revision CAS와 같은 잠금을 사용해야 한다. 실패하면 기존 원문과 manifest를 사용한다.
5. 화면은 최근 메시지를 우선 로드하고 위로 스크롤할 때 이전 segment를 읽는다. 저장·내보내기·검색·기억 출처 검증 모두 통합 reader를 사용한다.
6. 기존 `data/chats/*.md` 전체 순회가 archive 조각을 별도 채팅으로 오인하지 않도록 보관 경로를 분리한다.
7. 각 segment의 **원문**을 근거로 에피소드 요약을 만들고, 요약의 각 결정/사실에 원문 메시지 ID를 연결한다.
   상위 주제 요약은 leaf 인용 ID를 유지한다. 요약만 계속 다시 요약해 출처를 잃는 방식은 피한다.
8. 오래된 질문을 받으면 요약/기억 색인 → 해당 원문 segment → 필요한 메시지 순서로 읽는다.
9. 저장한 요약이 검증되지 않았어도 원본 대화 저장은 성공해야 한다. 원본을 요약 모델의 성공 여부에 종속시키지 않는다.
10. 기존 단일 Markdown을 읽는 호환 reader, 내보내기, 중간 실패 복구를 먼저 검증한 뒤 자동 전환을 켠다.

### 구현할 때의 완료 조건

- 작은 한도를 넣은 통합 검사에서 자동 분할 후에도 같은 채팅으로 계속 대화할 수 있어야 한다.
- 분할 전후 사용자·답변 본문, 코드의 줄바꿈, 메시지 ID가 같고 기존 기억의 출처 검증이 계속 통과해야 한다.
- 저장 도중 종료·동시 답변·요약 실패·디스크 쓰기 실패 후에도 기존 원문을 읽을 수 있어야 한다.
- 일반 질문, 정확한 과거 인용, 정정 이력 질문, 모르는 질문을 분리 평가해야 한다.
- context 토큰 절감, 원본 디스크 압축률, 검색 정확도, 지연을 따로 측정한다. 정확도 손실을 감춘 압축률은 보고하지 않는다.

이번 패치는 선정·추출식 압축·문맥 배치·원문 재검색을 보강한다.
위 자동 segment 보관과 계층 요약은 논의·후속 구현안이며 현재 채팅 한도를 자동 해제하지 않는다.
