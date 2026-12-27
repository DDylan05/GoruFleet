"""Integration test with isolated, password-protected local PostgreSQL clusters."""
import os
from pathlib import Path
import secrets
import socket
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import psycopg
from psycopg.conninfo import make_conninfo
from scripts import neon_cutover as migration
from utils import live_operations, weather_storage


class SlotRules(unittest.TestCase):
    def test_recency_empty_and_tie(self):
        row={"status":"success","last_success_at":"2026-12-21T00:00:00+00:00"}
        later=dict(row,last_success_at="2026-12-22T00:00:00+00:00")
        self.assertEqual(migration.slot_choice(later,row,True),"copy")
        self.assertEqual(migration.slot_choice(row,later,True),"keep")
        self.assertEqual(migration.slot_choice(dict(later,status="empty"),row,True),"keep")
        self.assertEqual(migration.slot_choice(row,row,True),"conflict")


@unittest.skipUnless(os.getenv("GORUFLEET_TEST_PG_BIN"),"set GORUFLEET_TEST_PG_BIN to run three private local clusters")
class LocalMigration(unittest.TestCase):
    def setUp(self):
        self.folder=Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.bin=Path(os.environ["GORUFLEET_TEST_PG_BIN"])
        password=secrets.token_urlsafe()
        pwfile=self.folder/"pw"
        pwfile.write_text(password)
        self.urls={}
        for branch in ("source","production","backup"):
            data=self.folder/branch
            with socket.socket() as sock:
                sock.bind(("127.0.0.1",0))
                port=sock.getsockname()[1]
            self.command("initdb","-D",data,"-U","fixture","-A","scram-sha-256","--pwfile",pwfile,
                         "--no-locale","--encoding=UTF8")
            self.command("pg_ctl","-D",data,"-l",self.folder/(branch+".log"),"-o",
                         f"-p {port} -h 127.0.0.1 -c neon.branch_id={branch}","-w","start")
            self.addCleanup(self.command,"pg_ctl","-D",data,"-w","stop")
            url=make_conninfo(host="127.0.0.1",port=port,dbname="postgres",user="fixture",password=password)
            self.urls[branch]=url
            with psycopg.connect(url) as conn:
                conn.execute(live_operations.SCHEMA_SQL)
                conn.execute(weather_storage.WEATHER_SCHEMA_SQL)
                conn.execute("""INSERT INTO public.collection_slots VALUES
                    ('2026-12-20',0,'success','2026-12-20','2026-12-20',2,NULL)""")
                conn.execute("""INSERT INTO public.slot_events VALUES
                    ('2026-12-20',0,'2026-12-20',0,'A','rent',1)""")
                conn.execute("""INSERT INTO gorufleet_weather.collection_runs
                    (source,request,started_at,finished_at,status,received_rows,complete_rows,inserted_rows)
                    VALUES ('aws','{}',%s,%s,'success',1,1,1)""",
                    (("2026-12-21",)*2 if branch=="source" else ("2026-12-20",)*2))
                if branch=="source":
                    conn.execute("""INSERT INTO gorufleet_weather.forecasts
                        (nx,ny,issued_at,target_at,received_at,payload) VALUES
                        (57,127,'2026-12-20','2026-12-21','2026-12-20 01:00','{"temperature":2}'),
                        (57,127,'2026-12-20','2026-12-21','2026-12-20 02:00','{"temperature":3}')""")
                    conn.execute(migration.SCHEMA_SQL)
                    conn.execute("""INSERT INTO gorufleet_collection.runs(run_hour,status) VALUES ('2026-12-20','success')""")
                    conn.execute("""UPDATE public.collection_slots SET last_success_at='2026-12-21'""")
                    conn.execute("""UPDATE public.slot_events SET station_id='B', event_count=2""")
                else:
                    conn.execute("""INSERT INTO public.stock_snapshots VALUES ('2026-12-20','C',0)""")
        pwfile.unlink()

    def command(self,tool,*args):
        executable=self.bin/(tool+(".exe" if os.name=="nt" else ""))
        with (self.folder/"command.log").open("ab") as log:
            out=subprocess.run([executable,*map(str,args)],stdin=subprocess.DEVNULL,
                               stdout=log,stderr=subprocess.STDOUT,timeout=100)
        if out.returncode:
            self.fail((self.folder/"command.log").read_text(errors="replace")[-1200:])

    def test_apply_rollback_and_replay(self):
        src,dst=self.urls["source"],self.urls["production"]
        folder=self.folder/"initial"
        def compare(folder):
            return migration.compare(src,dst,test_id="source",production_id="production",directory=folder)
        def apply(token):
            return migration.apply(dst,folder,approval=token,backup_branch_url=self.urls["backup"],backup_branch_id="backup")
        report=compare(folder)
        migration.review_details(folder)
        with self.assertRaises(migration.ReviewError):
            apply("unapproved")
        original=migration.transfer
        def fail_after_write(*args):
            original(*args)
            raise ValueError("fixture rollback")
        with patch.object(migration,"transfer",fail_after_write), self.assertRaisesRegex(ValueError,"fixture rollback"):
            apply(report["approval"])
        with psycopg.connect(dst) as conn:
            self.assertIsNone(conn.execute("select to_regclass('gorufleet_collection.runs')").fetchone()[0])
            self.assertEqual(conn.execute("select station_id from public.slot_events").fetchone()[0],"A")
        apply(report["approval"])
        migration.verify(dst,folder)
        replay=compare(self.folder/"delta")
        self.assertFalse(any(a in ("copy","conflict") for _,a,_ in replay["actions"]))
        with psycopg.connect(dst) as conn:
            self.assertEqual(conn.execute("select count(distinct received_at) from gorufleet_weather.forecasts").fetchone()[0],2)
            self.assertEqual(conn.execute("select station_id,event_count from public.slot_events").fetchone(),("B",2))
            self.assertEqual(conn.execute("select bike_count from public.stock_snapshots").fetchone()[0],0)
            self.assertEqual(conn.execute("select count(*) from gorufleet_weather.collection_runs").fetchone()[0],2)
            self.assertEqual(conn.execute("""insert into gorufleet_collection.runs(run_hour,status)
                               values ('2026-12-21','success') returning run_id""").fetchone()[0],2)
        # The report and backup still match one another, but the live destination has moved.
        with self.assertRaisesRegex(migration.ReviewError,"비교 이후 변경"):
            apply(report["approval"])
        with psycopg.connect(src) as conn:
            conn.execute("insert into public.stock_snapshots values ('2026-12-20','C',5)")
            conn.execute("insert into gorufleet_collection.runs(run_hour,status) values ('2026-12-21','success')")
        conflict=compare(self.folder/"conflicts")
        self.assertIn(("public.stock_snapshots","conflict",1),conflict["actions"])
        self.assertIn((migration.RUNS,"conflict",1),conflict["actions"])
