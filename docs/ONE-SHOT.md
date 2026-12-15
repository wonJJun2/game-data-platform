# 로컬 운영 안내

모든 명령은 Ubuntu(WSL)의 저장소 루트에서 실행합니다.

## 운영 대시보드

처음 열면 나오는 `비밀번호 정하기`에서 관리자 비밀번호(12자 이상)를 정하면 바로 구독을 관리할 수 있습니다. 이 화면은 비밀번호가 없을 때 이 PC에서만 열립니다. 터미널에서 정하거나 나중에 바꿀 때는 `set-password`를 씁니다. 해시만 저장소 밖 `~/.config/game-data-platform/dashboard-owner.json`에 저장됩니다.

```bash
bash scripts/dashboard.sh                # 대시보드 실행
bash scripts/dashboard.sh set-password   # 비밀번호 변경 (선택)
```

같은 PC에서 `http://localhost:8089/`를 엽니다. 종료는 Ctrl+C입니다.

- 비밀번호를 정하지 않으면 이 PC에서만 열리는 읽기 전용 화면입니다. 정한 뒤에는 보는 것도 로그인이 필요합니다.
- 로그인은 12시간 유지되고, 대시보드를 다시 시작하거나 비밀번호를 바꾸면 풀립니다. 5번 틀리면 최대 15분 막힙니다.
- 가격 구독은 목표가 변경과 취소, 패치 구독은 게임·채널 단위 취소를 할 수 있습니다. 봇의 `/가격설정`, `/가격해제`, `/패치해제`와 같은 규칙으로 같은 DB를 바꿉니다.
- 가격 구독을 취소하면 기존 봇 규칙대로 그 구독의 발송 기록도 함께 삭제됩니다. 패치 구독을 취소해도 발송 기록은 남습니다.
- DB가 꺼져 있으면 `logs/operations-roster.json`의 마지막 저장본과 시각만 보이고 변경할 수 없습니다. 저장본에는 ID 끝 6자리만 있습니다.

대시보드와 보관 도구는 `.env`의 `localhost:5432`가 아니라 Compose의 `db` 컨테이너에 직접 접속합니다. WSL에 같은 이름의 다른 PostgreSQL이 떠 있으면 `localhost:5432`가 그쪽으로 연결될 수 있기 때문입니다.

### 다른 기기에서 접속

