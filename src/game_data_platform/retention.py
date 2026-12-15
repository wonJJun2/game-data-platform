"""30-day retention for patch texts and collection logs.

Rows are emptied, never deleted: outbox rows reference game_patches with ON
DELETE CASCADE, and a re-inserted patch would get a new id that passes every
subscription's start_after_patch_id and be sent again. An expired patch keeps
its id, source key, title, URL, content hash and delivery records, and is marked
with translation_status = summary_status = 'purged'. The storage upserts leave
marked patches alone, so collecting them again neither refills nor resends them.

Steps, each started explicitly: plan (default, read-only), backup, apply.
"""
import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tarfile

from . import compose_db

KEEP_DAYS = 30
KST = timezone(timedelta(hours=9))
LOGS = compose_db.PROJECT_ROOT / "logs"
BACKUPS = compose_db.PROJECT_ROOT / "backups"
TABLES = ("game_patches", "game_patch_processing", "steam_news",
          "overwatch_patch_notes", "pubg_patch_notes")

# Every target is expressed once and used by both the plan and the deletion.
# A patch with an unfinished delivery, or whose source changed recently, waits.
TARGETS = {
    "patch": """
        SELECT p.id, p.source_provider, p.source_key, p.game_id,
               p.id || ':' || coalesce(extract(epoch FROM max(r.updated_at))::text, '') AS mark,
               pg_column_size(p.content_text)
                 + coalesce(sum(pg_column_size(r.translated_content)), 0)
                 + coalesce(sum(pg_column_size(r.summary)), 0) AS bytes
        FROM game_patches p LEFT JOIN game_patch_processing r ON r.patch_id = p.id
        WHERE p.synced_at < {cutoff} AND p.content_text <> ''
          AND NOT EXISTS (SELECT 1 FROM discord_patch_notification_outbox o
                          WHERE o.patch_id = p.id AND o.status IN ('pending', 'retry', 'processing'))
          AND NOT EXISTS (SELECT 1 FROM overwatch_patch_notes n WHERE p.source_provider = 'blizzard'
                          AND n.source_patch_id = p.source_key AND n.collected_at >= {cutoff})
          AND NOT EXISTS (SELECT 1 FROM pubg_patch_notes n WHERE p.source_provider = 'pubg'
                          AND n.source_patch_id = p.source_key AND n.collected_at >= {cutoff})
        GROUP BY p.id""",
    "steam": """
        SELECT n.id, n.id::text AS mark, pg_column_size(n.contents) AS bytes
        FROM steam_news n JOIN steam_news_patch_detection d ON d.news_id = n.id AND d.is_patch
        WHERE n.collected_at < {cutoff} AND n.contents <> ''
          AND NOT EXISTS (SELECT 1 FROM game_patches p
                          WHERE p.source_provider = 'steam' AND p.source_key = n.steam_gid
                            AND p.content_text <> '' AND p.id NOT IN (SELECT id FROM target_patch))""",
    "overwatch": """
        SELECT n.id, n.id::text AS mark,
               pg_column_size(n.content_text) + pg_column_size(n.content_html) AS bytes
        FROM overwatch_patch_notes n JOIN game_patches p
          ON p.source_provider = 'blizzard' AND p.source_key = n.source_patch_id
        WHERE n.collected_at < {cutoff} AND n.content_text <> ''
          AND (p.content_text = '' OR p.id IN (SELECT id FROM target_patch))""",
    "pubg": """
        SELECT n.id, n.id::text AS mark,
               pg_column_size(n.content_text) + pg_column_size(n.content_html) AS bytes
        FROM pubg_patch_notes n JOIN game_patches p
          ON p.source_provider = 'pubg' AND p.source_key = n.source_patch_id
        WHERE n.collected_at < {cutoff} AND n.content_text <> ''
          AND (p.content_text = '' OR p.id IN (SELECT id FROM target_patch))""",
}
LABELS = {"patch": "통합 패치 (원문·번역·요약)", "steam": "Steam 패치 뉴스 원문",
          "overwatch": "Overwatch 공식 원문", "pubg": "PUBG 공식 원문"}
FINGERPRINT = "md5(coalesce(string_agg(mark, ',' ORDER BY id), ''))"


def _targets(cutoff: datetime) -> dict[str, str]:
    literal = f"timestamptz '{cutoff.isoformat()}'"
    return {name: sql.format(cutoff=literal) for name, sql in TARGETS.items()}


def default_cutoff(now=None) -> datetime:
    """KST midnight, so that the plan stays the same for the rest of the day."""
    today = (now or datetime.now(timezone.utc)).astimezone(KST)
    return today.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=KEEP_DAYS)


