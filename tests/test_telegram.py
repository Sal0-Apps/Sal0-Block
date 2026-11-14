import copy
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1]/'panel'))
from server import ConfigStore, Panel
from telegram_notifications import Notifications, MODES, EVENTS, DEFAULTS
from notification_preferences import normalize


class TelegramTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(); self.addCleanup(self.directory.cleanup)
        self.sent=[]
        self.service=Notifications(ConfigStore(self.directory.name), object(), sender=lambda token,chat,text:self.sent.append(text) or True)
        self.service.cursor={'since':0,'seen':[],'playing':{}}
        self.config={'telegram_token':'123:fake-token-123456','telegram_chat_id':'-1234',
                     'notification_policy':normalize(None,MODES,EVENTS,DEFAULTS)}
        self.devices=[{'screen_id':'private-screen-a','name':'TV <quarto>'},
                      {'screen_id':'private-screen-b','name':'Sala'}]

    def line(self,second,message,screen='private-screen-a',level='INFO'):
        return f'2026-11-14T17:00:{second:02d}.123456789Z 2026-11-14 17:00:00 - iSponsorBlockTV-{screen} - {level} - {message}'

    def test_start_contains_device_and_confirmed_count_and_is_not_repeated_on_seek(self):
        first=self.line(1,'Playing video abcdefghijk with 4 segments')
        self.service.consume(first,self.devices,self.config)
        self.service.consume(first,self.devices,self.config)
        self.service.consume(self.line(2,'Playing video abcdefghijk with 4 segments'),self.devices,self.config)
        self.assertEqual(len(self.sent),1)
        self.assertIn('TV &lt;quarto&gt;',self.sent[0]);self.assertIn('Trechos puláveis: 4',self.sent[0])
        self.assertIn('https://www.youtube.com/watch?v=abcdefghijk',self.sent[0])
        self.assertNotIn('private-screen',self.sent[0])
        self.service.consume(self.line(3,'Playing video abcdefghijk with 0 segments','private-screen-b'),self.devices,self.config)
        self.assertEqual(len(self.sent),2);self.assertIn('Sala',self.sent[-1])

    def test_preferences_and_plain_custom_template_are_enforced(self):
        self.config['notification_policy']['modes']['tv']['started']=False
        self.service.consume(self.line(1,'Playing video abcdefghijk with 3 segments'),self.devices,self.config)
        self.assertFalse(self.sent)
        policy=self.config['notification_policy'];policy['modes']['tv']['skipped']=True
        policy['templates']['tv']['skipped']='Minha TV: {dispositivo}\nRetomou em {posicao}\n{link}'
        self.service.consume(self.line(2,'Skipping segment: seeking to 83.12'),self.devices,self.config)
        self.assertEqual(len(self.sent),1);self.assertIn('Minha TV: TV &lt;quarto&gt;',self.sent[0])
        self.assertIn('00:01:23',self.sent[0])

    def test_prefetch_and_unidentified_device_do_not_invent_playback(self):
        for second,message in enumerate(['Getting segments for next video: abcdefghijk', 'Playing video abcdefghijk with 2 segments'],1):
            self.service.consume(self.line(second,message,'unknown-screen'),self.devices,self.config)
        self.assertFalse(self.sent)

    def test_progress_survives_restart_without_announcing_the_same_video(self):
        self.service.consume(self.line(1,'Playing video abcdefghijk with 2 segments'),self.devices,self.config)
        restored=Notifications(self.service.store,object(),sender=lambda token,chat,text:self.sent.append(text) or True)
        restored.consume(self.line(2,'Playing video abcdefghijk with 2 segments'),self.devices,self.config)
        self.assertEqual(len(self.sent),1)

    def test_saving_bot_and_templates_never_restarts_the_engine(self):
        class Docker:
            name='isponsorblocktv'
            def control(self,*args): raise AssertionError('Telegram must not control the engine')
        panel=Panel(self.directory.name,Docker());self.addCleanup(panel.engine.close)
        with patch.object(panel.notifications,'start_if_enabled'):
            saved=panel.action('/api/telegram',self.config)
            self.assertNotIn(self.config['telegram_token'],str(saved))
            self.assertIn('***',saved['telegram_token'])
            saved['notification_policy']['templates']['tv']['started']='{video}: {trechos} partes em {dispositivo}'
            panel.action('/api/telegram',saved)
        self.assertEqual(panel.notifications.config()['notification_policy']['templates']['tv']['started'],
                         '{video}: {trechos} partes em {dispositivo}')
