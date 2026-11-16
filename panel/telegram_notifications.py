"""Opt-in notifications from official engine logs; never controls the engine."""
from datetime import datetime, timezone
import hashlib
import html
import json
from pathlib import Path
import re
import threading
import time
import urllib.request

import notification_preferences as preferences

MODES = [('tv', 'YouTube nas TVs')]
EVENTS = [('started','Início de um vídeo'), ('segments','Mudança nos trechos disponíveis'),
          ('skipped','Trecho pulado'), ('ads','Anúncio silenciado ou pulado'),
          ('connected','Dispositivo conectado'), ('error','Erros do motor')]
DEFAULTS = {'started': True, 'segments': False, 'skipped': False,
            'ads': False, 'connected': False, 'error': True}
TEXTS = {
    'started':'▶️ Sal0 Block\nDispositivo: {dispositivo}\nVídeo: {video}\nTrechos puláveis: {trechos}\n{link}',
    'segments':'🔎 Sal0 Block\n{dispositivo}\nTrechos puláveis: {trechos}\n{link}',
    'skipped':'⏭ Sal0 Block\n{dispositivo}\nTrecho pulado. Retomada em {posicao}.\n{link}',
    'ads':'🔇 Sal0 Block\n{dispositivo}\n{etapa}\n{link}',
    'connected':'📺 Sal0 Block\n{dispositivo} conectado à proteção.',
    'error':'⚠️ Sal0 Block\n{dispositivo}\n{erro}',
}


def atomic(path, value):
    import os
    import tempfile
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.telegram-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as out:
            json.dump(value, out, ensure_ascii=False)
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary): os.unlink(temporary)


def read(path):
    try:
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError): return {}


def send(token, chat, text):
    request = urllib.request.Request('https://api.telegram.org/bot'+token+'/sendMessage',
        data=json.dumps({'chat_id':chat,'text':text,'parse_mode':'HTML',
                         'link_preview_options':{'is_disabled':True}}).encode(),
        headers={'Content-Type':'application/json'}, method='POST')
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return response.status == 200 and bool(json.load(response).get('ok'))
    except Exception: return False


