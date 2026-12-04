"""Single-owner Telegram control plane and durable local configuration."""
import copy
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import operations
from filters import matches_topic
import json
import os
from pathlib import Path
import re
import sqlite3
import time
import uuid
from datetime import datetime, timezone

import requests
import bot
import assistant_api
import fedmonitor


class Store:
    def __init__(self, path, initial):
        self.path = str(path)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.execute('PRAGMA busy_timeout=5000')
        self.db.execute('CREATE TABLE IF NOT EXISTS control (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        self.db.execute('CREATE TABLE IF NOT EXISTS settings_audit (id INTEGER PRIMARY KEY, group_id TEXT, at REAL, actor INTEGER, key TEXT, before_json TEXT, after_json TEXT, undo_of TEXT)')
        self._actor=0
        self._group=None
        if self.get('config') is None:
            self.put('config', initial)

    def get(self, key):
        row = self.db.execute('SELECT value FROM control WHERE key=?', (key,)).fetchone()
        return json.loads(row[0]) if row else None

    @contextmanager
    def actor_scope(self,actor):
        previous=(self._actor,self._group)
        self._actor=actor
        self._group=self._group or uuid.uuid4().hex
        try:yield
        finally:self._actor,self._group=previous

    def put(self, key, value):
        old=self.get(key)
        if old==value:return
        with self.db:
            if key in operations.SETTINGS and self._group:
                self.db.execute('INSERT INTO settings_audit (group_id,at,actor,key,before_json,after_json) VALUES(?,?,?,?,?,?)',
                    (self._group,time.time(),self._actor,key,json.dumps(old),json.dumps(value)))
            self.db.execute('INSERT OR REPLACE INTO control VALUES (?, ?)', (key, json.dumps(value)))

    def config(self):
        config=copy.deepcopy(self.get('config'))
        for target in config['targets']:
            if target.get('all_categories'):
                target['categories']=list(config['categories'])
        return config


class TelegramError(ValueError):
    """Safe diagnostic: never includes request URLs, server text or credentials."""
    def __init__(self,message,code=None,not_modified=False):
        super().__init__(message)
        self.code,self.not_modified=code,not_modified


class Telegram:
    def __init__(self, token):
        self.token = token

    def __call__(self, method, **data):
        try:
            response = requests.post(f'https://api.telegram.org/bot{self.token}/{method}', json=data, timeout=40)
        except requests.exceptions.SSLError:
            raise TelegramError('Telegram TLS: ошибка сертификата. Проверьте дату ПК и настройки защищённого соединения.') from None
        except requests.exceptions.ProxyError:
            raise TelegramError('Telegram proxy: не удалось подключиться через прокси. Проверьте его адрес и доступность.') from None
        except requests.Timeout:
            raise TelegramError('Telegram timeout: сервер не ответил вовремя. Проверьте интернет и доступ к api.telegram.org.') from None
        except requests.ConnectionError:
            raise TelegramError('Telegram connection: соединение не установлено. Возможны блокировка, ошибка DNS или отсутствие интернета. Проверьте доступ к api.telegram.org; при блокировке нужен VPN для всего ПК или HTTPS-прокси.') from None
        except requests.RequestException:
            raise TelegramError('Telegram request: ошибка запроса. Проверьте настройки сети.') from None
        status = response.status_code
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if not isinstance(status, int):
            raise TelegramError('Telegram response: неизвестный ответ сервера.')
        if status >= 400 or (isinstance(payload, dict) and payload.get('ok') is False):
            api_code = payload.get('error_code') if isinstance(payload, dict) else None
            code = api_code if type(api_code) is int and 400 <= api_code <= 599 else status
            reasons = {
                400: 'Некорректные параметры запроса.',
                401: 'Токен бота не принят. Заново введите токен от BotFather.',
                403: 'Доступ запрещён: проверьте блокировку бота и его права в чате.',
                404: 'Адрес API не найден. Проверьте токен: без кавычек, пробелов и префикса bot.',
                409: 'Конфликт: остановите другой процесс бота и проверьте webhook.',
                429: 'Слишком много запросов. Подождите перед повторным запуском.',
            }
            raise TelegramError('Telegram ' + str(code) + ': ' + reasons.get(code, 'Сервис недоступен или запрос отклонён. Повторите позже.'),code=code,
                not_modified=code==400 and isinstance(payload,dict) and 'message is not modified' in str(payload.get('description','')).lower())
        if not isinstance(payload, dict) or payload.get('ok') is not True or 'result' not in payload:
            raise TelegramError('Telegram response: неожиданный формат ответа. Проверьте доступ к API и сетевые фильтры.')
        return payload['result']


def validate_target(api, raw, admin):
    if isinstance(raw, bool) or not re.fullmatch(r'-?[1-9][0-9]{0,15}', str(raw)):
        raise ValueError('Нужен числовой chat_id, без ссылок и @username.')
    chat_id = int(raw)
    if abs(chat_id) >= 2**52:
        raise ValueError('chat_id вне допустимого диапазона.')
    chat = api('getChat', chat_id=chat_id)
    if chat['id'] != chat_id:
        raise ValueError('chat_id не совпадает.')
    if chat['type'] == 'private':
        if chat_id <= 0:
            raise ValueError('Invalid private chat_id')
        # Private recipients must open/start the bot first; a typing action
        # verifies reachability without publishing a probe message.
        api('sendChatAction', chat_id=chat_id, action='typing')
    elif chat['type'] in ('group', 'supergroup', 'channel'):
        me = api('getMe')
        member = api('getChatMember', chat_id=chat_id, user_id=me['id'])
        # Require admin for groups too: avoids default/restricted permission ambiguity.
        if member['status'] not in ('administrator', 'creator'):
            raise ValueError('Сначала назначьте бота администратором группы или канала.')
        if chat['type'] == 'channel' and member['status'] != 'creator' and not member.get('can_post_messages'):
            raise ValueError('Боту нужно право публикации в канале.')
        owner = api('getChatMember', chat_id=chat_id, user_id=admin)
        if owner['status'] not in ('administrator', 'creator'):
            raise ValueError('Вы должны быть администратором получателя.')
    else:
        raise ValueError('Этот тип чата не поддерживается.')
    return {'chat_id': str(chat_id), 'title': chat.get('title', chat.get('first_name', str(chat_id))), 'categories': []}


def parse_schedule(text):
    values = sorted(set(v.strip() for v in re.split(r'[,;\n]', text) if v.strip()))
    if not values or len(values) > 12 or any(not re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]', v) for v in values):
        raise ValueError('Введите время в формате 08:00, 12:00 (до 12 запусков в сутки).')
    return values


def due_slot(now, last, schedule):
    local = now.astimezone(bot.MSK)
    passed = [local.date().isoformat() + ' ' + t for t in schedule if t <= local.strftime('%H:%M')]
    latest = max(passed) if passed else None
    return latest if latest and (last is None or latest > last) else None


def due(now, last):
    # Backward-compatible helper for the original single daily schedule.
    return due_slot(now, last + ' 08:00' if last else None, ['08:00']) is not None


def field_prompt(field):
    if field == 'title':
        return 'Введите название рубрики (до 100 символов). /cancel — отмена.'
    if field == 'queries':
        return ('Введите поисковые запросы через запятую. Каждый запрос — отдельный поиск в Google News. '
                'Пример: банкротство банков, отзыв лицензии банка. /cancel — отмена.')
    if field=='excluded_keywords':
        return 'Введите слова/фразы-исключения через запятую. Любое совпадение исключает публикацию. «нет» — очистить список. /cancel — отмена.'
    return ('Введите ключевые слова через запятую. Они фильтруют заголовки RSS и текст постов Telegram. Режим «любое/все» выбирается в карточке рубрики. '
            'Пример: банкрот, лиценз, АСВ. /cancel — отмена.')


class DeliveryRunner:
    """One worker serializes manual and scheduled sends using existing history."""
    def __init__(self, store, api, admin, worker, validator=None):
        self.store, self.api, self.admin, self.worker = store, api, admin, worker
        self.future = None
        self.job = None
        self.validator = validator or (lambda chat: validate_target(self.api, chat, self.admin))
        self.notify_admin = admin
        self.retry_at = 0
        if self.store.get('last_slot') is None and self.store.get('last_daily'):
            self.store.put('last_slot', self.store.get('last_daily') + ' 08:00')

    def notify(self, text):
        from access import authorized
        if not authorized(self.store.path,self.admin,self.notify_admin):
            return
        try:
            self.api('sendMessage', chat_id=self.notify_admin, text=text)
        except TelegramError:
            print('Could not send delivery status to administrator')

    def tick(self, now):
        if self.future is not None and self.future.done():
            kind, identity = self.job
            try:
                count = self.future.result()
            except (SystemExit, Exception):
                self.store.put('rss_status',{'state':'error','at':time.time()})
                print('Delivery incomplete; confirmed messages remain in history')
                if kind == 'manual':
                    self.notify('Срез выполнен не полностью. Проверьте права получателей и повторите: уже отправленные новости не повторятся.')
                else:
                    self.retry_at = time.monotonic() + 300
            else:
                self.store.put('rss_status',{'state':'ok','at':time.time(),'count':count})
                if kind == 'scheduled':
                    self.store.put('last_slot', identity)
                else:
                    self.notify('Срез завершён. Отправлено новостей: ' + str(count) if count else
                                'Новых неотправленных новостей для назначенных получателей не найдено.')
            if kind == 'manual' and self.store.get('manual_request') == identity:
                self.store.put('manual_request', None)
            self.future = None
        if self.future is not None:
            return
        request = self.store.get('manual_request')
        schedule = self.store.get('schedule')
        slot = due_slot(now, self.store.get('last_slot'), ['08:00'] if schedule is None else schedule)
        if request:
            actor=self.store.get('manual_actor') or self.admin
            from access import authorized
            if not authorized(self.store.path,self.admin,actor):
                self.store.put('manual_request',None)
                return
            self.notify_admin=actor
            self.job = ('manual', request)
        elif slot and time.monotonic() >= self.retry_at:
            self.job = ('scheduled', slot)
        else:
            return
        self.store.put('rss_status',{'state':'running','at':time.time()})
        self.future = self.worker.submit(bot.main, config=self.store.config(),
            target_validator=self.validator,diagnostics=lambda report:operations.record(self.store.path,'rss_feeds',report))


def buttons(rows):
    return {'inline_keyboard': [[{'text': label[:60], 'callback_data': data} for label, data in row] for row in rows]}


class Controller:
    def __init__(self, store, api, admin, ai_worker=None):
        self.store, self.api, self.admin = store, api, admin
        self.ai_worker = ai_worker
        self.ai_future = None
        self.ai_cancelled = False

    def remember_panel(self,message):
        mid=message.get('message_id')
        if type(mid) is int and mid>0:self.store.put('panel_message_id',mid)

    def say(self,text,rows=None,markup=None,new=False):
        keyboard=markup or buttons(rows or [[('🏠 Главное меню','menu')]])
        mid=self.store.get('panel_message_id')
        if not new and type(mid) is int and 'inline_keyboard' in keyboard:
            try:
                return self.api('editMessageText',chat_id=self.admin,message_id=mid,text=text,reply_markup=keyboard)
            except TelegramError as exc:
                if exc.not_modified:return
                if exc.code not in (400,404):raise
        result=self.api('sendMessage',chat_id=self.admin,text=text,reply_markup=keyboard)
        if not new:
            if 'inline_keyboard' not in keyboard:self.store.put('panel_message_id',None)
            elif isinstance(result,dict):self.remember_panel(result)
        return result

    def menu(self):
        config=self.store.config()
        self.say('🏠 Управление рассылкой\nРубрики: '+str(len(config['categories']))+' · Получатели: '+str(len(config['targets']))+
                 '\n\n1. Рубрики — темы и ключевые слова.\n2. Источники Telegram — каналы для этих рубрик.\n3. Получатели — кому какие рубрики отправлять.',
                 [[('📚 Рубрики', 'topics'), ('👥 Получатели', 'targets')],
                 [('📣 Источники Telegram','tg_menu'), ('🏢 ЕФРСБ','fed_menu')],
                 [('🕗 Расписание', 'schedule'), ('📰 Отправить новости сейчас', 'now')],
                 [('🔢 Лимит новостей', 'limit'), ('🤖 ИИ-помощник', 'ai')], [('📊 Состояние','status'),('🕘 История и копии','history')]] +
                 ([[('🔐 Доступ к боту', 'access_menu')]] if getattr(self,'owner',self.admin)==self.admin else []))

    def operations_ui(self,action):
        owner=getattr(self,'owner',self.admin)
        base=operations.root(self.store)
        if action.startswith('backup'):
            if self.admin!=owner:return self.say('Резервными копиями управляет только владелец.')
            if action=='backup_make':
                try:
                    last=base.get('backup_status') or {}
                    if time.time()-last.get('at',0)>=60 or not last.get('file'):
                        operations.backup(base)
                except Exception:
                    return self.say('Копия не создана. Проверьте свободное место и права каталога базы. Настройки не изменены.')
            last=base.get('backup_status') or {}
            return self.say('💾 Резервные копии базы\nПоследняя: '+operations.stamp(last.get('at'))+
                '\nФайл: '+last.get('file','ещё не создан')+
                '\n\nАвтоматически — раз в сутки. Хранятся 7 последних копий на сервере рядом с базой в папке backups. '+
                'Копируется база настроек, истории и отправок; токены и сессия Telegram находятся отдельно.',
                [[('Создать копию сейчас','backup_make')],[('← История','history')],[('🏠 Главное меню','menu')]])
        if action=='history' or action.startswith('history_page:'):
            page=max(0,int(action.split(':')[1])) if ':' in action else 0
            items=operations.history(base,page*8)
            rows=[]
            admins=base.get('access_admins') or {}
            for item in items:
                if self.admin!=owner and 'access_admins' in item['keys']:continue
                who='Владелец' if item['actor']==owner else admins.get(str(item['actor']),{}).get('name',str(item['actor']))
                label=operations.stamp(item['at'])+' · '+who+' · '+('Отмена' if item['undo_of'] else operations.SETTINGS[item['keys'][0]])
                rows.append([(label,'audit_open:'+item['group'])])
            nav=[]
            if page:nav.append(('← Новее','history_page:'+str(page-1)))
            if len(items)==8:nav.append(('Старее →','history_page:'+str(page+1)))
            if nav:rows.append(nav)
            if self.admin==owner:rows.append([('💾 Резервные копии','backup')])
            return self.say('🕘 История изменений\nКто и когда менял настройки. Нажмите действие для просмотра и отмены. '+
                'История ведётся с установки этого обновления.'+('\nПока нет доступных записей.' if not rows else ''),rows+[[('🏠 Главное меню','menu')]])
        if action.startswith(('audit_open:','audit_prepare:')):
            group=action.split(':',1)[1]
            rows=base.db.execute('SELECT key,before_json,after_json,actor,at,undo_of FROM settings_audit WHERE group_id=? ORDER BY id',(group,)).fetchall()
            if not rows:raise ValueError()
            if self.admin!=owner and any(r[0]=='access_admins' for r in rows):return self.say('Эта запись доступна только владельцу.')
            if action.startswith('audit_prepare:'):
                nonce=uuid.uuid4().hex[:12]
                self.store.put('session',{'step':'audit_undo','group':group,'nonce':nonce,'created':time.time()})
                return self.say('Отменить это действие целиком? Бот проверит, что новые изменения не будут перезаписаны. История отправок не откатывается.',
                    [[('Да, отменить действие','audit_apply:'+nonce),('Назад','audit_open:'+group)]])
            labels=list(dict.fromkeys(operations.SETTINGS[r[0]] for r in rows))
            summaries={}
            for key,before,after,_,_,_ in rows:
                if key not in summaries:summaries[key]=[before,after]
                else:summaries[key][1]=after
            details='\n'.join(operations.SETTINGS[key]+': '+operations.describe(key,*values) for key,values in summaries.items())
            keyboard=[] if any(r[5] for r in rows) else [[('↩️ Отменить действие','audit_prepare:'+group)]]
            return self.say('Изменение от '+operations.stamp(rows[0][4])+'\nАдминистратор: '+str(rows[0][3])+
                '\nРазделы: '+', '.join(labels)+'\n'+details+'\nОтмена затронет все настройки этого действия. Новые изменения защищены от перезаписи.',
                keyboard+[[('← История','history')]])
        if action.startswith('audit_apply:'):
            pending=self.store.get('session') or {}
            if pending.get('step')!='audit_undo' or pending.get('nonce')!=action.split(':')[1] or time.time()-pending.get('created',0)>600:
                return self.say('Подтверждение отмены устарело.')
            try:operations.undo(base,pending['group'],self.admin,owner)
            except ValueError as exc:return self.say(str(exc),[[('← История','history')]])
            self.store.put('session',None)
            return self.say('Действие отменено. История отправок и лимиты сохранены.',[[('← История','history')],[('🏠 Главное меню','menu')]])

    def show_targets(self,page=0):
        targets=self.store.config()['targets']
        page=max(0,min(page,max(0,(len(targets)-1)//8)))
        rows=[[('➕ Добавить получателя','target')],[('✅ Всем — все рубрики','targets_all')]]
        for target in targets[page*8:page*8+8]:
            label=target.get('title',target['chat_id'])+' · '+('все рубрики' if target.get('all_categories') else str(len(target['categories']))+' рубр.')
            rows.append([(label,'recipient_card:'+target['chat_id'])])
        nav=[]
        if page:nav.append(('← Назад','targets_page:'+str(page-1)))
        if (page+1)*8<len(targets):nav.append(('Далее →','targets_page:'+str(page+1)))
        if nav:rows.append(nav)
        return self.say('👥 Получатели рассылки: '+str(len(targets))+
            '\nЗдесь выбирают подписки на рубрики сразу для RSS и Telegram-каналов. ЕФРСБ настраивается отдельно.\nНажмите на имя: подписки или удаление.',rows+[[('🏠 Главное меню','menu')]])

    def show_target(self,chat):
        config=self.store.config()
        target=next(t for t in config['targets'] if t['chat_id']==chat)
        titles=', '.join(config['categories'][key].get('title',key) for key in target['categories'] if key in config['categories'])[:1200]
        return self.say('👤 '+target.get('title',chat)+'\nПодписки: '+('все текущие и будущие рубрики' if target.get('all_categories') else titles or 'нет подписок')+
            '\n\nУдаление из получателей отключает рассылки, но не отзывает доступ администратора.',
            [[('📚 Выбрать рубрики','recipient_topics:'+chat)],
             [('✅ Все рубрики','recipient_all:'+chat),('⬜ Снять все','recipient_none:'+chat)],
             [('🗑 Удалить из рассылок','deltarget:'+chat)],[('← Получатели','targets')]])

    def show_target_topics(self,chat):
        config=self.store.config();target=next(t for t in config['targets'] if t['chat_id']==chat)
        rows=[[('✅ Все рубрики','recipient_all:'+chat),('⬜ Снять все','recipient_none:'+chat)]]
        for key,topic in config['categories'].items():
            rows.append([(('✅ ' if key in target['categories'] else '⬜ ')+topic.get('title',key),'toggle:'+key+':'+chat+':recipient')])
        return self.say('📚 Подписки: '+target.get('title',chat)+'\nНажимайте рубрики для включения или отключения.',rows+[[('Готово → к получателю','recipient_card:'+chat)]])

    def show_assign(self,key,page=0):
        config=self.store.config();targets=config['targets']
        page=max(0,min(page,max(0,(len(targets)-1)//8)))
        rows=[[('✅ Выбрать всех','topic_all:'+key),('⬜ Снять всех','topic_none:'+key)]]
        for target in targets[page*8:page*8+8]:
            rows.append([(('✅ ' if key in target['categories'] else '⬜ ')+target.get('title',target['chat_id']),
                'toggle:'+key+':'+target['chat_id']+':'+str(page))])
        nav=[]
        if page:nav.append(('← Назад','assign:'+key+':'+str(page-1)))
        if (page+1)*8<len(targets):nav.append(('Далее →','assign:'+key+':'+str(page+1)))
        if nav:rows.append(nav)
        return self.say('👥 Получатели рубрики «'+config['categories'][key].get('title',key)+'»\nНажмите имя, чтобы переключить подписку.',
            rows+[[('➕ Добавить получателя','target')],[('Готово → к рубрике','topic:'+key)]])

    def start_ai(self, text, web=False):
        if not os.environ.get('OPENROUTER_API_KEY') or not os.environ.get('OPENROUTER_MODEL') or self.ai_worker is None:
            return self.say('Для ИИ нужны OPENROUTER_API_KEY и OPENROUTER_MODEL в защищённых настройках сервера. Ключ в Telegram не отправляйте.')
        if self.ai_future is not None:
            return self.say('ИИ ещё отвечает на предыдущий запрос. Подождите или /cancel — отмена результата.')
        if not 1 <= len(text) <= 3000:
            return self.say('Отправьте запрос длиной до 3000 символов.')
        if web and os.environ.get('OPENROUTER_WEB_SEARCH')!='1':
            return self.say('Веб-поиск выключен. Он оплачивается отдельно в OpenRouter, даже с бесплатной моделью. Владелец может включить OPENROUTER_WEB_SEARCH=1 на сервере.')
        day = datetime.now(bot.MSK).date().isoformat()
        usage = self.store.get('ai_usage') or {}
        count = usage.get('count', 0) if usage.get('day') == day else 0
        if count >= 30:
            return self.say('Достигнут лимит 30 запросов ИИ за день по МСК.')
        web_usage=self.store.get('web_usage') or {}
        web_count=web_usage.get('count',0) if web_usage.get('day')==day else 0
        if web and web_count>=5:
            return self.say('Достигнут общий лимит 5 веб-поисков за день по МСК.')
        clean = assistant_api.redact(text)
        if clean != text:
            return self.say('В сообщении обнаружен секрет. Запрос не отправлен. Удалите токены и повторите.')
        self.ai_context = {'categories':{}} if web else assistant_api.context(self.store.config(), self.store.get('schedule'), clean)
        self.ai_text = clean
        self.ai_cancelled = False
        self.store.put('ai_draft', None)
        self.store.put('ai_usage', {'day': day, 'count': count + 1})
        if web:
            self.store.put('web_usage',{'day':day,'count':web_count+1})
            self.ai_future=self.ai_worker.submit(assistant_api.ask,clean,self.ai_context,[],web=True)
        else:
            self.ai_future = self.ai_worker.submit(assistant_api.ask, clean, self.ai_context, self.store.get('ai_history') or [])
        if web:
            return self.say('Ищу в интернете через платный поиск OpenRouter: до 3 результатов. Запрос учтён в общем лимите 5 поисков в день. История диалога и настройки бота не передаются в поисковый запрос. /cancel — отменить показ ответа.')
        self.say('ИИ готовит ответ. Запрос, краткая история и настройки рубрик передаются OpenRouter; для вопросов по коду — также исходники бота без файлов секретов. /cancel — отмена результата.')

    def tick_ai(self):
        if self.ai_future is None or not self.ai_future.done():
            return
        future, self.ai_future = self.ai_future, None
        if self.ai_cancelled:
            return
        try:
            result = assistant_api.validate_proposal(future.result(), self.ai_context)
        except assistant_api.AssistantError as exc:
            return self.say(str(exc),new=True)
        except (ValueError, Exception):
            return self.say('ИИ не смог ответить. Проверьте ключ, баланс и поддержку JSON Schema выбранной моделью OpenRouter. Настройки не изменены.',new=True)
        history = (self.store.get('ai_history') or []) + [
            {'role': 'user', 'content': self.ai_text},
            {'role': 'assistant', 'content': assistant_api.redact(result['reply'])}]
        self.store.put('ai_history', history[-6:])
        for part in assistant_api.reply_parts(result['reply']):
            self.say(assistant_api.redact(part),new=True)
        if result['action'] != 'advice':
            nonce = uuid.uuid4().hex[:12]
            original = self.ai_context['categories'].get(result['topic_id'])
            self.store.put('ai_draft', {'nonce': nonce, 'created': time.time(), 'result': result, 'original': original})
            preview = ('Предложение: ' + ('создать' if result['action'] == 'create_topic' else 'изменить') +
                ' рубрику «' + result['title'] + '»\nЗапросы: ' + ', '.join(result['queries']) +
                '\nКлючевые слова: ' + ', '.join(result['keywords']))
            for start in range(0, len(preview), 1800):
                self.say(preview[start:start + 1800],new=True)
            self.say('Сохранить предложение?',
                [[('Сохранить рубрику', 'ai_apply:' + nonce), ('Отклонить', 'ai_reject')]],new=True)


    def handle(self, update):
        callback = update.get('callback_query')
        message = callback.get('message', {}) if callback else update.get('message', {})
        actor = callback.get('from', {}) if callback else message.get('from', {})
        if actor.get('id') != self.admin or message.get('chat', {}).get('id') != self.admin or message.get('chat', {}).get('type') != 'private':
            return
        if callback:
            self.remember_panel(message)
            self.api('answerCallbackQuery', callback_query_id=callback['id'])
        try:
            with self.store.actor_scope(self.admin):
                self.process(message, callback.get('data') if callback else None)
        except (ValueError, KeyError, StopIteration):
            self.say('Действие не выполнено. Проверьте данные, наличие рубрики и права публикации. /cancel — отмена.')

    def process(self, message, action):
        text = message.get('text', '').strip()
        if action is None and text == '/cancel':
            self.ai_cancelled = True
            self.store.put('ai_mode', False)
            self.store.put('ai_draft', None)
        commands = {'/start': 'menu', '/help': 'menu', '/topics': 'topics', '/add': 'add',
                    '/recipients': 'targets', '/recipient': 'target', '/schedule': 'schedule', '/now': 'now', '/limit': 'limit', '/ai': 'ai', '/status':'status', '/history':'history', '/tg': 'tg_menu', '/tgadd': 'tg_add', '/search': 'web_search', '/fed': 'fed_menu', '/fedadd': 'fed_add', '/fednow': 'fed_now', '/cancel': 'menu'}
        fed_argument = None
        search_argument = None
        if action is None and text.startswith('/'):
            self.store.put('panel_message_id',None)
            pieces = text.split(maxsplit=1)
            command = pieces[0].split('@')[0]
            action = commands.get(command, 'menu')
            if command == '/search' and len(pieces)==2:
                search_argument=pieces[1].strip()
            if command == '/fedadd' and len(pieces) == 2:
                fed_argument = pieces[1].strip()
        config = self.store.config()
        categories, targets = config['categories'], config['targets']
        session = self.store.get('session')
        if action and (session or {}).get('step') in ('bulk_assign','target_delete','audit_undo') and not action.startswith(('targets_all_apply:','deltarget_confirm:','audit_apply:')):
            self.store.put('session',None)
            session=None
        if search_argument is not None:
            self.store.put('session',None)
            return self.start_ai(search_argument,web=True)
        if fed_argument is not None:
            session = {'step': 'fed_inn'}
            self.store.put('session', session)
            text = fed_argument
            action = None
        if (action and action.startswith('tg_')) or (not action and (session or {}).get('step','').startswith('tg_')):
            import tgmonitor
            return tgmonitor.ui(self,message,action,text)
        if action:
            if action in ('menu', 'topics', 'targets', 'add', 'target', 'schedule', 'schedule_edit', 'now', 'limit', 'ai', 'fed_menu', 'fed_add', 'fed_now'):
                self.store.put('session', None)
            if action=='status':
                return self.say(operations.status_text(self.store),[[('🔄 Обновить','status')],[('🏠 Главное меню','menu')]])
            if action.startswith(('history','audit_','backup')):
                return self.operations_ui(action)
            if action == 'menu':
                self.store.put('ai_mode', False)
                return self.menu()
            if action == 'fed_menu':
                self.store.put('fed_pending', None)
                status = self.store.get('fed_status') or {}
                return self.say('Мониторинг Федресурса: компании по ИНН. Checko: проверка каждые 6 часов, только текущий день по МСК; до 90 запросов за 24 часа. Без Checko: сайт каждые 15 минут. '
                    'При добавлении получатель — ваш личный чат.\nПоследняя проверка: ' + str(status.get('checked_at', 'ещё не выполнялась')) +
                    ('\nЕсть ошибки проверки: ' + '; '.join(status['errors'])[:1400] if status.get('errors') else ''),
                    [[('Добавить лицо', 'fed_add'), ('Список компаний', 'fed_list')], [('Проверить сегодня', 'fed_now')]])
            if action == 'fed_add':
                self.store.put('session', {'step': 'fed_inn'})
                return self.say('Введите 10-значный ИНН юридического лица, например 7831000108. Сейчас поддерживаются компании, не физические лица. /cancel — отмена.')
            if action == 'fed_list':
                watches=self.store.get('fed_watch') or {}
                rows=[[(watch['name'],'fed_card:'+inn)] for inn,watch in watches.items()]
                return self.say('Компании ЕФРСБ: '+str(len(watches)),rows+[[('Добавить компанию','fed_add')],[('← ЕФРСБ','fed_menu')]])
            if action.startswith('fed_card:'):
                inn=action.split(':')[1];watch=(self.store.get('fed_watch') or {})[inn]
                return self.say(watch['name']+'\nИНН '+inn+'\nПолучателей: '+str(len(watch['targets'])),
                    [[('Последнее сообщение ЕФРСБ','fed_latest:'+inn)],[('Получатели','fed_targets:'+inn),('Удалить','fed_delete:'+inn)],[('← Компании','fed_list')]])
            if action.startswith('fed_latest:'):
                inn=action.split(':',1)[1]
                if inn not in (self.store.get('fed_watch') or {}):
                    return self.say('Компания не найдена.')
                if self.store.get('fed_latest'):
                    return self.say('Запрос уже ожидается. Дождитесь результата.')
                self.store.put('fed_latest',inn)
                return self.say('Покажу последнюю доступную запись ЕФРСБ только вам. История рассылки не изменится.')
            if action == 'fed_now':
                if not self.store.get('fed_watch'):
                    return self.say('Сначала добавьте компанию на мониторинг.')
                if self.store.get('fed_manual'):
                    return self.say('Проверка уже ожидается. Дождитесь результата.')
                self.store.put('fed_manual', uuid.uuid4().hex)
                return self.say('Проверка за текущий день поставлена в очередь. После завершения сообщу результат. Повторы не отправляются.')
            if action.startswith('fed_confirm:'):
                pending = self.store.get('fed_pending')
                if not pending or pending['nonce'] != action.split(':')[1] or time.time() - pending['created'] > 600:
                    return self.say('Подтверждение устарело. Добавьте ИНН заново.')
                watches = self.store.get('fed_watch') or {}
                if len(watches) >= 20 or pending['inn'] in watches:
                    return self.say('Компания уже добавлена или достигнут лимит 20 компаний.')
                watches[pending['inn']] = {k: pending[k] for k in ('inn', 'name', 'guid', 'targets')}
                self.store.put('fed_watch', watches)
                self.store.put('fed_pending', None)
                self.store.put('fed_last_poll', 0)
                return self.say('Компания добавлена. Проверка сегодняшних сообщений начнётся автоматически; получатель — ваш личный чат.')
            if action.startswith('fed_delete:'):
                inn = action.split(':')[1]
                watch = (self.store.get('fed_watch') or {})[inn]
                return self.say('Снять с мониторинга ' + watch['name'] + '?', [[('Да, снять', 'fed_remove:' + inn), ('Отмена', 'fed_menu')]])
            if action.startswith('fed_remove:'):
                watches = self.store.get('fed_watch') or {}
                del watches[action.split(':')[1]]
                self.store.put('fed_watch', watches)
                return self.say('Компания снята с мониторинга. История доставленных сообщений сохранена.')
            if action.startswith(('fed_targets:', 'fed_toggle:')):
                parts = action.split(':')
                watches = self.store.get('fed_watch') or {}
                watch = watches[parts[1]]
                choices = {str(self.admin): 'Мой личный чат'}
                choices.update({t['chat_id']: t.get('title', t['chat_id']) for t in targets})
                if parts[0] == 'fed_toggle':
                    chat = parts[2]
                    if chat not in choices:
                        raise ValueError()
                    if chat in watch['targets']:
                        watch['targets'].remove(chat)
                    else:
                        validate_target(self.api, chat, self.admin)
                        watch['targets'].append(chat)
                    self.store.put('fed_watch', watches)
                    self.store.put('fed_last_poll', 0)
                rows=[[(('✅ ' if chat in watch['targets'] else '⬜ ')+title,'fed_toggle:'+parts[1]+':'+chat)] for chat,title in choices.items()]
                return self.say('Получатели ЕФРСБ: '+watch['name']+'\nПустой список отключает отправку.',rows+[[('Добавить получателя','target')],[('← Компания','fed_card:'+parts[1])]])
            if action == 'web_search':
                self.store.put('session',{'step':'web_query'})
                return self.say('Что найти в интернете? Поиск оплачивается отдельно в OpenRouter; общий лимит — 5 в день. Например: последние сообщения о Таврическом банке с первоисточниками. /cancel — отмена.')
            if action == 'ai':
                self.store.put('ai_mode', True)
                return self.say('Напишите обычным сообщением, например: «Добавь рубрику Банкротства банков с запросами и ключевыми словами» или «Что улучшить в коде?». '
                    'ИИ предлагает изменения рубрик с подтверждением. Код он только обсуждает, не выполняет и не редактирует. '
                    'Запросы и контекст передаются OpenRouter. /cancel — выйти.', [[('🌐 Поиск в интернете', 'web_search')], [('Очистить историю ИИ', 'ai_clear'), ('Меню', 'menu')]])
            if action == 'ai_clear':
                self.ai_cancelled = True
                self.store.put('ai_history', [])
                self.store.put('ai_draft', None)
                return self.say('История ИИ и несохранённое предложение удалены из бота.')
            if action == 'ai_reject':
                self.store.put('ai_draft', None)
                return self.say('Предложение отклонено.')
            if action.startswith('ai_apply:'):
                draft = self.store.get('ai_draft')
                if not draft or draft['nonce'] != action.split(':')[1] or time.time() - draft['created'] > 600:
                    return self.say('Предложение устарело. Запросите новое у ИИ.')
                result = assistant_api.validate_proposal(draft['result'], config)
                if result['action'] == 'advice':
                    raise ValueError()
                if result['action'] == 'create_topic':
                    if len(categories) >= 50 or any(c.get('title', key).casefold() == result['title'].casefold() for key, c in categories.items()):
                        return self.say('Рубрика с таким названием уже есть или достигнут лимит рубрик.')
                    key = uuid.uuid4().hex[:12]
                else:
                    key = result['topic_id']
                    if categories.get(key) != draft['original']:
                        return self.say('Рубрика изменилась после запроса ИИ. Запросите новое предложение.')
                categories[key] = dict(categories.get(key, {}), **{field: result[field] for field in ('title', 'queries', 'keywords')})
                self.store.put('config', config)
                self.store.put('ai_draft', None)
                return self.say('Рубрика сохранена. Получателей выберите в «Рубрики → Получатели».')
            if action == 'limit':
                self.store.put('session', {'step': 'limit'})
                return self.say('Сейчас до ' + str(bot.get_news_limit(config)) +
                    ' новостей за один срез для каждого получателя, суммарно по его рубрикам. '
                    'Введите число от 1 до 50. Это максимум: повторов и неподходящих новостей не добавляем. /cancel — отмена.')
            if action == 'schedule':
                schedule = self.store.get('schedule')
                times = ['08:00'] if schedule is None else schedule
                return self.say('Рассылка по МСК: ' + (', '.join(times) if times else 'выключена') +
                    '. После простоя выполняется последний пропущенный запуск за текущий день.',
                    [[('Изменить время', 'schedule_edit'), ('Выключить расписание', 'schedule_off')]])
            if action == 'schedule_edit':
                self.store.put('session', {'step': 'schedule'})
                return self.say('Введите время по МСК через запятую: например, 08:00, 12:00. /cancel — отмена.')
            if action == 'schedule_off':
                self.store.put('schedule', [])
                return self.say('Автоматическая рассылка выключена. Срез вручную доступен.')
            if action == 'now':
                return self.say('Собрать свежие новости и отправить назначенным получателям? История повторов учитывается.',
                                [[('Сделать и отправить сейчас', 'sendnow'), ('Отмена', 'menu')]])
            if action == 'sendnow':
                if self.store.get('manual_request'):
                    return self.say('Срез уже выполняется или ожидает завершения текущей рассылки.')
                if not any(t['categories'] for t in targets):
                    return self.say('Сначала добавьте получателя и назначьте ему хотя бы одну рубрику.')
                self.store.put('manual_actor',self.admin)
                self.store.put('manual_request', uuid.uuid4().hex)
                return self.say('Срез поставлен в очередь. Сообщу о завершении; это может занять несколько минут.')
            if action == 'add':
                self.store.put('session', {'step': 'title', 'id': uuid.uuid4().hex[:12], 'draft': {}})
                return self.say('Введите название новой рубрики (до 100 символов). /cancel — отмена.')
            if action == 'topics':
                rows=[[(topic.get('title',key),'topic:'+key)] for key,topic in categories.items()]
                return self.say('📚 Рубрики: '+str(len(categories))+'\nКлючевые слова задаются здесь один раз для RSS и Telegram. Поисковые запросы используются только для поиска Google News.',
                    [[('➕ Добавить рубрику','add')]]+rows+[[('🏠 Главное меню','menu')]])
            if action == 'targets' or action.startswith('targets_page:'):
                return self.show_targets(int(action.split(':')[1]) if ':' in action else 0)
            if action=='targets_all':
                if not targets or not categories:
                    return self.say('Сначала добавьте хотя бы одного получателя и одну рубрику.',[[('Добавить получателя','target'),('Добавить рубрику','add')]])
                nonce=uuid.uuid4().hex[:12]
                self.store.put('session',{'step':'bulk_assign','nonce':nonce,'created':time.time(),
                    'chats':[t['chat_id'] for t in targets],'categories':list(categories)})
                return self.say('Подписать всех получателей ('+str(len(targets))+') на все рубрики ('+str(len(categories))+')?\nНовые рубрики тоже будут включаться для них автоматически. ЕФРСБ не изменится.',
                    [[('Да, подписать всех','targets_all_apply:'+nonce),('Отмена','targets')]])
            if action.startswith('targets_all_apply:'):
                pending=self.store.get('session') or {}
                if pending.get('step')!='bulk_assign' or pending.get('nonce')!=action.split(':')[1] or time.time()-pending.get('created',0)>600:
                    return self.say('Подтверждение устарело. Откройте «Получатели» заново.')
                if pending['chats']!=[t['chat_id'] for t in targets] or pending['categories']!=list(categories):
                    return self.say('Список получателей или рубрик изменился. Подтвердите действие заново.',[[('← Получатели','targets')]])
                try:
                    for target in targets:validate_target(self.api,target['chat_id'],self.admin)
                except ValueError:
                    return self.say('Не удалось подтвердить доступ ко всем получателям. Назначения не изменены. Проверьте /start у людей и права бота в группах/каналах.',[[('← Получатели','targets')]])
                for target in targets:
                    target['all_categories']=True;target['categories']=list(categories)
                self.store.put('config',config);self.store.put('session',None)
                self.say('✅ Все получатели подписаны на все текущие и будущие рубрики.')
                return self.show_targets()
            if action.startswith(('recipient_card:','recipient_topics:','recipient_all:','recipient_none:')):
                verb,chat=action.split(':',1)
                target=next(t for t in targets if t['chat_id']==chat)
                if verb=='recipient_card':return self.show_target(chat)
                if verb=='recipient_topics':return self.show_target_topics(chat)
                if verb=='recipient_all':validate_target(self.api,chat,self.admin)
                target['all_categories']=verb=='recipient_all'
                target['categories']=list(categories) if verb=='recipient_all' else []
                self.store.put('config',config)
                return self.show_target(chat)
            if action.startswith(('topic_all:','topic_none:')):
                verb,key=action.split(':',1)
                if key not in categories:raise ValueError()
                if verb=='topic_all':
                    for target in targets:validate_target(self.api,target['chat_id'],self.admin)
                for target in targets:
                    if verb=='topic_all' and key not in target['categories']:target['categories'].append(key)
                    elif verb=='topic_none':
                        target['all_categories']=False
                        target['categories']=[k for k in target['categories'] if k!=key]
                self.store.put('config',config)
                return self.show_assign(key)
            if action.startswith('deltarget:'):
                chat=action.split(':',1)[1]
                target=next(t for t in targets if t['chat_id']==chat)
                nonce=uuid.uuid4().hex[:12]
                self.store.put('session',{'step':'target_delete','chat':chat,'nonce':nonce,'created':time.time()})
                return self.say('Удалить '+target.get('title',chat)+' из всех рассылок: новостных рубрик, Telegram и ЕФРСБ? Права администратора сохранятся.',
                    [[('Да, удалить из рассылок','deltarget_confirm:'+nonce),('Отмена','recipient_card:'+chat)]])
            if action == 'target':
                self.store.put('session', {'step': 'target'})
                rows = [[{'text': 'Мой личный чат'}], [{'text': 'Выбрать пользователя по имени', 'request_users': {'request_id': 3, 'user_is_bot': False, 'max_quantity': 1, 'request_name': True, 'request_username': True}}], [{'text': 'Выбрать канал', 'request_chat': {
                    'request_id': 1, 'chat_is_channel': True, 'request_title': True, 'bot_is_member': True,
                    'user_administrator_rights': admin_rights(True), 'bot_administrator_rights': admin_rights(True)}}],
                    [{'text': 'Выбрать группу', 'request_chat': {'request_id': 2, 'chat_is_channel': False,
                    'request_title': True, 'bot_is_member': True, 'user_administrator_rights': admin_rights(False),
                    'bot_administrator_rights': admin_rights(False)}}]]
                return self.say('Для человека: сначала попросите его открыть @News_crp_bot и нажать /start, затем нажмите «Выбрать пользователя по имени». ID вводить не нужно. По одному @username Telegram не позволяет найти личный чат. Для группы/канала назначьте бота администратором и выберите чат кнопкой. Числовой chat_id также поддерживается. /cancel — отмена.',
                                markup={'keyboard': rows, 'resize_keyboard': True, 'one_time_keyboard': True})
            parts = action.split(':')
            verb = parts[0]
            if verb == 'deltarget_confirm':
                pending=self.store.get('session') or {}
                if pending.get('step')!='target_delete' or pending.get('nonce')!=parts[1] or time.time()-pending.get('created',0)>600:
                    return self.say('Подтверждение удаления устарело.')
                chat=pending['chat']
                found = next(t for t in targets if t['chat_id'] == chat)
                targets.remove(found)
                tg_watches=self.store.get('tg_watch') or {}
                for watch in tg_watches.values():
                    watch['targets']=[item for item in watch.get('targets',[]) if item!=chat]
                self.store.put('tg_watch',tg_watches)
                watches = self.store.get('fed_watch') or {}
                for watch in watches.values():
                    watch['targets'] = [item for item in watch['targets'] if item != chat]
                self.store.put('fed_watch', watches)
                self.store.put('config',config);self.store.put('session',None)
                self.say('Получатель удалён из всех рассылок. Доступ администратора не изменён.')
                return self.show_targets()
            else:
                key = parts[1]
                settings = categories[key]
                if verb=='filter_mode':
                    settings['match_mode']='all' if settings.get('match_mode','any')=='any' else 'any'
                    self.store.put('config',config)
                    return self.process(message,'topic:'+key)
                if verb == 'topic':
                    rows = [[('Название', 'edit:' + key + ':title'), ('Запросы', 'edit:' + key + ':queries')],
                            [('Ключевые слова', 'edit:' + key + ':keywords'), ('Получатели', 'assign:' + key)],
                            [('Режим: '+('все слова' if settings.get('match_mode')=='all' else 'любое слово'),'filter_mode:'+key)],
                            [('Слова-исключения','edit:'+key+':excluded_keywords')],[('Удалить рубрику', 'delete:' + key)]]
                    return self.say('📚 '+settings.get('title',key)+'\n\nПоисковые запросы (Google News):\n'+', '.join(settings['queries'])[:650]+'\n\nКлючевые слова (RSS и Telegram):\n'+', '.join(settings['keywords'])[:650]+'\n\nИсключения: '+(', '.join(settings.get('excluded_keywords',[]))[:400] or 'нет'),rows+[[('← Все рубрики','topics')]])
                if verb == 'edit':
                    if parts[2] not in ('title', 'queries', 'keywords','excluded_keywords'):
                        raise ValueError()
                    self.store.put('session', {'step': parts[2], 'id': key, 'draft': dict(settings), 'edit': True})
                    return self.say(field_prompt(parts[2]))
                if verb == 'delete':
                    return self.say('Удалить рубрику ' + settings.get('title', key) + '?', [[('Да, удалить', 'confirm:' + key)]])
                if verb == 'confirm':
                    del categories[key]
                    tg_watches=self.store.get('tg_watch') or {}
                    for watch in tg_watches.values():
                        if 'categories' in watch:watch['categories']=[k for k in watch['categories'] if k!=key]
                    self.store.put('tg_watch',tg_watches)
                    for target in targets:
                        target['categories'] = [c for c in target['categories'] if c != key]
                elif verb in ('assign', 'toggle'):
                    if verb == 'toggle':
                        target = next(t for t in targets if t['chat_id'] == parts[2])
                        target['all_categories']=False
                        if key in target['categories']:
                            target['categories'].remove(key)
                        else:
                            validate_target(self.api, target['chat_id'], self.admin)
                            target['categories'].append(key)
                        self.store.put('config', config)
                        if len(parts)>3 and parts[3]=='recipient':return self.show_target_topics(target['chat_id'])
                    page=int(parts[3]) if verb=='toggle' and len(parts)>3 else int(parts[2]) if verb=='assign' and len(parts)>2 else 0
                    return self.show_assign(key,page)
                else:
                    raise ValueError()
            self.store.put('config', config)
            return self.menu()
        if not session:
            if text and self.store.get('ai_mode'):
                return self.start_ai(text)
            return self.menu()
        step = session['step']
        if step == 'fed_inn':
            if not fedmonitor.valid_inn(text):
                return self.say('Введите корректный 10-значный ИНН юридического лица. Контрольная цифра должна совпадать.')
            if self.store.get('fed_resolve'):
                return self.say('Предыдущая компания ещё проверяется. Подождите.')
            watches = self.store.get('fed_watch') or {}
            if text in watches or len(watches) >= 20:
                return self.say('Компания уже на мониторинге или достигнут лимит 20 компаний.')
            self.store.put('fed_resolve', text)
            self.store.put('session', None)
            return self.say('Проверяю компанию в подключённом источнике ЕФРСБ. После поиска потребуется подтверждение.')
        if step == 'limit':
            if not re.fullmatch(r'[0-9]{1,2}', text) or not 1 <= int(text) <= 50:
                return self.say('Введите целое число от 1 до 50. /cancel — отмена.')
            config['news_limit'] = int(text)
            self.store.put('config', config)
            self.store.put('session', None)
            return self.say('Сохранено: до ' + text + ' новостей каждому получателю за один запуск. Применяется к расписанию и срезу сейчас.')
        if step == 'schedule':
            try:
                times = parse_schedule(text)
            except ValueError as exc:
                return self.say(str(exc))
            self.store.put('schedule', times)
            self.store.put('session', None)
            return self.say('Расписание сохранено: ' + ', '.join(times) + ' МСК.')
        if step == 'web_query':
            if not text:
                return self.say('Введите поисковый запрос текстом.')
            self.store.put('session',None)
            return self.start_ai(text,web=True)
        if step == 'target':
            shared = message.get('chat_shared', {})
            if shared and shared.get('request_id') not in (1, 2):
                raise ValueError()
            raw = shared.get('chat_id', self.admin if text == 'Мой личный чат' else text)
            users = message.get('users_shared')
            if users is not None:
                selected=users.get('users',[])
                if users.get('request_id')!=3 or not isinstance(selected,list) or len(selected)!=1:
                    raise ValueError()
                raw=selected[0].get('user_id')
                if isinstance(raw,bool) or not isinstance(raw,int) or raw<=0:
                    raise ValueError()
                try:
                    target=validate_target(self.api,raw,self.admin)
                except ValueError:
                    return self.say('Не удалось подтвердить личный чат. Попросите этого пользователя открыть @News_crp_bot, нажать /start и разблокировать бота, затем выберите его ещё раз.')
            else:
                target = validate_target(self.api, raw, self.admin)
            if any(t['chat_id'] == target['chat_id'] for t in targets):
                raise ValueError()
            targets.append(target)
            self.store.put('config', config)
            self.store.put('session', None)
            self.say('Получатель добавлен. Выберите его подписки ниже.',markup={'remove_keyboard':True})
            return self.show_target(target['chat_id'])
        if step=='excluded_keywords' and not text:
            return self.say(field_prompt(step))
        if step == 'title':
            if not text or len(text) > 100:
                raise ValueError()
            value = text
        else:
            value = [] if step=='excluded_keywords' and text.casefold() in ('нет','-') else [v.strip() for v in re.split(r'[,;\n]', text) if v.strip()]
            if (not value and step!='excluded_keywords') or len(value) > 20 or any(len(v) > 200 for v in value):
                raise ValueError()
        session['draft'][step] = value
        if session.get('edit') or step == 'keywords':
            if session.get('edit') and session['id'] not in categories:
                raise ValueError()
            if not session.get('edit') and len(categories) >= 50:
                raise ValueError()
            categories[session['id']] = session['draft']
            self.store.put('config', config)
            self.store.put('session', None)
            self.say('Рубрика сохранена. Выберите для неё получателей.')
            return self.menu()
        session['step'] = 'queries' if step == 'title' else 'keywords'
        self.store.put('session', session)
        self.say(field_prompt(session['step']))


def admin_rights(channel):
    rights = {key: False for key in ('is_anonymous', 'can_manage_chat', 'can_delete_messages',
              'can_manage_video_chats', 'can_restrict_members', 'can_promote_members', 'can_change_info',
              'can_invite_users', 'can_post_stories', 'can_edit_stories', 'can_delete_stories')}
    rights['can_manage_chat'] = True
    if channel:
        rights['can_post_messages'] = True
    return rights


def main():
    token = os.environ.get('TELEGRAM_BOT_TOKEN', '').strip()
    raw = os.environ.get('TELEGRAM_ADMIN_ID', '')
    if not token or not re.fullmatch(r'[1-9][0-9]{0,15}', raw) or int(raw) >= 2**52:
        raise SystemExit('Set TELEGRAM_BOT_TOKEN and numeric TELEGRAM_ADMIN_ID in secrets')
    path = Path(os.environ.get('NEWS_STATE_PATH', 'data/sent.sqlite3'))
    # A local OS lock prevents two pollers/schedulers using the same volume.
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = open(str(path) + '.lock', 'a+b')
    try:
        if os.name == 'nt':
            import msvcrt
            lock.seek(0)
            lock.write(b'0')
            lock.flush()
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise SystemExit('Another interactive instance holds the state lock') from None
    # Missing TELEGRAM_CHAT_ID is valid in interactive mode: start without targets.
    if not any(os.environ.get(k) for k in ('TELEGRAM_CHAT_ID', 'TELEGRAM_TARGETS', 'NEWS_CONFIG_PATH')):
        initial = {'categories': copy.deepcopy(bot.DEFAULT_CATEGORIES), 'targets': []}
    else:
        initial = bot.load_config()
    store = Store(path, initial)
    api = Telegram(token)
    if api('getWebhookInfo').get('url'):
        raise SystemExit('Remove the existing Telegram webhook before enabling polling')
    ai_worker = ThreadPoolExecutor(max_workers=1)
    api('setMyCommands', commands=[{'command': c, 'description': d} for c, d in (
        ('start', 'Панель управления'), ('status','Состояние и лимиты'), ('history','История и резервные копии'), ('admins', 'Доступ к боту — владелец'), ('add', 'Добавить рубрику'), ('topics', 'Рубрики и назначения'),
        ('recipients', 'Получатели'), ('recipient', 'Добавить получателя'), ('schedule', 'Расписание'), ('now', 'Срез новостей сейчас'), ('limit', 'Количество новостей'), ('ai', 'ИИ-помощник'), ('tg', 'Мониторинг Telegram-каналов'), ('tgadd', 'Добавить Telegram-канал'), ('search', 'Поиск в интернете — ИИ'), ('fed', 'Мониторинг Федресурса'), ('fedadd', 'Добавить компанию по ИНН'), ('fednow', 'Сообщения Федресурса сегодня'), ('cancel', 'Отмена'))])
    worker = ThreadPoolExecutor(max_workers=1)
    from access import AccessManager, delivery_target
    runner = DeliveryRunner(store, api, int(raw), worker,
        validator=lambda chat: delivery_target(api,chat,int(raw),store.path))
    fed_worker = ThreadPoolExecutor(max_workers=1)
    manager = AccessManager(store,api,int(raw),ai_worker,fed_worker)
    while True:
        try:
            operations.maintenance(store)
            runner.tick(datetime.now(timezone.utc))
            manager.tick(datetime.now(timezone.utc))
            updates = api('getUpdates', offset=store.get('offset') or 0, timeout=20,
                          allowed_updates=['message', 'callback_query'])
            for update in updates:
                manager.handle(update)
                store.put('offset', update['update_id'] + 1)
        except TelegramError as exc:
            print(str(exc))
            time.sleep(5)


if __name__ == '__main__':
    try:
        main()
    except TelegramError as exc:
        raise SystemExit(str(exc)) from None
