"""Reviewed, snapshot-based Neon migration. Only apply() writes to PostgreSQL."""
from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict
from utils.scheduled_collection import SCHEMA_SQL

SLOTS = "public.collection_slots"
EVENTS = "public.slot_events"
WEATHER_RUNS = "gorufleet_weather.collection_runs"
RUNS = "gorufleet_collection.runs"
KEYS = {SLOTS: ("source_date", "source_hour"),
        EVENTS: ("source_date", "source_hour", "event_date", "event_hour", "station_id", "event_type"),
        "public.stock_snapshots": ("observed_at", "station_id"),
        WEATHER_RUNS: ("run_id",),
        "gorufleet_weather.forecasts": ("nx", "ny", "issued_at", "target_at", "received_at"),
        "gorufleet_weather.observations": ("station_id", "observed_at", "received_at"), RUNS: ("run_id",)}
JOURNALS = (WEATHER_RUNS, RUNS)


class ReviewError(RuntimeError):
    pass


def packed(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


@contextmanager
def connection(url, expected, *, write=False):
    try:
        with psycopg.connect(url, connect_timeout=12) as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED" if write else
                         "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            conn.execute("SET LOCAL TIME ZONE 'UTC'")
            conn.execute("SET LOCAL search_path = pg_catalog")
            conn.execute("SET LOCAL lock_timeout = '12s'")
            branch, database = conn.execute("SELECT current_setting('neon.branch_id',true), current_database()").fetchone()
            if not branch or branch != expected:
                raise ReviewError("Neon 콘솔에서 지정한 브랜치 ID와 실제 연결 대상이 다릅니다.")
            yield conn, database
    except psycopg.Error as exc:
        # Database error details may include weather payloads or connection information.
        raise ReviewError(f"PostgreSQL 작업 실패 ({exc.sqlstate or type(exc).__name__}).") from None


def schema(conn, table):
    if not conn.execute("SELECT to_regclass(%s)", (table,)).fetchone()[0]:
        return None
    def rows(query):
        return conn.execute(query, (table,)).fetchall()
    columns = rows("""SELECT a.attname,format_type(a.atttypid,a.atttypmod),a.attnotnull,
                     a.attidentity::text,pg_get_expr(d.adbin,d.adrelid),a.attgenerated::text
                     FROM pg_attribute a LEFT JOIN pg_attrdef d ON d.adrelid=a.attrelid AND d.adnum=a.attnum
                     WHERE a.attrelid=%s::regclass AND a.attnum>0 AND NOT a.attisdropped ORDER BY a.attnum""")
    constraints = rows("""SELECT contype::text,pg_get_constraintdef(oid),convalidated
                           FROM pg_constraint WHERE conrelid=%s::regclass ORDER BY 1,2""")
    indexes = rows("""SELECT pg_get_indexdef(indexrelid),indisvalid FROM pg_index
                       WHERE indrelid=%s::regclass ORDER BY 1""")
    pk = rows("""SELECT a.attname FROM pg_index i CROSS JOIN LATERAL
                 unnest(i.indkey) WITH ORDINALITY k(n,pos)
                 JOIN pg_attribute a ON a.attrelid=i.indrelid AND a.attnum=k.n
                 WHERE i.indrelid=%s::regclass AND i.indisprimary ORDER BY k.pos""")
    if tuple(v[0] for v in pk) != KEYS[table]:
        raise ReviewError(f"{table} 기본키가 수집 모듈 정의와 다릅니다.")
    return dict(columns=columns, constraints=constraints, indexes=indexes)


def identity(row, fields):
    return packed([row[k] for k in fields])


def capture(conn, local, side):
    local.execute(f"DROP TABLE IF EXISTS {side}")
    local.execute(f"CREATE TABLE {side}(t TEXT,k TEXT,g TEXT,v TEXT,PRIMARY KEY(t,k)) WITHOUT ROWID")
    schemas = {}
    for table, keys in KEYS.items():
        schemas[table] = schema(conn, table)
        if schemas[table] is None:
            continue
        grouped = table in (SLOTS, EVENTS)
        key_sql = ",".join(keys)
        group_sql = "jsonb_build_array(source_date,source_hour)::text" if grouped else "''"
        with conn.cursor(name="migration_read") as cur:
            cur.execute(f"SELECT jsonb_build_array({key_sql})::text,{group_sql},to_jsonb(r)::text FROM {table} r")
            while batch := cur.fetchmany(4000):
                local.executemany(f"INSERT INTO {side} VALUES(?,?,?,?)", ((table,*row) for row in batch))
    local.execute(f"CREATE INDEX {side}_groups ON {side}(t,g)")
    return schemas


def digest(local, side, schemas):
    h = hashlib.sha256(packed(schemas).encode())
    for row in local.execute(f"SELECT t,k,v FROM {side} ORDER BY t,k"):
        h.update(packed(row).encode()+b"\n")
    return h.hexdigest()


def changes(local, table):
    return local.execute("""SELECT s.k,s.v,p.v FROM src s LEFT JOIN dst p ON p.t=s.t AND p.k=s.k
        WHERE s.t=? AND s.v IS NOT p.v
        UNION ALL SELECT p.k,NULL,p.v FROM dst p WHERE p.t=? AND NOT EXISTS
        (SELECT 1 FROM src s WHERE s.t=p.t AND s.k=p.k)""",(table,table))


def slot_choice(source, dest, events_changed):
    if source is None:
        return "keep"
    if dest is None:
        return "copy"
    if source["status"] != dest["status"]:
        return "copy" if source["status"] == "success" else "keep"
    a,b = (datetime.fromisoformat(r["last_success_at"]) for r in (source,dest))
    if a != b:
        return "copy" if a>b else "keep"
    return "conflict" if events_changed or source != dest else "same"


def plan(local):
    local.execute("CREATE TABLE decisions(t,k,action,new_id INTEGER)")
    local.execute("CREATE TABLE differences(t,k,kind)")
    def decision(t,k,action,new_id=None):
        local.execute("INSERT INTO decisions VALUES(?,?,?,?)",(t,k,action,new_id))
    changed_slots = set()
    for t in KEYS:
        for k,s,p in changes(local,t):
            kind = "production_only" if s is None else "test_only" if p is None else "different"
            local.execute("INSERT INTO differences VALUES(?,?,?)",(t,k,kind))
            if t == EVENTS:
                changed_slots.add(tuple(json.loads(k)[:2]))
            elif t not in (*JOURNALS,SLOTS):
                decision(t,k,"keep" if s is None else "copy" if p is None else "conflict")
    for side in ("src","dst"):
        excessive = local.execute(f"""SELECT e.g FROM {side} e JOIN {side} s ON s.t=? AND s.k=e.g
            WHERE e.t=? GROUP BY e.g HAVING sum(json_extract(e.v,'$.event_count')) >
            2 * json_extract(s.v,'$.raw_rows') LIMIT 1""",(SLOTS,EVENTS)).fetchone()
        if excessive:
            raise ReviewError(f"{side} 슬롯 이벤트 합계가 원본 행 수의 두 배를 초과합니다: {excessive[0]}")
        invalid = local.execute(f"""SELECT k FROM {side} e WHERE t=? AND NOT EXISTS
          (SELECT 1 FROM {side} s WHERE s.t=? AND s.k=e.g) LIMIT 1""",(EVENTS,SLOTS)).fetchone()
        if invalid:
            raise ReviewError(f"{side}에 부모 수집 기록이 없는 이벤트가 있습니다.")
    src_slots,dst_slots = [dict(local.execute(f"SELECT k,v FROM {side} WHERE t=?",(SLOTS,))) for side in ("src","dst")]
    for k in src_slots.keys() | dst_slots.keys():
        source,dest = [json.loads(d[k]) if k in d else None for d in (src_slots,dst_slots)]
        for side,r in (("src",source),("dst",dest)):
            if r is None:
                continue
            count = local.execute(f"SELECT count(*) FROM {side} WHERE t=? AND g=?",(EVENTS,k)).fetchone()[0]
            if not ((r["status"]=="success" and r["raw_rows"]>0) or
                    (r["status"]=="empty" and r["raw_rows"]==0 and count==0)):
                raise ReviewError(f"{side} 수집 상태와 집계 불일치 {k}")
        action = slot_choice(source,dest,tuple(json.loads(k)) in changed_slots)
        if action!="same":
            decision(SLOTS,k,action)
    for t in JOURNALS:
        # Branch-local identity values can collide. Match logical runs before allocating IDs.
        src,dst = [[json.loads(v) for v, in local.execute(f"SELECT v FROM {side} WHERE t=? ORDER BY k",(t,))]
                   for side in ("src","dst")]
        fields = ("run_hour","started_at") if t==RUNS else ("source","started_at","request")
        lookup = {identity(r,fields):r for r in dst}
        if len(lookup)!=len(dst) or len({identity(r,fields) for r in src})!=len(src):
            raise ReviewError(f"{t}의 논리 실행 키가 중복됩니다.")
        used = {r["run_id"] for r in dst}
        success_hours = {r["run_hour"] for r in dst if t==RUNS and r["status"]=="success"}
        next_id = max([r["run_id"] for r in src+dst],default=0)+1
        for r in src:
            k = str([r["run_id"]])
            old = lookup.get(identity(r,fields))
            if r["status"]=="running":
                decision(t,k,"defer")
            elif old:
                if dict(r,run_id=old["run_id"]) != old:
                    decision(t,k,"conflict")
                elif r["run_id"]!=old["run_id"]:
                    decision(t,k,"already_mapped",old["run_id"])
            elif t==RUNS and r["status"]=="success" and r["run_hour"] in success_hours:
                decision(t,k,"conflict")
            else:
                n = r["run_id"]
                if n in used:
                    n,next_id = next_id,next_id+1
                decision(t,k,"copy",n)
                used.add(n)
                if t==RUNS and r["status"]=="success":
                    success_hours.add(r["run_hour"])


def compare(test_url, production_url, *, test_id, production_id, directory):
    """Capture read-only snapshots in a NEW private directory. Return only nonsecret metadata."""
    if not test_id or not production_id or test_id==production_id:
        raise ReviewError("서로 다른 두 브랜치의 콘솔 ID가 필요합니다.")
    folder=Path(directory).resolve()
    folder.mkdir(parents=True,exist_ok=False)
    with closing(sqlite3.connect(folder/"review.sqlite")) as db:
        with connection(test_url,test_id) as (src,a), connection(production_url,production_id) as (dst,b):
            if a!=b:
                raise ReviewError("브랜치의 데이터베이스 이름이 다릅니다.")
            schemas=[capture(conn,db,side) for conn,side in ((src,"src"),(dst,"dst"))]
        schema_issues=[t for t in KEYS if schemas[0][t] is None or
                       (schemas[0][t]!=schemas[1][t] and not(t==RUNS and schemas[1][t] is None))]
        plan(db)
        db.commit()
        hashes=[digest(db,side,sc) for side,sc in zip(("src","dst"),schemas)]
        metadata=dict(test_id=test_id,production_id=production_id,database=a,schemas=schemas,
                      fingerprints=hashes,schema_issues=schema_issues)
        (folder/"review.json").write_text(json.dumps(metadata,indent=2),encoding="utf8")
        return summary(folder)


def summary(folder):
    folder=Path(folder)
    meta=json.loads((folder/"review.json").read_text())
    token=hashlib.sha256(packed(meta).encode()).hexdigest()
    with closing(sqlite3.connect(folder/"review.sqlite")) as db:
        return dict(approval=token,schema_issues=meta["schema_issues"],
                    keys=db.execute("SELECT t,kind,count(*) FROM differences GROUP BY t,kind").fetchall(),
                    actions=db.execute("SELECT t,action,count(*) FROM decisions GROUP BY t,action").fetchall())


def review_details(folder):
    """Export keys and actions only. Never display payloads, errors, or connection strings."""
    import csv
    folder=Path(folder)
    with closing(sqlite3.connect((folder/"review.sqlite").resolve().as_uri()+"?mode=ro",uri=True)) as db:
        query="""SELECT d.t,d.k,d.kind,COALESCE(a.action,slot.action,'keep'),a.new_id
                 FROM differences d LEFT JOIN decisions a ON a.t=d.t AND a.k=d.k
                 LEFT JOIN src s ON s.t=d.t AND s.k=d.k
                 LEFT JOIN dst p ON p.t=d.t AND p.k=d.k
                 LEFT JOIN decisions slot ON d.t='public.slot_events' AND slot.t='public.collection_slots'
                    AND slot.k=COALESCE(s.g,p.g)
                 ORDER BY d.t,d.k"""
        with (folder/"key_differences.csv").open("w",encoding="utf-8-sig",newline="") as f:
            writer=csv.writer(f)
            writer.writerow(["table","key","key_difference","decision_or_slot_decision","destination_run_id"])
            writer.writerows(db.execute(query))
        with (folder/"decisions.csv").open("w",encoding="utf-8-sig",newline="") as f:
            writer=csv.writer(f)
            writer.writerow(["table","key","action","destination_run_id"])
            writer.writerows(db.execute("SELECT * FROM decisions ORDER BY t,k"))
    return folder/"key_differences.csv",folder/"decisions.csv"


def backup(url, branch, directory):
    """Full custom-format dump, plus full archive decode. Record the same snapshot's fingerprint."""
    folder=Path(directory).resolve()
    archive=folder/"production.dump"
    if archive.exists():
        raise ReviewError("백업 파일이 이미 있습니다. 새 검토 디렉터리를 사용하세요.")
    try:
        params=conninfo_to_dict(url)
    except psycopg.Error:
        raise ReviewError("운영 Direct 연결 문자열 형식을 확인하세요.") from None
    if "-pooler." in params.get("host",""):
        raise ReviewError("pg_dump에는 운영 브랜치 Direct 연결을 사용하세요.")
    env=os.environ.copy()
    mapping={x.keyword.decode():x.envvar.decode() for x in psycopg.pq.Conninfo.get_defaults() if x.envvar}
    for k,v in params.items():
        if k not in mapping:
            raise ReviewError("지원되지 않는 libpq 백업 연결 옵션입니다.")
        env[mapping[k]]=v
    with connection(url,branch) as (conn,database), TemporaryDirectory(dir=folder) as tmp:
        snap=conn.execute("SELECT pg_export_snapshot()").fetchone()[0]
        with closing(sqlite3.connect(Path(tmp)/"before.sqlite")) as db:
            schema_before=capture(conn,db,"before")
            state=digest(db,"before",schema_before)
        meta=json.loads((folder/"review.json").read_text())
        if (branch,database,state)!=(meta["production_id"],meta["database"],meta["fingerprints"][1]):
            raise ReviewError("운영 상태가 검토 후 변경됐습니다. 다시 비교하세요.")
        dump=Path(tmp)/"backup.dump"
        for args in (["pg_dump","-Fc","--no-password","--snapshot",snap,"-f",str(dump)],
                     ["pg_restore","--file",os.devnull,str(dump)]):
            try:
                subprocess.run(args,env=env,check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            except (OSError,subprocess.CalledProcessError):
                raise ReviewError("PostgreSQL 백업 도구 실행 실패. 버전, Direct 연결, 권한 및 디스크 용량을 확인하세요.") from None
        dump.rename(archive)
        (folder/"backup.json").write_text(json.dumps(dict(state=state,sha256=file_hash(archive))))


def file_hash(path):
    with open(path,"rb") as f:
        return hashlib.file_digest(f,"sha256").hexdigest()


def transfer(conn, db, schemas):
    """Build the expected union independently in SQLite, then check every PostgreSQL row."""
    conn.execute("""CREATE TEMP TABLE incoming(t text, payload jsonb) ON COMMIT DROP""")
    db.execute("CREATE TABLE expected AS SELECT * FROM dst")
    db.execute("CREATE UNIQUE INDEX expected_pk ON expected(t,k)")
    db.execute("CREATE INDEX expected_group ON expected(t,g)")
    def stage(writer,t,k,g,v):
        writer.write_row((t,v))
        db.execute("INSERT OR REPLACE INTO expected VALUES(?,?,?,?)",(t,k,g,v))
    with conn.cursor() as cur, cur.copy("COPY pg_temp.incoming FROM STDIN") as writer:
        for t,k,allocated in db.execute("SELECT t,k,new_id FROM decisions WHERE action='copy'"):
            g,v=db.execute("SELECT g,v FROM src WHERE t=? AND k=?",(t,k)).fetchone()
            if t in JOURNALS:
                row=json.loads(v)
                if allocated!=row["run_id"]:
                    v=db.execute("SELECT json_set(?, '$.run_id', ?)",(v,allocated)).fetchone()[0]
                    k=str([allocated])
            stage(writer,t,k,g,v)
            if t==SLOTS:
                db.execute("DELETE FROM expected WHERE t=? AND g=?",(EVENTS,k))
                for ek,ev in db.execute("SELECT k,v FROM src WHERE t=? AND g=?",(EVENTS,k)):
                    stage(writer,EVENTS,ek,k,ev)
    # Parent and child replacement is one transaction. Drop only the approved slot's old children.
    conn.execute("""CREATE TEMP TABLE chosen ON COMMIT DROP AS SELECT r.source_date,r.source_hour
        FROM pg_temp.incoming i CROSS JOIN LATERAL jsonb_populate_record(NULL::public.collection_slots,i.payload) r
        WHERE i.t='public.collection_slots'""")
    conn.execute("""DELETE FROM public.slot_events e USING pg_temp.chosen c
        WHERE (e.source_date,e.source_hour)=(c.source_date,c.source_hour)""")
    for t in KEYS:
        names=[c[0] for c in schemas[t]["columns"]]
        cols=sql.SQL(",").join(map(sql.Identifier,names))
        override=sql.SQL("OVERRIDING SYSTEM VALUE") if t in JOURNALS else sql.SQL("")
        suffix=sql.SQL("")
        if t==SLOTS:
            assignments=sql.SQL(",").join(sql.SQL("{}=excluded.{}").format(sql.Identifier(c),sql.Identifier(c))
                                         for c in names if c not in KEYS[t])
            suffix=sql.SQL("ON CONFLICT(source_date,source_hour) DO UPDATE SET {}").format(assignments)
        table=sql.Identifier(*t.split("."))
        conn.execute(sql.SQL("""INSERT INTO {} ({}) {} SELECT r.* FROM
            (SELECT payload FROM pg_temp.incoming WHERE t=%s) i
            CROSS JOIN LATERAL jsonb_populate_record(NULL::{},i.payload) r {}""").format(
                table,cols,override,table,suffix),(t,))
        if t in JOURNALS:
            # RESTART is transactional. Preserve a sequence already ahead of the imported IDs.
            seq=conn.execute("SELECT pg_get_serial_sequence(%s,'run_id')",(t,)).fetchone()[0]
            if not seq:
                raise ReviewError(f"{t} IDENTITY 시퀀스를 찾을 수 없습니다.")
            seq_name=sql.Identifier(*seq.split("."))
            last,called=conn.execute(sql.SQL("SELECT last_value,is_called FROM {}").format(seq_name)).fetchone()
            maximum=conn.execute(sql.SQL("SELECT max(run_id) FROM {}").format(table)).fetchone()[0] or 0
            if maximum>=last+int(called):
                conn.execute(sql.SQL("ALTER SEQUENCE {} RESTART WITH {}").format(seq_name,sql.Literal(maximum+1)))
    actual=capture(conn,db,"actual")
    if packed(actual)!=packed(schemas):
        raise ReviewError("이전 후 테이블 구조 불일치")
    for side,other in (("actual","expected"),("expected","actual")):
        if db.execute(f"SELECT t,k FROM {side} EXCEPT SELECT t,k FROM {other} LIMIT 1").fetchone():
            raise ReviewError("이전 후 기본키 집합 불일치")
    for a,e in db.execute("""SELECT a.v,e.v FROM actual a JOIN expected e USING(t,k) WHERE a.v<>e.v"""):
        if json.loads(a,parse_float=Decimal)!=json.loads(e,parse_float=Decimal):
            raise ReviewError("이전 후 전체 행 검증 실패")
    return digest(db,"actual",actual)


def check_snapshot(url, branch_id, folder, *, side):
    """Read back all seven tables from a Neon backup branch or the paused test branch."""
    if side not in ("backup","test"):
        raise ValueError("side must be backup or test")
    folder=Path(folder)
    meta=json.loads((folder/"review.json").read_text())
    if side=="backup" and branch_id in (meta["production_id"],meta["test_id"]):
        raise ReviewError("별도 운영 백업 브랜치 ID가 필요합니다.")
    if side=="test" and branch_id!=meta["test_id"]:
        raise ReviewError("승인한 테스트 브랜치 ID가 필요합니다.")
    with TemporaryDirectory(dir=folder) as tmp, closing(sqlite3.connect(Path(tmp)/"check.sqlite")) as db:
        with connection(url,branch_id) as (conn,name):
            state=digest(db,"snapshot",capture(conn,db,"snapshot"))
        idx=1 if side=="backup" else 0
        if name!=meta["database"] or state!=meta["fingerprints"][idx]:
            raise ReviewError("브랜치의 스키마 또는 데이터가 검토한 스냅샷과 다릅니다.")
        return state


def apply(production_url, folder, *, approval, backup_branch_url=None, backup_branch_id=None):
    folder=Path(folder)
    meta=json.loads((folder/"review.json").read_text())
    if approval!=hashlib.sha256(packed(meta).encode()).hexdigest():
        raise ReviewError("승인한 비교 보고서 식별자가 필요합니다.")
    if backup_branch_url:
        check_snapshot(backup_branch_url,backup_branch_id,folder,side="backup")
    else:
        backup_info=json.loads((folder/"backup.json").read_text())
        if backup_info!={"state":meta["fingerprints"][1],"sha256":file_hash(folder/"production.dump")}:
            raise ReviewError("해당 운영 스냅샷의 백업 검증에 실패했습니다.")
    if meta["schema_issues"]:
        raise ReviewError("스키마 차이를 검토한 뒤 다시 비교하세요.")
    with TemporaryDirectory(dir=folder) as tmp, closing(sqlite3.connect(Path(tmp)/"apply.sqlite")) as db:
        with closing(sqlite3.connect((folder/"review.sqlite").resolve().as_uri()+"?mode=ro",uri=True)) as reviewed:
            reviewed.backup(db)
        for side,sc,sha in zip(("src","dst"),meta["schemas"],meta["fingerprints"]):
            if digest(db,side,sc)!=sha:
                raise ReviewError("비교 자료가 변경됐습니다.")
        db.execute("DROP TABLE decisions")
        db.execute("DROP TABLE differences")
        plan(db)
        if db.execute("SELECT 1 FROM decisions WHERE action='conflict' LIMIT 1").fetchone():
            raise ReviewError("미해결 충돌이 있어 중단했습니다.")
        with connection(production_url,meta["production_id"],write=True) as (conn,name):
            if name!=meta["database"]:
                raise ReviewError("승인된 데이터베이스와 다릅니다.")
            locked=conn.execute("SELECT pg_try_advisory_xact_lock(hashtextextended('gorufleet:hourly-collection',0))").fetchone()[0]
            if not locked:
                raise ReviewError("운영 수집이 실행 중입니다.")
            for t in KEYS:
                if meta["schemas"][1][t] is not None:
                    conn.execute(f"LOCK TABLE {t} IN SHARE ROW EXCLUSIVE MODE")
            current=capture(conn,db,"current")
            if digest(db,"current",current)!=meta["fingerprints"][1]:
                raise ReviewError("운영 데이터가 비교 이후 변경됐습니다. 새 비교와 승인이 필요합니다.")
            if current[RUNS] is None:
                conn.execute(SCHEMA_SQL)
                if packed(schema(conn,RUNS))!=packed(meta["schemas"][0][RUNS]):
                    raise ReviewError("새 실행 기록 테이블이 원본 정의와 다릅니다.")
            after=transfer(conn,db,meta["schemas"][0])
        receipt={"branch":meta["production_id"],"database":name,"fingerprint":after,"approval":approval}
        (folder/"committed.json").write_text(json.dumps(receipt))
        return receipt


def verify(production_url,folder):
    folder=Path(folder)
    receipt=json.loads((folder/"committed.json").read_text())
    with TemporaryDirectory(dir=folder) as tmp, closing(sqlite3.connect(Path(tmp)/"verify.sqlite")) as db:
        with connection(production_url,receipt["branch"]) as (conn,name):
            actual=capture(conn,db,"verified")
            if name!=receipt["database"] or digest(db,"verified",actual)!=receipt["fingerprint"]:
                raise ReviewError("커밋 후 데이터가 변경됐습니다. 새 차이 보고서로 확인하세요.")
        return db.execute("SELECT t,count(*) FROM verified GROUP BY t").fetchall()
