"""Public-channel reader. User session reads; Bot API delivers. No account posting."""
import argparse
import asyncio
from contextlib import closing
from datetime import datetime,timezone,timedelta
import getpass
import html
import json
import os
from pathlib import Path
import re
import sqlite3
import time
import uuid
from urllib.parse import urlsplit
from filters import matches_topic
import operations

MSK=timezone(timedelta(hours=3))

def channel_name(value):
    value=value.strip()
    if value.startswith('https://'):
        p=urlsplit(value)
        if p.netloc!='t.me' or p.query or p.fragment:
            raise ValueError('Нужна ссылка https://t.me/имя_канала или @имя_канала.')
        value=p.path.strip('/')
        if value.startswith('s/'):value=value[2:]
    value=value.removeprefix('@')
    if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{4,31}',value):
        raise ValueError('Нужен публичный канал: @имя или https://t.me/имя. Закрытые ссылки не поддерживаются.')
    return value.lower()


def post_parts(entity,message,rubrics=()):
    username=channel_name(entity.username)
    if not isinstance(message.id,int) or message.id<=0:
        raise ValueError('Неверный номер поста.')
    url='https://t.me/'+username+'/'+str(message.id)
    stamp=message.date.astimezone(MSK).strftime('%d.%m.%Y %H:%M МСК')
    header='📣 <b>'+html.escape(entity.title[:200])+'</b>\n'+stamp+'\n'
    if rubrics:
        header+='Рубрики: <b>'+html.escape(', '.join(rubrics)[:250])+'</b>\n'
    footer='\n<a href="'+url+'">Открыть пост</a>'
    text=message.raw_text or 'Публикация с медиа — откройте оригинал.'
    parts=[];start=0
    while start<len(text):
        low,high=1,min(3000,len(text)-start)
        while low<high:
            size=(low+high+1)//2
            candidate=header+html.escape(text[start:start+size])+footer
            if len(candidate.encode('utf-16-le'))//2<=3900:low=size
            else:high=size-1
        parts.append(header+html.escape(text[start:start+low])+footer)
        start+=low
    return parts


class ReaderState:
    def __init__(self,path):
        self.db=sqlite3.connect(path,timeout=10)
        self.db.execute('CREATE TABLE IF NOT EXISTS tg_cursors (username TEXT PRIMARY KEY, entity INTEGER, last_id INTEGER)')
        self.db.execute('CREATE TABLE IF NOT EXISTS tg_sent (entity INTEGER, message INTEGER, chat TEXT, part INTEGER, PRIMARY KEY(entity,message,chat,part))')
        self.db.execute('CREATE TABLE IF NOT EXISTS tg_source_status (username TEXT PRIMARY KEY, title TEXT, status TEXT, at REAL)')
        self.db.execute('CREATE TABLE IF NOT EXISTS tg_requests (actor INTEGER PRIMARY KEY, username TEXT, at REAL)')
        self.db.execute('CREATE TABLE IF NOT EXISTS tg_limits (id INTEGER PRIMARY KEY, until REAL)')
        self.db.commit()
    def close(self):self.db.close()
    def pause(self,until):
        with self.db:self.db.execute('INSERT OR REPLACE INTO tg_limits VALUES(1,?)',(until,))
    def blocked(self):
        row=self.db.execute('SELECT until FROM tg_limits WHERE id=1').fetchone()
        return bool(row and row[0]>time.time())
    def cursor(self,username):
        row=self.db.execute('SELECT last_id FROM tg_cursors WHERE username=?',(username,)).fetchone()
        return row[0] if row else None
    def entity_id(self,username):
        row=self.db.execute('SELECT entity FROM tg_cursors WHERE username=?',(username,)).fetchone()
        return row[0] if row else None
    def advance(self,username,entity,message):
        with self.db:self.db.execute('INSERT OR REPLACE INTO tg_cursors VALUES(?,?,?)',(username,entity,message))
    def status(self,username,title,text):
        with self.db:self.db.execute('INSERT OR REPLACE INTO tg_source_status VALUES(?,?,?,?)',(username,title,text,time.time()))
    def known(self,entity,message,chat):
        return {row[0] for row in self.db.execute('SELECT part FROM tg_sent WHERE entity=? AND message=? AND chat=?',(entity,message,str(chat)))}
    def sent(self,entity,message,chat,part):
        with self.db:self.db.execute('INSERT OR IGNORE INTO tg_sent VALUES(?,?,?,?)',(entity,message,str(chat),part))


