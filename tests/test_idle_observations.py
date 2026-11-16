from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock,patch
sys.path.insert(0,str(Path(__file__).parents[1]/'panel'))
from server import ConfigStore
from external_engine import Engine
from telegram_notifications import Notifications

class IdleObservationsTests(unittest.TestCase):
    def test_open_tabs_share_reads_but_user_commands_invalidate_them(self):
        with tempfile.TemporaryDirectory() as folder:
            store=ConfigStore(folder);state={'Running':False}
            docker=Mock(name='docker');docker.name='official'
            docker.inspect.side_effect=lambda:{'State':dict(state),'Config':{'Image':'official'}}
            docker.logs.return_value=[]
            docker.control.side_effect=lambda action:state.update(Running=action!='stop')
            engine=Engine(store,docker)
            try:
                with patch('external_engine.time.monotonic',return_value=100):
                    self.assertFalse(engine.status()['running']);engine.status()
                    self.assertEqual(docker.inspect.call_count,1)
                    engine.set_enabled(True)
                    self.assertTrue(engine.status()['running'])
                    self.assertEqual(docker.logs.call_count,2)
            finally:engine.close()

    def test_no_selected_telegram_event_means_no_docker_poll(self):
        with tempfile.TemporaryDirectory() as folder:
            service=Notifications(ConfigStore(folder),Mock())
            cfg=service.config();cfg.update(telegram_token='123:fake-token-123456',telegram_chat_id='-1')
            for flags in cfg['notification_policy']['modes'].values():
                for event in flags:flags[event]=False
            service.config=lambda:cfg
            observed=[]
            def wait(timeout=None):observed.append(timeout);service.stop_event.set()
            service.wake.wait=wait
            service.loop()
            self.assertEqual(observed,[None]);service.docker.inspect.assert_not_called()

    def test_shutdown_during_reset_does_not_leave_observer_waiting(self):
        with tempfile.TemporaryDirectory() as folder:
            service=Notifications(ConfigStore(folder),Mock())
            service.wake.clear=service.stop_event.set
            service.wake.wait=Mock()
            service.loop()
            service.wake.wait.assert_not_called()
