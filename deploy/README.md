# Linux 서버

Docker Engine과 Compose 플러그인이 설치된 x86_64/arm64 서버에서 실행합니다. Python·Node 22·Git·빌드 도구·Chromium은 이미지에 설치됩니다. 서버에는 이 앱 전용 계정을 권장합니다. 단일 사용자가 파일·명령 실행 권한을 가진 서비스입니다.

## Claude 연결과 사용량

설정에서 Anthropic API 키를 별도로 연결합니다. 서버가 Claude Models API의 모델을 조회하고, 새 채팅과 헤드리스 `model`에서 Claude 모델을 선택할 수 있습니다. Claude 웹 검색은 Anthropic 프로젝트에서 사용할 수 있어야 합니다. 사용량 영수증은 모델과 제공자별로 집계됩니다. 의미 검색과 AI·웹 검증에 OpenAI 키가 필요한 경우 별도로 연결합니다.

## GitHub 토큰

서버 설정 화면에서 fine-grained PAT를 연결합니다. GitHub.com HTTPS Git 도구와 REST 도구가 토큰을 사용합니다. 앱의 암호화 백엔드에 저장하고, URL·명령 인자·작업 폴더에 기록하지 않습니다. 기존 SSH 인증은 서버 서비스 계정에서 별도로 구성합니다. 프로젝트별 컨테이너 실행에는 앱 토큰을 주입하지 않습니다.

## 명령 격리와 작업 훅

기본 Compose 구성은 앱 컨테이너 내부의 로컬 실행을 사용합니다. 앱 컨테이너에 호스트 Docker 소켓을 마운트하지 마세요. 프로젝트별 컨테이너 실행은 별도의 Docker/Podman 접근을 구성한 네이티브 앱이나 접근 범위를 관리하는 전용 실행 환경에서 선택할 수 있습니다. 이미지를 미리 받아 두고 프로젝트 설정에서 이미지 및 인터넷 옵션을 지정합니다. 연결된 Git worktree는 로컬 프로젝트로 실행합니다.

헤드리스 API의 `worktree: true`와 선택적인 `branch`로 작업 브랜치를 만들 수 있습니다. 프로젝트와 플러그인의 훅은 해당 프로젝트 백엔드와 권한 정책을 사용하며, 출력은 실행 기록과 근거에서 확인할 수 있습니다.

## 플러그인

신뢰하는 플러그인을 서버의 기존 폴더 또는 Git 주소에서 설치하고 정보를 검토한 다음 활성화합니다. 전역과 프로젝트 범위를 선택할 수 있습니다. 플러그인 파일은 앱 데이터 폴더의 `plugins/<scope>/<name>`에 보존되고, MCP 인증 값은 암호화 백엔드에 저장됩니다. 플러그인과 서버의 실행 파일은 앱 서비스 계정에서 접근할 수 있어야 합니다.

## MCP 서버

앱이 실행 중인 환경의 MCP 실행 파일과 프로젝트 디렉터리를 기준으로 **MCP** 설정을 저장합니다. stdio 서버는 앱 서비스 계정으로 시작됩니다. 프로젝트의 명령 허용이 필요합니다. Streamable HTTP는 프로젝트 인터넷 허용과 HTTPS 또는 루프백 주소가 필요합니다. HTTP의 루프백은 앱이 실행 중인 네트워크 환경을 가리킵니다. 인증 값은 암호화된 앱 데이터 저장소에 저장됩니다. **연결 시험**으로 버전·도구·로그를 확인합니다. 프로젝트가 없어도 전역 서버를 설정하고 시험할 수 있습니다. `permission` 또는 `tool_permissions`로 실행 승인 방식을 선택합니다.

전역 MCP, 플러그인, 실행 기본값은 **설정**에서 관리합니다. 작업 공간에서는 현재 프로젝트 설정을 편집합니다. 프로젝트에서 직접 설정한 실행 값이 전역 기본값보다 우선합니다.

계획 모드에서 MCP 도구를 사용하려면 서버 설정의 **신뢰한 서버**를 켜야 합니다. 신뢰한 서버도 읽기 전용으로 표시한 도구만 제공하며, stdio 서버는 미리 연결해야 합니다. 기존 설정과 가져온 설정은 신뢰하지 않은 상태에서 시작합니다.