def post_routes(watch,text,config):
    """One set of topic keywords and subscriptions for both RSS and Telegram."""
    categories=config.get('categories',{})
    selected=list(categories) if watch.get('all_categories') else watch.get('categories',[])
    matched=[key for key,topic in categories.items() if key in selected and matches_topic(topic,text)]
    routes={}
    for target in config.get('targets',[]):
        subscribed=list(categories) if target.get('all_categories') else target.get('categories',[])
        titles=[categories[key].get('title',key) for key in matched if key in subscribed]
        if titles:
            titles_for_chat=routes.setdefault(str(target['chat_id']),[])
            titles_for_chat.extend(title for title in titles if title not in titles_for_chat)
    return list(routes.items())


async def poll_channel(state,client,watch,api,validate,preview=None,config=None):
    name=channel_name(watch['username'])
    entity=await client.get_entity(name)
    if not getattr(entity,'broadcast',False) or getattr(entity,'megagroup',False) or channel_name(entity.username)!=name:
        raise ValueError('Источник не является доступным публичным каналом.')
    cursor_key=name+(':'+watch['generation'] if watch.get('generation') else '')
    old_entity=state.entity_id(cursor_key)
    if old_entity is not None and old_entity!=entity.id:
        raise ValueError('Имя канала сменило владельца. Удалите источник и проверьте его перед повторным добавлением.')
    cursor=state.cursor(cursor_key)
    if preview is not None or cursor is None:
        messages=await client.get_messages(entity,limit=1)
        if preview is None:
            state.advance(cursor_key,entity.id,max((m.id for m in messages),default=0))
            state.status(name,entity.title,'Подключён. Отправляются только новые посты после первой проверки.')
            return
        if not messages:
            api('sendMessage',chat_id=preview,text='В канале @'+name+' нет доступных публикаций.')
            return
    else:
        messages=await client.get_messages(entity,limit=50,min_id=cursor,reverse=True)
    for message in sorted(messages,key=lambda m:m.id):
        if preview is None and message.id<=cursor:continue
        text=message.raw_text or ''
        routes=[(preview,[])] if preview is not None else post_routes(watch,text,config or {})
        if not getattr(message,'action',None):
            for chat,rubrics in routes:
                known=set() if preview is not None else state.known(entity.id,message.id,chat)
                if -1 in known:continue
                validate(chat)
                for index,part in enumerate(post_parts(entity,message,rubrics)):
                    if index in known:continue
                    api('sendMessage',chat_id=chat,text=part,parse_mode='HTML',disable_web_page_preview=True)
                    if preview is None:state.sent(entity.id,message.id,chat,index)
                if preview is None:state.sent(entity.id,message.id,chat,-1)
        if preview is None:state.advance(cursor_key,entity.id,message.id)
    if preview is None:
        categories=(config or {}).get('categories',{})
        selected=list(categories) if watch.get('all_categories') else [key for key in watch.get('categories',[]) if key in categories]
        state.status(name,entity.title,'Проверка выполнена.' if selected else 'Выберите рубрики канала — автоматическая отправка приостановлена.')


