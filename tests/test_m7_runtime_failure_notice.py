"""Lease failure diagnostics disclose only whitelisted categories and stay closed."""
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from multisport_coach.host_runtime import HostRuntime, initialize_workspace
from multisport_coach.storage import Database, StorageError

class RuntimeFailureNoticeTests(unittest.TestCase):
    def test_failure_logs_once_without_exception_text_and_never_reacquires(self):
        for error,category in ((StorageError('busy',{'secret':'SYNTHETIC-SECRET'}),'storage_busy'),
                               (sqlite3.OperationalError('SQL SYNTHETIC-SECRET'),'database_error'),
                               (ValueError('URL SYNTHETIC-SECRET'),'runtime_error')):
            with self.subTest(category=category),tempfile.TemporaryDirectory() as root:
                db=Database(Path(root)/'database.sqlite');initialize_workspace(db)
                with HostRuntime(db) as runtime:
                    lease=runtime.lease
                    with self.assertLogs('multisport_coach.host_runtime',level='ERROR') as logs:
                        with patch.object(db,'transaction',side_effect=error):
                            with self.assertRaises(type(error)):runtime.renew()
                        runtime._mark_failed('lease_check',ValueError('SYNTHETIC-SECRET'))
                    self.assertEqual(len(logs.output),1)
                    self.assertIn('lease_renewal_'+category,logs.output[0])
                    self.assertNotIn('SYNTHETIC-SECRET',logs.output[0])
                    self.assertEqual(runtime.lease,lease)
                    with self.assertRaises(StorageError) as caught:runtime.query(lambda service:None)
                    self.assertEqual(caught.exception.code,'not_ready')
                    self.assertTrue(runtime._stop.is_set())

    def test_throwing_log_handler_cannot_prevent_fail_closed(self):
        with tempfile.TemporaryDirectory() as root:
            db=Database(Path(root)/'database.sqlite');initialize_workspace(db)
            with HostRuntime(db) as runtime:
                with patch('multisport_coach.host_runtime.logging.Logger.error',side_effect=ValueError('SYNTHETIC-SECRET')):
                    runtime._mark_failed('lease_check',StorageError('busy'))
                self.assertTrue(runtime._failed.is_set())
                self.assertTrue(runtime._stop.is_set())
                with self.assertRaises(StorageError):runtime.query(lambda service:None)

    def test_read_lease_check_failure_is_typed_and_closed(self):
        with tempfile.TemporaryDirectory() as root:
            db=Database(Path(root)/'database.sqlite');initialize_workspace(db)
            with HostRuntime(db) as runtime:
                with self.assertLogs('multisport_coach.host_runtime',level='ERROR') as logs:
                    with patch.object(db,'read',side_effect=sqlite3.OperationalError('SYNTHETIC-SECRET')):
                        with self.assertRaises(sqlite3.OperationalError):runtime.check_active()
                self.assertEqual(runtime.failure_code,'lease_check_database_error')
                self.assertNotIn('SYNTHETIC-SECRET',str(logs.output))

    def test_stale_lease_subtypes_are_allowlisted_without_owner_or_token(self):
        for sql,state in (("DELETE FROM workspace_owner", 'missing'),
                          ("UPDATE workspace_owner SET owner='SYNTHETIC-SECRET'", 'owner_changed'),
                          ("UPDATE workspace_owner SET token=token+1", 'token_changed'),
                          ("UPDATE workspace_owner SET expires_at=0", 'expired')):
            with self.subTest(state=state), tempfile.TemporaryDirectory() as root:
                db=Database(Path(root)/'database.sqlite');initialize_workspace(db)
                with HostRuntime(db) as runtime:
                    connection = sqlite3.connect(db.path)
                    try:
                        connection.execute(sql); connection.commit()
                    finally:
                        connection.close()
                    with self.assertLogs('multisport_coach.host_runtime',level='ERROR') as logs:
                        with self.assertRaises(StorageError): runtime.check_active()
                    self.assertEqual(runtime.failure_code, 'lease_check_storage_busy')
                    self.assertEqual(runtime.failure_reason, state)
                    self.assertNotIn('SYNTHETIC-SECRET', str(logs.output))
                    with self.assertRaises(StorageError): runtime.raise_if_failed()
