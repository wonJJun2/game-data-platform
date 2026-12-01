# 오프라인 및 통합 테스트

기존 `.venv`에 개발 의존성이 설치된 상태에서 저장소 루트에서 실행한다.

```bash
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/bin/python -B -m pytest -q -m 'not integration' tests
```

단위 테스트는 LLM 저장 SQL, 처리 흐름, Outbox 등록, 패치 Sender와 명령어 권한을 PostgreSQL·LLM·Discord Mock으로 검증한다. 패치 Sender 단위 테스트의 `asyncio.to_thread`는 인라인으로 실행한다. API 단위 테스트의 `TestClient`는 실제 스레드에서 인메모리 ASGI 요청을 처리한다.

테스트 설정은 dotenv 로드를 막고 운영 Engine과 일반 psycopg 연결, Python 소켓 연결을 차단한다. PostgreSQL 통합 테스트는 `GDP_TEST_ALLOW_DB=1`과 `GDP_TEST_DATABASE_URL`을 모두 설정한 경우에만 전용 Fixture를 통해 연결한다. 운영 DB 환경변수에서 접속 정보를 가져오는 경로는 없다.

## 격리된 PostgreSQL 17 준비

운영 Compose와 별개인 로컬 인스턴스를 준비한다. 운영 데이터 디렉터리와 볼륨을 연결하지 않고, 운영 DB로 연결되는 포트 포워딩이나 터널이 없는지 확인한다. 아래 예시는 전용 컨테이너에 임시 저장소를 사용하고, 호스트의 루프백 주소에만 포트를 공개한다.

```bash
read -rs -p '임시 PostgreSQL 관리자 암호: ' POSTGRES_PASSWORD
printf '\n'
export POSTGRES_PASSWORD
docker run --name gdp-group-a-postgres-test --detach \
  --publish 127.0.0.1:55437:5432 \
  --tmpfs /var/lib/postgresql/data \
  --env POSTGRES_PASSWORD postgres:17
unset POSTGRES_PASSWORD
docker exec gdp-group-a-postgres-test pg_isready -U postgres
docker exec -it gdp-group-a-postgres-test psql -U postgres -d postgres
```

준비 상태가 확인되면 전용 역할과 데이터베이스를 만든다. `\password`는 별도의 테스트 전용 암호를 입력받는다.

```sql
CREATE ROLE gdp_test LOGIN;
\password gdp_test
CREATE DATABASE gdp_test_group_a OWNER gdp_test;
\q
```

테스트는 명시적인 루프백 주소와 포트, `gdp_test` 역할, 암호, `gdp_test_`로 시작하는 DB 이름을 요구한다. 실제 서버 버전, 접속한 DB 및 사용자, 역할의 관리자 권한을 확인한다. DB 이름 검사는 오접속을 줄이는 장치다. 인스턴스, 포트, 역할, 저장소 격리는 실행 전에 별도로 확인한다.

## 접속 정보 전달 및 실행

별도의 깨끗한 셸을 연다. 프로젝트의 운영 환경 파일을 불러오지 않는다.

```bash
env -i PATH="$PATH" bash --noprofile --norc
```

새 셸에서 `postgresql+psycopg://gdp_test:<URL 인코딩한 테스트 암호>@127.0.0.1:55437/gdp_test_group_a` 형식으로 입력한다. 터미널에 접속 정보를 표시하지 않는 프롬프트를 사용한다.

```bash
read -rs -p '테스트 DB URL: ' GDP_TEST_DATABASE_URL
printf '\n'
export GDP_TEST_DATABASE_URL
export GDP_TEST_ALLOW_DB=1 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1
.venv/bin/python -B -m pytest -q -m integration tests
```

- 동시성 테스트만 실행하려면 마지막 명령에 `-k late_llm_result`를 추가한다. 실제 작업 스레드에서 LLM 응답을 보류하는 동안 다른 연결로 원문과 처리 결과를 갱신한다.
- 채널 변경 후 PostgreSQL Outbox 재시도와 재선점을 확인하려면 `-k channel_change_releases_claim`을 추가한다. DB는 실제 Fixture와 독립 연결을 사용하고, Discord 응답과 발송은 Mock을 사용한다.
- 각 테스트는 무작위 이름의 스키마에서 ORM 13개를 `create_all()`로 초기화한다. ORM 세션과 psycopg 연결은 해당 스키마만 검색한다. 종료 시 Fixture가 자신이 만든 테이블과 스키마를 정리한다. 이 절차는 Alembic 빈 DB 초기화 검증과 별개다.

### Outbox 잠금 및 장애 복구

Group A의 PostgreSQL 17 테스트 컨테이너와 접속 정보를 그대로 사용한다. 위 테스트 셸에서 다음 명령으로 Group B를 선택할 수 있다.

```bash
.venv/bin/python -B -m pytest -q -m integration tests/test_outbox_integration.py
.venv/bin/python -B -m pytest -q tests/test_outbox_integration.py -k 'claim or waiting or reclaim'
.venv/bin/python -B -m pytest -q tests/test_outbox_integration.py -k 'process_death or exhaustion'
```

잠금 대기 테스트는 PostgreSQL의 잠금 목록과 차단한 백엔드 PID를 확인한 후 DB 시각이 만료점을 넘으면 잠금을 해제한다. 대기가 관측되지 않으면 테스트용 DB의 부하, 역할의 잠금 관측 가능 여부, 연결·문장 제한 시간을 확인한다. 대기 관측까지 성공한 후 결과 저장이 허용되면 Worker의 소유권 검사 실패다.

프로세스 종료 테스트는 Linux의 `fork`로 자신이 생성한 테스트 자식 프로세스만 종료한다. 자식이 선점 커밋 전, 커밋 후, 성공 기록 커밋 전 중 지정된 경계에 도달했다는 신호를 보낸 뒤 부모가 종료하고 독립 세션에서 복구를 확인한다. 커밋 직전 중단은 외부 테스트 트랜잭션과 savepoint로 제어한다. 만료 후 복구는 Fixture 행의 Lease를 앞당겨 확인한다.

테스트 전용 셸에서 접속 정보를 제거하고 셸을 닫는다.

```bash
unset GDP_TEST_DATABASE_URL GDP_TEST_ALLOW_DB
exit
```

호스트 셸에서 전용 컨테이너 이름을 확인한 뒤 임시 데이터가 더 필요 없으면 정리한다.

```bash
docker rm -f gdp-group-a-postgres-test
```

루트의 미추적 `verify_price_notification_*.py` 파일 6개는 위 테스트 명령에 포함되지 않는다. 일부 파일은 실행하거나 임포트할 때 PostgreSQL 작업을 수행한다.