def ui(controller,message,action,text):
    store=controller.store
    config=store.config()
    categories=config['categories']
    watches=store.get('tg_watch') or {}
    session=store.get('session') or {}
    if action=='tg_menu':
        store.put('session',None)
        return controller.say('📣 Telegram-источники\n1. Добавьте канал.\n2. Выберите его рубрики.\n3. Подпишите людей в разделе «Получатели».\n\nКлючевые слова берутся из рубрик. Новые посты проверяются раз в 5 минут.',
            [[('➕ Добавить канал','tg_add'),('📋 Мои каналы','tg_list')],[('📚 Рубрики','topics'),('👥 Получатели','targets')],[('🏠 Главное меню','menu')]])
    if action=='tg_add':
        store.put('session',{'step':'tg_channel'})
        return controller.say('Отправьте @имя_канала или https://t.me/имя_канала. Затем выберем рубрики. /cancel — отмена.')
    if action=='tg_list':
        rows=[[(('@'+name), 'tg_card:'+name)] for name in watches]
        return controller.say('Ваши Telegram-источники: '+str(len(watches))+'\nНажмите на канал, чтобы выбрать рубрики или открыть последний пост.',
            rows+[[('➕ Добавить канал','tg_add')],[('← Источники','tg_menu')]])
    if action and ':' in action:
        verb,raw=action.split(':',1)
        name=channel_name(raw.split(':',1)[0])
        if name not in watches:raise ValueError('Канал не найден.')
        watch=watches[name]
        selected=list(categories) if watch.get('all_categories') else [key for key in watch.get('categories',[]) if key in categories]
        if verb=='tg_card':
            with closing(ReaderState(store.path)) as state:
                row=state.db.execute('SELECT title,status FROM tg_source_status WHERE username=?',(name,)).fetchone()
            titles=', '.join(categories[key].get('title',key) for key in selected)[:800]
            recipients={target['chat_id'] for target in config['targets'] if set(selected) & set(categories if target.get('all_categories') else target.get('categories',[]))}
            return controller.say('📣 '+(row[0] if row else '@'+name)+'\nhttps://t.me/'+name+
                '\nРубрики: '+('все текущие и будущие' if watch.get('all_categories') else titles or 'не выбраны — рассылка приостановлена')+
                '\nПолучателей по рубрикам: '+str(len(recipients))+
                '\n'+(row[1] if row else 'Ожидает проверки сборщиком.')+
                '\n\nКлючевые слова и получатели общие с новостными рубриками.',
                [[('📚 Выбрать рубрики','tg_topics:'+name)],[('👁 Последний пост','tg_latest:'+name)],[('👥 Получатели рубрик','targets')],
                 [('🗑 Удалить канал','tg_delete:'+name)],[('← Мои каналы','tg_list')]])
        if verb=='tg_delete':
            return controller.say('Удалить @'+name+' из мониторинга?',[[('Да, удалить','tg_remove:'+name),('Отмена','tg_card:'+name)]])
        if verb=='tg_remove':
            watches.pop(name);store.put('tg_watch',watches)
            with closing(ReaderState(store.path)) as state:
                with state.db:
                    state.db.execute('DELETE FROM tg_cursors WHERE username=?',(name+(':'+watch['generation'] if watch.get('generation') else ''),))
                    state.db.execute('DELETE FROM tg_requests WHERE username=?',(name,))
            return controller.say('Канал удалён. Рубрики и получатели сохранены.',[[('← Мои каналы','tg_list')]])
        if verb=='tg_latest':
            with closing(ReaderState(store.path)) as state:
                with state.db:
                    state.db.execute('DELETE FROM tg_requests WHERE at<?',(time.time()-600,))
                    if state.db.execute('SELECT 1 FROM tg_requests WHERE actor=?',(controller.admin,)).fetchone():
                        return controller.say('Предыдущий запрос ещё ожидается.')
                    state.db.execute('INSERT INTO tg_requests VALUES(?,?,?)',(controller.admin,name,time.time()))
            return controller.say('Покажу последний пост только вам. Подписчикам он повторно не отправляется.',[[('← К каналу','tg_card:'+name)]])
        if verb in ('tg_topics','tg_topic','tg_all','tg_none','tg_words','tg_targets','tg_toggle'):
            # Old buttons lead to shared settings instead of editing obsolete filters.
            if verb in ('tg_targets','tg_toggle'):
                return controller.show_targets()
            if verb=='tg_all':
                watch['all_categories']=True;watch['categories']=list(categories)
            elif verb=='tg_none':
                watch['all_categories']=False;watch['categories']=[]
            elif verb=='tg_topic':
                key=raw.split(':',1)[1]
                if key not in categories:raise ValueError('Рубрика удалена.')
                watch['all_categories']=False
                watch['categories']=[k for k in selected if k!=key] if key in selected else selected+[key]
            if verb in ('tg_all','tg_none','tg_topic'):
                store.put('tg_watch',watches)
            selected=list(categories) if watch.get('all_categories') else watch.get('categories',[])
            rows=[[(('✅ ' if key in selected else '⬜ ')+topic.get('title',key),'tg_topic:'+name+':'+key)] for key,topic in categories.items()]
            return controller.say('📚 Рубрики канала @'+name+'\nВыберите, какие темы искать в постах. Слова настраиваются один раз в разделе «Рубрики». Без выбранных рубрик отправка выключена.',
                [[('✅ Все рубрики','tg_all:'+name),('⬜ Снять все','tg_none:'+name)]]+rows+
                [[('➕ Создать рубрику','add')],[('Готово → к каналу','tg_card:'+name)]])
    if session.get('step')=='tg_channel':
        name=channel_name(text)
        if len(watches)>=20 or name in watches:raise ValueError('Канал уже добавлен или достигнут лимит 20.')
        watches[name]={'username':name,'generation':uuid.uuid4().hex,'categories':[],'all_categories':False}
        store.put('tg_watch',watches);store.put('session',None)
        return ui(controller,message,'tg_topics:'+name,'')
    if session.get('step')=='tg_keywords':
        store.put('session',None)
        return controller.say('Отдельные слова для каналов больше не нужны. Выберите рубрики: будут использоваться их ключевые слова.',[[('Выбрать рубрики','tg_topics:'+session['name'])]])