## 헤드리스 실행 API

`POST /api/auth/login`의 세션 쿠키로 `POST /api/runs/headless`를 인증합니다. 다른 변경 API와 동일하게 서버의 `Origin`과 `X-GPT-Request: 1` 헤더를 보냅니다. JSON은 `project`(서버의 프로젝트 ID 또는 폴더), `prompt`, 선택적인 `unattended`(기본 true), `model`, `plan`(기본 false)을 받습니다. `GET /api/runs/<id>` 또는 `/events`에서 진행을 보고 `GET /api/runs/<id>/result`에서 답변, 근거, 변경 파일, 체크포인트, 종료 상태를 읽습니다. 결과는 일반 프로젝트 채팅에도 표시됩니다. 관찰된 변경 파일 목록에는 셸 작업으로 변경된 파일도 포함될 수 있습니다.

권한·실행 설정에서 완료 검사 명령과 프로젝트 및 전역 권한 규칙을 관리합니다. 무인 실행에서 승인 필요 규칙은 즉시 거절됩니다. `python app.py run --server <origin> --project <id> --prompt "..." --json`은 비밀번호를 대화형으로 입력받습니다. 명령에 `--plan`을 추가하면 읽기 전용 계획을 작성합니다.

문맥 정리는 공급자가 보고한 입력 토큰을 기준으로 시작합니다. 긴 문맥에 별도 요금이 적용되는 모델에서는 API 문맥 한도와 요금 기준보다 16,000토큰 낮은 값 중 더 작은 한도를 사용합니다. 프로젝트 실행 설정에서 `context_chars`를 10000~800000 사이의 정수로 지정하면 더 작은 문자 한도를 적용할 수 있습니다. `null`로 설정하면 모델 기준을 사용합니다.

`python app.py run --server <origin> --checkpoint <run-id>`로 복원 diff를 확인합니다. 검토한 토큰을 `--restore-checkpoint <preview-token>`에 제공하면 기록된 파일 쓰기와 패치를 되돌립니다. API는 `GET /api/runs/<id>/checkpoint`로 미리보기를 반환하고, 같은 경로의 POST에서 `preview_token`을 받습니다. 이후 변경된 파일이 있으면 복원이 거절됩니다. 셸로 변경한 파일과 설치, 네트워크 요청, push는 복원 범위에서 제외됩니다.

알림 설정에서 브라우저 알림과 웹훅 이벤트를 선택할 수 있습니다. 웹훅은 공개 HTTPS 주소에 대화 제목, 상태, 링크를 보냅니다. 저장한 주소는 키와 같은 암호화 백엔드에서 관리됩니다.

## 저장소 검색과 작업 계획

`search_files`와 `glob_files`는 같은 프로젝트 읽기 권한으로 작동합니다. 이미지에 ripgrep이 없으면 Python으로 검색합니다. 루트와 하위 경로의 `AGENTS.md`, `CLAUDE.md` 적용 내역 및 `update_plan` 상태는 진행 카드와 실행 기록에서 확인할 수 있습니다.

## 설치와 첫 실행

~~~bash
git clone https://github.com/pixaxe0826/gptapikeyrice.git
cd gptapikeyrice
docker compose build
docker compose run --rm -it app --set-password
docker compose up -d
~~~

입력한 로그인 비밀번호는 해시로 저장됩니다. 브라우저에서 로그인 후 OpenAI API 키를 입력합니다. API 키를 명령·환경 변수·저장소에 넣지 마세요. 대화·설정·API 키·실행 기록은 app-data 볼륨에, 연결할 작업 공간은 workspaces 볼륨의 /workspace에 보존됩니다. 새 프로젝트도 기본 데이터 볼륨 안에 저장됩니다.

비밀번호는 앱 **설정 → 비밀번호 변경**에서 현재 비밀번호와 새 비밀번호를 입력해 변경합니다. 변경하면 모든 앱 로그인 세션이 종료되며 새 비밀번호로 다시 로그인합니다. 대화·모델 설정·API 키는 유지합니다. 비밀번호를 잊었다면 서버 계정으로 위 --set-password 명령을 다시 실행할 수 있으며, 이 경우에도 기존 앱 세션은 폐기됩니다.

