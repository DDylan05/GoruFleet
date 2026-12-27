from pathlib import Path
import json
import socket
import unittest
from unittest.mock import patch

from streamlit.testing.v1 import AppTest


class PublicSnapshotTest(unittest.TestCase):
    def test_offline_navigation_and_snapshot(self):
        app_file = Path(__file__).resolve().parents[1]/"public_demo"/"app.py"
        path = app_file.with_name("snapshot.json")
        before = path.read_bytes()
        snapshot = json.loads(before)
        self.assertEqual(len(snapshot["hours"]),24)
        self.assertLess(len(before),1024*1024)
        ids = [row["대여소_ID"] for row in snapshot["stations"]]
        self.assertEqual(len(ids),len(set(ids)))
        connect = socket.socket.connect
        def local_only(sock, address):
            if isinstance(address,tuple) and address[0] not in ("localhost","127.0.0.1","::1"):
                raise AssertionError("outbound connection")
            return connect(sock,address)
        with patch.object(socket.socket,"connect",local_only):
            app = AppTest.from_file(str(app_file)).run()
            self.assertFalse(app.exception)
            self.assertIn(snapshot["day"],app.caption[0].value)
            app.selectbox[0].select(ids[-1]).run()
            self.assertFalse(app.exception)
            if snapshot["scenarios"]:
                app.radio[0].set_value(snapshot["scenarios"][-1]["단계"]).run()
                self.assertFalse(app.exception)
            self.assertFalse(app.button)
        self.assertEqual(before,path.read_bytes())