async def run(login=False):
    try:
        from telethon import TelegramClient,errors
    except ImportError:
        raise SystemExit('Установите requirements-telegram.txt.') from None
    from control import Store,Telegram
    from access import authorized,delivery_target
    api_id=os.environ.get('TG_API_ID','')
    api_hash=os.environ.get('TG_API_HASH','')
    if not api_id.isdigit() or not re.fullmatch(r'[0-9a-fA-F]{32}',api_hash):
        raise SystemExit('Задайте TG_API_ID и TG_API_HASH на сервере.')
    session=os.environ.get('TG_SESSION_PATH','/var/lib/newsbot/telegram-reader.session')
    if not Path(session).is_absolute():raise SystemExit('TG_SESSION_PATH должен быть абсолютным.')
    os.umask(0o077)
    # One reader/login process per session; never open Telethon's session twice.
    import fcntl
    lock_fd=os.open(session+'.lock',os.O_CREAT|os.O_RDWR,0o600)
    try:fcntl.flock(lock_fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(lock_fd)
        raise SystemExit('Сессия уже используется. Остановите newsbot-telegram перед повторным входом.') from None
    client=TelegramClient(session,int(api_id),api_hash,receive_updates=False,flood_sleep_threshold=0,request_retries=1)
    await client.connect()
    try:
        if login:
            await client.start(phone=lambda:getpass.getpass('Телефон Telegram: '),
                code_callback=lambda:getpass.getpass('Код входа: '),password=lambda:getpass.getpass('Пароль двухэтапной защиты: '))
            if (await client.get_me()).bot:raise SystemExit('Нужен аккаунт пользователя, не бота.')
            print('Сессия сохранена на сервере. Коды и файл сессии никому не передавайте.')
            return
        if not await client.is_user_authorized():raise SystemExit('Сначала выполните tgmonitor.py --login через SSH.')
        me=await client.get_me()
        if me.bot:raise SystemExit('Нужна сессия пользователя, не бота.')
        path=os.environ.get('NEWS_STATE_PATH','/var/lib/newsbot/sent.sqlite3')
        owner=int(os.environ['TELEGRAM_ADMIN_ID'])
        api=Telegram(os.environ['TELEGRAM_BOT_TOKEN'])
        store=Store(path,{'categories':{},'targets':[]})
        state=ReaderState(path)
        next_poll=0
        try:
            while True:
                operations.record(path,'tg_alive',time.time())
                if state.blocked():
                    await asyncio.sleep(5)
                    continue
                watches=store.get('tg_watch') or {}
                for actor,name,at in state.db.execute('SELECT actor,username,at FROM tg_requests').fetchall():
                    if name in watches and time.time()-at<600 and authorized(path,owner,actor):
                        try:
                            def guarded(method,**kwargs):
                                if not authorized(path,owner,actor):raise ValueError('Доступ отозван.')
                                return api(method,**kwargs)
                            await poll_channel(state,client,watches[name],guarded,
                                lambda chat: delivery_target(guarded,chat,owner,path),preview=actor)
                        except errors.FloodWaitError as exc:
                            next_poll=max(next_poll,time.time()+exc.seconds)
                            state.pause(next_poll)
                            print('Telegram просит паузу:',exc.seconds,'секунд')
                            break
                        except Exception:
                            if authorized(path,owner,actor):
                                try:api('sendMessage',chat_id=actor,text='Последний пост недоступен. Проверьте канал и состояние сборщика.')
                                except Exception:pass
                    with state.db:state.db.execute('DELETE FROM tg_requests WHERE actor=?',(actor,))
                if time.time()>=next_poll:
                    for name,watch in watches.items():
                        operations.record(path,'tg_alive',time.time())
                        try:
                            await poll_channel(state,client,watch,api,lambda chat:delivery_target(api,chat,owner,path),config=store.config())
                        except errors.FloodWaitError as exc:
                            next_poll=time.time()+max(300,exc.seconds)
                            state.pause(next_poll)
                            state.status(name,'@'+name,'Telegram ограничил частоту. Ожидаем разрешённое время.')
                            break
                        except Exception:
                            state.status(name,'@'+name,'Не выполнено: проверьте публичность канала, сессию и получателей. Это не означает отсутствие постов.')
                        await asyncio.sleep(2)
                    next_poll=max(next_poll,time.time()+300)
                await asyncio.sleep(5)
        finally:
            state.close();store.db.close()
    finally:
        await client.disconnect()
        os.close(lock_fd)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description='Мониторинг публичных Telegram-каналов')
    parser.add_argument('--login',action='store_true')
    args=parser.parse_args()
    try:asyncio.run(run(args.login))
    except (KeyboardInterrupt,SystemExit):raise
    except Exception:raise SystemExit('Сборщик не запущен. Проверьте доступ к Telegram, настройки и сессию; секреты в журнал не выводятся.') from None