def expired_logs(cutoff: datetime) -> list[dict]:
    candidates = [*LOGS.glob("collect-once-*.log"), *LOGS.glob("dag_id=*_collection/**/*")]
    found = []
    for path in candidates:
        inside = [path, *list(path.parents)[:len(path.relative_to(LOGS).parts) - 1]]
        if any(part.is_symlink() for part in inside) or not path.is_file():
            continue
        stat = path.stat()
        if stat.st_mtime < cutoff.timestamp():
            found.append({"path": str(path.relative_to(LOGS)), "size": stat.st_size,
                          "mtime_ns": stat.st_mtime_ns})
    return sorted(found, key=lambda item: item["path"])


def make_plan(cutoff: datetime) -> dict:
    """Read-only. The id covers the exact rows and files that would be emptied."""
    targets = _targets(cutoff)
    queries = {
        name: (f"WITH target_patch AS ({targets['patch']}), picked AS ({sql}) "
               f"SELECT count(*) AS count, coalesce(sum(bytes), 0)::bigint AS bytes, "
               f"{FINGERPRINT} AS fingerprint FROM picked")
        for name, sql in targets.items()
    }
    tables = {name: rows[0] for name, rows in compose_db.read(**queries).items()}
    plan = {"cutoff": cutoff.isoformat(), "tables": tables, "logs": expired_logs(cutoff)}
    digest = hashlib.sha256(json.dumps(plan, sort_keys=True, default=str).encode()).hexdigest()
    return {**plan, "id": digest[:12]}


def describe(plan: dict) -> str:
    def size(value):
        return f"{int(value) / 1024:,.0f} KB"

    logs = sum(item["size"] for item in plan["logs"])
    total = logs + sum(int(row["bytes"]) for row in plan["tables"].values())
    lines = [f"보관 기준: {plan['cutoff']} 이전에 저장된 본문과 로그",
             *(f"  {LABELS[name]}: {row['count']}건, 약 {size(row['bytes'])}"
               for name, row in plan["tables"].items()),
             f"  수집 로그: {len(plan['logs'])}개, {size(logs)}",
             f"  합계: 약 {size(total)}",
             "유지: 구독, 패치 식별자·제목·링크·해시, 발송 기록, 최신 가격",
             f"계획 ID: {plan['id']}"]
    return "\n".join(lines)


def _in_db_container(tool: str, **options):
    command = [*compose_db.PSQL[:-1], tool]
    return subprocess.run(command, cwd=compose_db.PROJECT_ROOT, check=True, timeout=600, **options)


def dump_database(path: Path) -> None:
    with path.open("wb") as output:
        _in_db_container('exec pg_dump -Fc -U "$POSTGRES_USER" -d "$POSTGRES_DB"',
                         stdin=subprocess.DEVNULL, stdout=output)


def verify_dump(path: Path) -> None:
    """Read the whole archive back and check that the emptied tables are in it."""
    with path.open("rb") as archive:
        listing = _in_db_container("exec pg_restore --list", stdin=archive, capture_output=True).stdout
    missing = [table for table in TABLES if f" TABLE DATA public {table} ".encode() not in listing]
    if missing:
        raise SystemExit(f"백업에 테이블이 없습니다: {', '.join(missing)}")
    with path.open("rb") as archive:
        _in_db_container("exec pg_restore -f /dev/null", stdin=archive, stdout=subprocess.DEVNULL)