class Notifications:
    def __init__(self, store, docker, redact=lambda text:text, sender=send):
        self.store, self.docker, self.redact, self.sender = store, docker, redact, sender
        self.path = store.directory/'telegram.json'
        self.cursor_path = store.directory/'telegram-events.json'
        self.lock, self.stop_event = threading.RLock(), threading.Event()
        self.wake = threading.Event()
        self.thread = None
        self.last_delivery = None
        self.cursor = read(self.cursor_path) or {'since':time.time(),'seen':[],'playing':{}}
        self.start_if_enabled()

    def config(self):
        cfg = read(self.path)
        cfg['notification_policy'] = preferences.normalize(cfg.get('notification_policy'), MODES, EVENTS, DEFAULTS)
        return cfg

    def public(self):
        cfg = self.config()
        token = cfg.get('telegram_token', '')
        return {'telegram_token':token[:6]+'***'+token[-4:] if token else '',
                'telegram_chat_id':cfg.get('telegram_chat_id',''),
                'configured':bool(token and cfg.get('telegram_chat_id')),
                'notification_policy':cfg['notification_policy'],
                'notification_modes':MODES, 'notification_events':EVENTS,
                'notification_defaults':TEXTS,
                'notification_variables':['dispositivo','video','trechos','posicao','etapa','erro','link','mensagem'],
                'last_delivery':self.last_delivery}

    def save(self, body):
        with self.lock:
            old = self.config()
            token = str(body.get('telegram_token', old.get('telegram_token',''))).strip()
            if '***' in token:
                if token != self.public()['telegram_token']: raise ValueError('Informe o token completo do bot.')
                token = old.get('telegram_token','')
            chat = str(body.get('telegram_chat_id', old.get('telegram_chat_id',''))).strip().replace('−','-')
            if token and not re.fullmatch(r'[0-9]+:[A-Za-z0-9_-]{10,180}', token): raise ValueError('Token do BotFather inválido.')
            if chat and not re.fullmatch(r'-?[0-9]{1,30}|@[A-Za-z][A-Za-z0-9_]{4,}', chat): raise ValueError('Chat ID inválido.')
            if bool(token) != bool(chat): raise ValueError('Informe token e Chat ID juntos.')
            policy = preferences.normalize(body.get('notification_policy',old['notification_policy']), MODES, EVENTS, DEFAULTS)
            if (not old.get('telegram_token') and token) or (not old['notification_policy']['enabled'] and policy['enabled']):
                self.cursor = {'since':time.time(),'seen':[],'playing':{}}
                atomic(self.cursor_path, self.cursor)
            atomic(self.path, {'telegram_token':token,'telegram_chat_id':chat,'notification_policy':policy})
        self.wake.set()
        self.start_if_enabled()
        return self.public()

    def start_if_enabled(self):
        cfg = self.config()
        if not self.active(cfg): return
        with self.lock:
            if self.thread and self.thread.is_alive(): return
            self.stop_event.clear()
            self.thread = threading.Thread(target=self.loop, daemon=True, name='block-telegram')
            self.thread.start()

    def close(self):
        self.stop_event.set()
        self.wake.set()
        if self.thread and self.thread is not threading.current_thread(): self.thread.join(timeout=2)

    def loop(self):
        while not self.stop_event.is_set():
            self.wake.clear()
            if self.stop_event.is_set():
                break
            cfg = self.config()
            if not self.active(cfg):
                self.wake.wait()
                continue
            try: self.poll_once()
            except Exception: self.last_delivery = {'ok':False,'detail':'Aguardando os registros do motor oficial.','at':time.time()}
            self.wake.wait(5)

    @staticmethod
    def active(cfg):
        policy = cfg['notification_policy']
        return bool(cfg.get('telegram_token') and cfg.get('telegram_chat_id') and policy['enabled']
                    and any(any(flags.values()) for flags in policy['modes'].values()))

    def poll_once(self):
        cfg = self.config()
        if not self.active(cfg): return
        # Inspect only. Image ownership and start/stop remain with Docker/Watchtower.
        self.docker.inspect()
        settings, _ = self.store.snapshot()
        for line in self.docker.logs(since=max(0,int(self.cursor['since'])-1), tail=500):
            self.consume(line, settings['devices'], cfg)

    def consume(self, line, devices, cfg=None):
        cfg = cfg or self.config()
        stamp, _, body = line.partition(' ')
        try: when = datetime.fromisoformat(stamp.replace('Z','+00:00')).timestamp()
        except ValueError: return
        identity = hashlib.sha256(line.encode()).hexdigest()
        with self.lock:
            if when < self.cursor['since'] or identity in self.cursor.get('seen',[]): return
            self.cursor['since'] = max(when, self.cursor['since'])
            self.cursor['seen'] = (self.cursor.get('seen',[])+[identity])[-1000:]
            device = next((d for d in devices if 'iSponsorBlockTV-'+d['screen_id']+' - ' in body),None)
            parts = re.split(r' - (DEBUG|INFO|WARNING|ERROR|CRITICAL) - ', body, maxsplit=1)
            if len(parts) != 3: return
            level, message = parts[1:]
            values = {'dispositivo':device['name'] if device else 'Motor oficial', 'video':'',
                      'trechos':'', 'posicao':'', 'etapa':'', 'erro':'','link':''}
            event = None
            playing = self.cursor.setdefault('playing',{})
            previous = playing.get(device['screen_id'],{}) if device else {}
            match = re.fullmatch(r'Playing video ([A-Za-z0-9_-]{11}) with ([0-9]+) segments',message)
            if device and match:
                video, count = match[1], int(match[2])
                if previous.get('video') != video: event = 'started'
                elif previous.get('count') != count: event = 'segments'
                playing[device['screen_id']] = {'video':video,'count':count}
                values.update(video=video, trechos=count)
            elif device and message.startswith('Skipping segment: seeking to '):
                event = 'skipped'
                try:
                    seconds = max(0,int(float(message.rsplit(' ',1)[1])))
                    values['posicao'] = f'{seconds//3600:02d}:{seconds//60%60:02d}:{seconds%60:02d}'
                except ValueError: values['posicao'] = 'outro ponto do vídeo'
            elif device and message in {'Ad can be skipped, skipping','Ad has started, muting'}:
                event = 'ads'
                values['etapa'] = 'Anúncio pulado' if 'skipping' in message else 'Anúncio silenciado'
            elif device and message.startswith('Connected to device '): event = 'connected'
            elif level in {'ERROR','CRITICAL'}:
                event = 'error'; values['erro'] = self.redact(message)[:1000]
            latest = playing.get(device['screen_id'],{}) if device else {}
            values['video'] = values['video'] or latest.get('video','')
            values['trechos'] = values['trechos'] if values['trechos'] != '' else latest.get('count','')
            if values['video']: values['link'] = 'https://www.youtube.com/watch?v='+values['video']
            # Remember before transmission: a timeout must not repeat a message.
            atomic(self.cursor_path, self.cursor)
        if event and preferences.allowed(cfg['notification_policy'],'tv',event):
            template = cfg['notification_policy']['templates']['tv'][event] or TEXTS[event]
            self.deliver(preferences.render(template, values, html.escape(self.redact(message))), cfg)

    def deliver(self, text, cfg=None):
        cfg = cfg or self.config()
        ok = bool(cfg.get('telegram_token') and cfg.get('telegram_chat_id') and self.sender(
            cfg['telegram_token'], cfg['telegram_chat_id'], text))
        self.last_delivery = {'ok':ok,'at':time.time(),'detail':'Mensagem confirmada.' if ok else 'Envio não confirmado; confira o bot e o Chat ID.'}
        return {'ok':ok,'detail':self.last_delivery['detail']}