새 비밀번호의 최소 길이는 기본 12자입니다. `GPT_LOCAL_MIN_PASSWORD_LENGTH` 환경 변수로 8~1024 사이의 정수를 지정할 수 있습니다. 상시 서비스의 실행 환경에 지정하고 재시작하세요. `--set-password`로 설정할 때도 같은 환경 변수를 지정하세요. Compose에서는 app 서비스의 환경 변수로 전달합니다. 설정 화면에는 현재 서버의 최소 길이가 표시되며 기존 비밀번호로 로그인할 수 있습니다.

기본 포트는 서버의 루프백에만 열립니다. PC에서 다음 터널을 유지하고 [http://127.0.0.1:3000](http://127.0.0.1:3000)에 접속합니다.

~~~bash
ssh -N -L 3000:127.0.0.1:3000 -L 3001:127.0.0.1:3001 user@server
~~~

## 도메인과 HTTPS

chat과 preview 두 도메인의 DNS A/AAAA 레코드를 서버로 연결하고 80/443 포트를 엽니다. 저장소 루트에 .env를 만들고 본인 도메인을 입력합니다(이 파일은 Git에서 제외).

~~~dotenv
CHAT_DOMAIN=chat.example.com
PUBLIC_ORIGIN=https://chat.example.com
PREVIEW_DOMAIN=preview.example.com
PREVIEW_ORIGIN=https://preview.example.com
~~~

~~~bash
docker compose --profile https up -d --build
~~~

Caddy가 HTTPS 인증서를 발급하고 스트리밍 응답을 프록시합니다. 애플리케이션 3000 포트를 인터넷에 직접 개방하지 마세요. 외부 수신은 비밀번호 설정 없이 시작하지 않으며, 외부 공개 URL은 HTTPS가 필요합니다. 세션은 HttpOnly·SameSite=Strict 쿠키로 관리하고 재시작하면 다시 로그인합니다. 프록시는 원래 Host와 Origin을 유지해야 합니다.

## 업데이트·로그·정지

진행 중인 작업을 마친 후 업데이트합니다. 볼륨은 삭제하지 않습니다.

~~~bash
git pull --ff-only
docker compose up -d --build
docker compose logs --tail=100 app
docker compose stop
~~~

HTTPS 구성은 업데이트 시에도 --profile https를 함께 사용합니다. docker compose down은 볼륨을 보존하지만 down -v는 사용자 데이터를 지우므로 사용하지 마세요. API 키·로그인 비밀번호를 포함한 /data 전체를 비공개로 백업하세요. 다른 OS의 암호화 키를 자동 이식하지 않으며 새 OS에서 API 키를 다시 입력합니다.

Linux 키는 AES-256-GCM으로 암호화하고 credentials 디렉터리는 700, 키·암호문 파일은 600으로 제한합니다. 마스터 키도 같은 비공개 볼륨에 있으므로 계정·root가 탈취되면 복호화할 수 있습니다. 디스크 유출 보호가 필요하면 호스트의 디스크 암호화를 함께 사용하세요. 대화·프로젝트 파일은 기존과 같이 일반 로컬 파일입니다.

## 네이티브 Linux 실행

Release의 Linux x64 tar.gz를 풀고 GPTLocal/GPTLocal을 실행합니다. 기본적으로 본인 계정의 브라우저를 열며 데이터는 ~/.local/share/gpt-local에 저장합니다. 헤드리스 서버에서는 다음처럼 실행합니다. Python 3.10+, Git, Node와 Chromium은 프로젝트 실행·브라우저 검사용 외부 도구로 별도 설치합니다.

~~~bash
./GPTLocal/GPTLocal --set-password
./GPTLocal/GPTLocal --no-browser --host 0.0.0.0 --port 3000 --public-origin https://chat.example.com
~~~

Docker 없이 소스 실행은 Python 3.10+에서 bash start.sh로 시작합니다. 첫 실행은 .venv를 만들고 requirements.txt를 설치합니다. Chromium이 없으면 .venv/bin/python -m playwright install --with-deps chromium을 실행하세요. 상시 서비스는 본인 서비스 매니저에서 위 명령을 실행하고 데이터 경로를 GPT_LOCAL_DATA_DIR로 고정합니다.

프로젝트 미리보기는 메인 앱과 분리된 origin의 3001 게이트웨이를 사용합니다. 기본 SSH 터널은 두 포트를 전달하며 HTTPS 구성은 preview 도메인을 사용합니다. 공개 미리보기는 추측하기 어려운 임시 URL을 가진 사람에게 열리므로 URL을 공유하면 해당 결과도 공유됩니다. 이 원격 모드에서는 프로젝트들이 하나의 preview origin을 사용하므로 브라우저 localStorage는 공유됩니다. 데스크톱의 프로젝트별 독립 origin은 유지합니다. 생성한 코드가 메인 앱의 쿠키·API를 읽지 못하도록 두 origin을 합치지 마세요. 서버 내부 Chromium은 계속 프로젝트별 독립 origin에서 DOM·스크린샷을 검사합니다.

Git 인증은 컨테이너/서비스 계정에 별도 설정합니다. 호스트의 SSH 키 전체나 Docker 소켓을 앱에 자동 공유하지 않습니다. 기존 프로젝트 연결이 필요하면 본인이 선택한 디렉터리만 추가 볼륨으로 /workspace/프로젝트에 연결하세요.

## Local editor integration via ACP

Set up the provider key and model in GPT Local, then exit the app so its data directory
is available to the editor process. Configure the editor's ACP command to launch
`python app.py acp --data-dir /path/to/gpt-local-data` from the checkout, using the same
Python environment that runs GPT Local. The data directory must belong to the local
OS user. ACP uses the selected model and credentials already stored there.

The stdio connection supports ACP v1 text prompts, tool updates, Plan updates, usage
and per-tool approval. Compatible clients can supply editor buffers and run foreground
commands where the project uses the local backend and allows internet access. GPT Local
keeps edits on its normal versioned file path so they produce checkpoints. Sandboxed
commands and project completion checks run through the configured backend.

This entry point serves a local editor process. A relay from another PC to odyssey
requires a separate transport and authentication design.

## Delegated headless runs

Use `python app.py run --project /path/to/project --prompt "Review this change" --subagents`.
The chat toggle and headless flag both start with delegation off. Worker profiles and the
1–4 per-parent concurrency limit are configurable globally and per project in Settings.
Workers inherit their parent's execution backend, Internet access and approval policy.
Include the entire private GPT Local data directory in a stopped-service backup so the
agent journal and undelivered results are saved together. A restart reports interrupted
workers and can deliver results that were already saved without replaying provider requests.

Run the disposable synthetic benchmark with the service Python and installed provider
credentials. For example, from the checkout: `PYTHONPATH=. python scripts/benchmark_workers.py
/path/to/gpt-local-data`. This makes paid requests through the configured provider.
The fixture repositories and trial data are removed when the process exits.

### Scoped writes

**하위 에이전트의 파일 쓰기 허용** is off by default. Enable it under worker
settings for a local Git project whose selected directory is the repository root
and whose policy permits commands. Its write workers can edit and commit files
within their assigned paths. The parent applies one committed change set at a time
and the project completion check still gates its answer. File changes become part
of the parent checkpoint so they can be restored. Paths changed since checkout
are reported together before any writes. Private worktrees and branches are removed
after integration or cancellation.

For the disposable Phase 2 comparison add `--cases write --skip-model-check` to the
synthetic benchmark command above.

## Workspace editor formatters

Install the updated `requirements.txt` in the service's Python environment when
upgrading a source deployment. It includes the pinned native Ruff for Python
formatting and linting. Native releases bundle the corresponding binary. With
project commands enabled, the host Ruff processes the editor buffer through stdin
even when the project uses a container or Linux sandbox. The editor can fall back
to a Ruff executable on the selected backend's PATH when the bundled one is absent.
ShellCheck is optional for shell diagnostics.

The first **정리** click on a Prettier-supported file loads the bundled browser
formatter. Review the diff, apply it to the buffer, and save when ready. The
existing Content Security Policy covers both editor bundles.