def _sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def make_backup(plan: dict) -> Path:
    folder = BACKUPS / f"retention-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{plan['id']}"
    folder.mkdir(parents=True, mode=0o700)
    dump, logs = folder / "database.dump", folder / "logs.tar.gz"
    dump_database(dump)
    verify_dump(dump)
    with tarfile.open(logs, "w:gz") as archive:
        for item in plan["logs"]:
            archive.add(LOGS / item["path"], arcname=item["path"], recursive=False)
    if make_plan(datetime.fromisoformat(plan["cutoff"]))["id"] != plan["id"]:
        raise SystemExit("백업하는 동안 대상이 바뀌었습니다. backup을 다시 실행하세요.")
    (folder / "manifest.json").write_text(json.dumps(
        {"plan": plan, "sha256": {path.name: _sha256(path) for path in (dump, logs)}},
        ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    return folder


def purge_script(plan: dict) -> str:
    """One transaction that empties exactly the planned rows or changes nothing."""
    targets = _targets(datetime.fromisoformat(plan["cutoff"]))
    create = "\n".join(
        f"CREATE TEMP TABLE target_{name} ON COMMIT DROP AS {sql};" for name, sql in targets.items())
    checks = "\n".join(
        f"IF (SELECT {FINGERPRINT} FROM target_{name}) <> '{plan['tables'][name]['fingerprint']}' "
        f"THEN RAISE EXCEPTION 'retention target changed: {name}'; END IF;" for name in targets)
    counts = ", ".join(f"'{name}', (SELECT count(*) FROM target_{name})" for name in targets)
    return f"""
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';
LOCK TABLE game_patches, game_patch_processing, steam_news, overwatch_patch_notes, pubg_patch_notes,
  discord_patch_notification_outbox IN SHARE ROW EXCLUSIVE MODE;
{create}
DO $$ BEGIN
{checks}
END $$;
-- A patch that was never processed still needs a hash and the 'purged' marker.
INSERT INTO game_patch_processing
  (patch_id, target_language, source_content_hash, translation_status, summary_status)
SELECT p.id, 'ko', encode(sha256(convert_to(p.content_text, 'UTF8')), 'hex'), 'purged', 'purged'
FROM game_patches p JOIN target_patch t ON t.id = p.id
ON CONFLICT (patch_id, target_language) DO NOTHING;
UPDATE game_patch_processing SET translation_status = 'purged', summary_status = 'purged',
  translated_content = NULL, summary = NULL, translation_error = NULL, summary_error = NULL,
  updated_at = now()
WHERE patch_id IN (SELECT id FROM target_patch);
UPDATE game_patches SET content_text = '' WHERE id IN (SELECT id FROM target_patch);
UPDATE steam_news SET contents = '' WHERE id IN (SELECT id FROM target_steam);
UPDATE overwatch_patch_notes SET content_text = '', content_html = ''
WHERE id IN (SELECT id FROM target_overwatch);
UPDATE pubg_patch_notes SET content_text = '', content_html = ''
WHERE id IN (SELECT id FROM target_pubg);
SELECT json_build_object({counts});
COMMIT;
"""


def apply(folder: Path, confirm: str) -> dict:
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    plan = manifest["plan"]
    if confirm != plan["id"]:
        raise SystemExit("계획 ID가 백업과 다릅니다. 아무것도 지우지 않았습니다.")
    for name in ("database.dump", "logs.tar.gz"):
        if _sha256(folder / name) != manifest["sha256"][name]:
            raise SystemExit(f"백업 파일이 손상되었습니다: {name}. 아무것도 지우지 않았습니다.")
    verify_dump(folder / "database.dump")
    if make_plan(datetime.fromisoformat(plan["cutoff"]))["id"] != plan["id"]:
        raise SystemExit("백업 이후 대상이 바뀌었습니다. 아무것도 지우지 않았습니다. backup부터 다시 하세요.")

    result = json.loads(compose_db.run_script(purge_script(plan), timeout=90))
    removed, kept = 0, []
    for item in plan["logs"]:
        path = LOGS / item["path"]
        try:
            if path.stat().st_mtime_ns != item["mtime_ns"]:
                raise OSError("changed")
            path.unlink()
            removed += 1
        except OSError:
            kept.append(item["path"])
    _remove_empty_folders()
    return {**result, "logs": removed, "logs_kept": kept}


def _remove_empty_folders():
    for dag in LOGS.glob("dag_id=*_collection"):
        for folder, _, _ in os.walk(dag, topdown=False):
            if Path(folder) != dag and not Path(folder).is_symlink():
                try:
                    Path(folder).rmdir()
                except OSError:
                    pass  # Not empty.


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="scripts/retention.sh", description=f"{KEEP_DAYS}일 보관 정책")
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("plan", help="대상 건수와 예상 용량만 출력 (기본값)")
    commands.add_parser("backup", help="DB와 대상 로그를 백업하고 검증")
    run = commands.add_parser("apply", help="검증된 백업의 대상만 실제로 비움")
    run.add_argument("--backup", type=Path, required=True)
    run.add_argument("--confirm", required=True, metavar="계획ID")
    args = parser.parse_args(argv)
    try:
        if args.command == "apply":
            print("완료:", json.dumps(apply(args.backup, args.confirm), ensure_ascii=False))
            return 0
        plan = make_plan(default_cutoff())
        print(describe(plan))
        if args.command == "backup":
            folder = make_backup(plan)
            print(f"\n백업 완료: {folder}\n실제로 비우려면:\n  bash scripts/retention.sh apply "
                  f"--backup {folder} --confirm {plan['id']}")
        else:
            print("\n미리보기입니다. 지운 것은 없습니다.")
    except (compose_db.DatabaseUnavailable, subprocess.SubprocessError) as exc:
        print(f"중단했습니다 ({type(exc).__name__}). DB 상태를 확인한 뒤 plan부터 다시 실행하세요.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