공개 포트나 공유기 포트 포워딩 대신 [Tailscale Serve](https://tailscale.com/kb/1312/serve)로 본인 기기끼리만 연결합니다. 인터넷에 공개하는 Tailscale Funnel은 사용하지 않습니다.

1. 이 PC(Windows)와 휴대폰에 Tailscale을 설치하고 같은 계정으로 로그인합니다.
2. 소유자 비밀번호를 설정합니다. 비밀번호가 없으면 원격 주소는 거부됩니다.
3. Windows PowerShell에서 실행합니다. 출력되는 `https://<PC이름>.<tailnet>.ts.net` 주소를 확인합니다.

   ```powershell
   tailscale serve --bg 8089
   tailscale serve status
   ```

4. 그 호스트 이름을 허용해 대시보드를 실행합니다.

   ```bash
   DASHBOARD_REMOTE_HOST=<PC이름>.<tailnet>.ts.net bash scripts/dashboard.sh
   ```

5. 휴대폰에서 Tailscale을 켜고 위 `https://` 주소를 열어 로그인합니다.

원격 접속을 끄려면 PowerShell에서 `tailscale serve --https=443 off`를 실행합니다.

**PC가 꺼졌거나 절전 상태이거나, 대시보드·Docker·DB 중 하나라도 꺼져 있으면 원격에서 구독을 취소할 수 없습니다.** DB만 꺼져 있으면 마지막 저장본을 볼 수 있고, PC나 대시보드가 꺼져 있으면 화면도 열리지 않습니다. 봇이 켜져 있다면 Discord 명령어로 취소할 수 있습니다.

## 수동 수집

Docker Desktop이 켜진 상태에서 실행합니다.

```bash
bash scripts/collect-once.sh
```

- 수집과 발송을 한 번 실행하며, 대기 중인 알림이 있으면 실제 Discord로 보냅니다.
- Airflow 스케줄러나 기존 발송 Worker가 켜진 봇이 실행 중이면 시작하지 않습니다. 새 명령 전용 봇은 수집과 함께 실행할 수 있습니다.
- DB가 꺼져 있었다면 켰다가 다시 끄고, 켜져 있었다면 그대로 둡니다. 볼륨은 지우지 않습니다.
- 한국어 LLM 처리는 기본 6건까지입니다(`ONE_SHOT_PATCH_LLM_PROCESS_LIMIT`).
- 결과는 `logs/collect-once-*.log`에 남고 대시보드 하단에 표시됩니다. PC가 꺼져 있던 동안의 가격과, 수집원에서 이미 내려간 패치는 복구할 수 없습니다.

## 30일 보관 정책

| 대상 | 처리 |
| --- | --- |
| 패치 원문·번역·요약 | 저장 후 30일이 지나면 본문만 비움. 발송이 끝나지 않은 패치는 제외 |
| 수집 로그 (`collect-once-*.log`, `dag_id=*_collection`) | 30일이 지나면 삭제 |
| 가격 | 게임별 최신값 한 건만 저장하므로 정리 대상 없음 |
| 구독, 패치 ID·원본 키·제목·링크·해시, 발송 기록 | 유지 |
| 패치가 아닌 Steam 뉴스 | 이번 정책에 포함하지 않음 |

패치 행은 삭제하지 않습니다. 행을 지우면 발송 기록이 함께 삭제되고, 다시 수집될 때 새 ID가 붙어 재발송될 수 있습니다. 비운 패치는 `purged`로 표시되어 다시 수집돼도 본문이 채워지거나 발송되지 않습니다.

```bash
bash scripts/retention.sh           # 1. 대상 건수와 예상 용량만 출력
bash scripts/retention.sh backup    # 2. DB 전체와 대상 로그를 backups/에 백업하고 읽어서 검증
bash scripts/retention.sh apply --backup backups/<폴더> --confirm <계획ID>   # 3. 실제 삭제
```

3단계는 백업이 손상되었거나 백업 이후 대상이 하나라도 바뀌면 아무것도 지우지 않고 멈춥니다. 자동 실행은 없습니다. 수집이 도는 시간은 피하세요.

- 비운 공간은 PostgreSQL이 재사용하며 디스크 파일 크기가 바로 줄지는 않습니다.
- 백업에는 Discord ID와 지운 원문이 들어 있습니다. 확인이 끝나면 직접 삭제하세요.
- 되돌리려면 `logs.tar.gz`를 `logs/`에 풀고 `database.dump`를 별도 DB에 `pg_restore`로 복원해 필요한 행을 가져옵니다. 운영 DB에 통째로 덮어쓰면 백업 이후의 구독과 발송 기록이 사라집니다.


## 로그인 실행과 명령 전용 봇

새 소스가 올라간 뒤 명령 전용 Gateway는 `/패치구독`, `/패치해제`, `/가격설정`, `/가격해제`만 서버에 설치된 봇의 명령으로 등록합니다. 개인 설치·DM 명령은 지원하지 않습니다. 서버별 ID 추가는 필요 없습니다. 패치는 서버 관리 권한이 필요하며, 가격은 명령을 실행한 본인의 구독만 수정합니다. 알림이 필요한 작업은 Gateway가 아닌 일회성 수집기가 발송합니다.

다른 서버에 봇을 추가할 때는 Discord 앱의 서버 설치 링크를 사용합니다. 초대 직후에는 구독이 없습니다. 서버 관리자가 봇에 채널 보기와 메시지 보내기 권한이 있는 텍스트/공지 채널에서 `/패치구독`으로 게임을 직접 고르면 그 채널에 등록되고, 새로 수집된 패치부터 받습니다. 스레드에서는 구독을 시작할 수 없습니다. 이미 지정된 채널이 있는 서버에서 다른 채널로 구독을 요청하면 기존 채널을 안내하며 변경하지 않습니다. 구독 해제도 실행한 서버에만 반영됩니다. `DISCORD_GUILD_ID`는 과거 테스트 서버의 중복 명령을 제거할 때만 선택적으로 사용합니다.


이전 운영에서 전환할 때는 실행 중인 Airflow 작업과 알림 대기열을 확인하고 DB 백업을 먼저 준비하세요. 실행 중인 수집 작업을 중간에 끊지 마세요. 기존 DB가 `4a7ed118ec33`에 있을 때 시즌 알림 기록용 마이그레이션 `52f04613ae78`을 추가 적용한 후 새 이미지를 배포합니다. 빈 DB를 처음부터 만드는 절차가 아닙니다. 운영에는 반드시 Compose 안에서 `DB_HOST=db`가 적용되는 기존 DB 마이그레이션 절차를 사용하고, WSL의 `localhost:5432`에 있는 다른 PostgreSQL에 적용하지 마세요.

검증 후 전환하는 경우에만, 운영 변경은 아래 순서로 실행합니다. 이 작업 중에는 기존 Discord 명령 또는 수집이 잠시 중지됩니다.

```bash
docker compose build api discord-bot
docker compose stop airflow-scheduler discord-bot
docker compose run --rm --no-deps --entrypoint /app/.venv/bin/alembic api upgrade head
docker compose up -d --no-deps discord-bot
```

DB는 계속 켜 둡니다. 중간에 마이그레이션이 실패하면 새 봇을 올리지 않습니다. 성공한 뒤 서버에서 네 가지 명령이 표시되는지 확인하세요. 이 브랜치 구현 단계에서는 운영 컨테이너, DB, Discord 명령 등록을 변경하지 않았습니다.

```bash
bash scripts/collect-once.sh --keep-runtime # 완료 후 DB와 명령 전용 봇은 유지
bash scripts/collect-at-login.sh           # Docker가 준비된 후 위 명령을 한 번 실행
```

자동 실행을 원하면 Windows 작업 스케줄러에서 사용자 로그인 시 한 번 `powershell.exe -NoProfile -File <사용자 폴더에 복사한 windows-login.ps1>`를 호출하도록 지정할 수 있습니다. Docker Desktop은 사용자 로그인 때 자동으로 시작하도록 별도 설정해야 합니다. `scripts/windows-login.ps1`은 실행 코드일 뿐 예약 작업을 등록하거나 활성화하지 않습니다. 30회 안에 Docker가 준비되지 않으면 그 회차는 실패 처리됩니다.

큰 시즌 패치는 메인 카드 아래 스레드 한 곳에 구분된 역할·영웅 상세를 최대 8개 메시지로 보냅니다. 권한이 없으면 원문 링크가 있는 카드만 남습니다. 재시도에서는 기록된 메시지와 스레드를 재사용하며, 전송 여부를 검증할 수 없는 경우 중복을 막기 위해 재전송하지 않습니다.
