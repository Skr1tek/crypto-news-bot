"""Local diagnostics, grouped settings history and online SQLite backups."""
from contextlib import closing
from datetime import datetime,timezone,timedelta
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import uuid

MSK=timezone(timedelta(hours=3))
SETTINGS={'config':'Рубрики и получатели','schedule':'Расписание','tg_watch':'Telegram-источники',
          'fed_watch':'Мониторинг ЕФРСБ','access_admins':'Доступ администраторов'}

def root(store):
    return getattr(store,'base',store)

def record(path,key,value):
    with closing(sqlite3.connect(path,timeout=10)) as db:
        with db:db.execute('INSERT OR REPLACE INTO control VALUES(?,?)',(key,json.dumps(value)))

def history(store,offset=0):
    db=root(store).db
    rows=db.execute('SELECT group_id,MAX(at),MAX(actor),MAX(undo_of) FROM settings_audit GROUP BY group_id ORDER BY MAX(id) DESC LIMIT 8 OFFSET ?',(offset,)).fetchall()
    return [{'group':g,'at':at,'actor':actor,'undo_of':undo,
             'keys':[r[0] for r in db.execute('SELECT DISTINCT key FROM settings_audit WHERE group_id=?',(g,))]} for g,at,actor,undo in rows]

def describe(key,before,after):
    before=json.loads(before);after=json.loads(after)
    if key=='schedule':
        def display(value):return '08:00 по умолчанию' if value is None else ', '.join(value) or 'выключено'
        return display(before)+' → '+display(after)
    if key=='config':
        parts=[];before=before or {};after=after or {}
        old=before.get('categories',{});new=after.get('categories',{})
        for name in dict.fromkeys([*old,*new]):
            if old.get(name)==new.get(name):continue
            title=(new.get(name) or old[name]).get('title',name)
            if name not in old:parts.append('добавлена рубрика «'+title+'»')
            elif name not in new:parts.append('удалена рубрика «'+title+'»')
            else:
                fields=[label for field,label in (('title','название'),('queries','поисковые запросы'),('keywords','ключевые слова'),('match_mode','режим совпадения'),('excluded_keywords','исключения')) if old[name].get(field)!=new[name].get(field)]
                parts.append(title+': '+', '.join(fields))
        if before.get('targets')!=after.get('targets'):
            parts.append('получатели или их подписки изменены ('+str(len(before.get('targets',[])))+' → '+str(len(after.get('targets',[])))+')')
        if before.get('news_limit',5)!=after.get('news_limit',5):parts.append('лимит: '+str(before.get('news_limit',5))+' → '+str(after.get('news_limit',5)))
        return '; '.join(parts)[:300]
    old=before or {};new=after or {}
    names=[]
    for identifier in dict.fromkeys([*old,*new]):
        if old.get(identifier)==new.get(identifier):continue
        item=new.get(identifier) or old[identifier]
        names.append(('добавлено: ' if identifier not in old else 'удалено: ' if identifier not in new else 'изменено: ')+item.get('name',item.get('username',identifier)))
    return '; '.join(names)[:300]

def undo(store,group,actor,owner):
    store=root(store);db=store.db
    db.execute('BEGIN IMMEDIATE')
    try:
        rows=db.execute('SELECT key,before_json,after_json,undo_of FROM settings_audit WHERE group_id=? ORDER BY id',(group,)).fetchall()
        if not rows or any(r[3] for r in rows):raise ValueError('Отмена этой записи недоступна.')
        if db.execute('SELECT 1 FROM settings_audit WHERE undo_of=? LIMIT 1',(group,)).fetchone():
            raise ValueError('Это действие уже отменено.')
        if actor!=owner and any(r[0]=='access_admins' for r in rows):raise ValueError('Изменение прав может отменить только владелец.')
        changes={}
        for key,before,after,_ in rows:
            if key not in SETTINGS:raise ValueError('Неподдерживаемая настройка.')
            if key not in changes:changes[key]=[before,after]
            else:changes[key][1]=after
        for key,(_,after) in changes.items():
            if store.get(key)!=json.loads(after):raise ValueError('После этого действия настройки изменились. Отмена не перезапишет новые изменения.')
        new_group=uuid.uuid4().hex
        for key,(before,after) in changes.items():
            db.execute('INSERT OR REPLACE INTO control VALUES(?,?)',(key,before))
            db.execute('INSERT INTO settings_audit (group_id,at,actor,key,before_json,after_json,undo_of) VALUES(?,?,?,?,?,?,?)',
                (new_group,time.time(),actor,key,after,before,group))
        db.commit()
    except Exception:
        db.rollback();raise

def backup(store):
    store=root(store)
    directory=Path(store.path).resolve().parent/'backups'
    if directory.is_symlink():raise ValueError('Каталог резервных копий не должен быть ссылкой.')
    directory.mkdir(mode=0o700,parents=True,exist_ok=True)
    if os.name!='nt':directory.chmod(0o700)
    name='newsbot-'+datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')+'-'+uuid.uuid4().hex[:8]+'.sqlite3'
    final=directory/name
    fd,tmp=tempfile.mkstemp(prefix='.backup-',dir=directory)
    os.close(fd)
    try:
        with closing(sqlite3.connect(tmp)) as destination:
            store.db.backup(destination)
            if destination.execute('PRAGMA integrity_check').fetchone()[0]!='ok':raise ValueError('Копия не прошла проверку.')
        os.replace(tmp,final)
    finally:
        if Path(tmp).exists():Path(tmp).unlink()
    store.put('backup_status',{'at':time.time(),'file':name,'error':False})
    for path in sorted(directory.glob('newsbot-*.sqlite3'),reverse=True)[7:]:
        if path.parent.resolve()==directory.resolve() and not path.is_symlink():path.unlink()
    return str(final)

def maintenance(store):
    now=time.time()
    if now-(store.get('control_alive') or 0)>30:store.put('control_alive',now)
    last=store.get('backup_status') or {}
    if now-last.get('attempt',last.get('at',0))>= (3600 if last.get('error') else 86400):
        try:backup(store)
        except Exception:store.put('backup_status',dict(last,attempt=now,error=True))

def stamp(value):
    if not value:return 'нет данных'
    if isinstance(value,str):
        try:value=datetime.fromisoformat(value).timestamp()
        except ValueError:return 'нет данных'
    return datetime.fromtimestamp(value,MSK).strftime('%d.%m %H:%M МСК')

def status_text(store):
    store=root(store);now=time.time()
    lines=['📊 Состояние бота','Панель: отвечает · сигнал '+stamp(store.get('control_alive'))]
    job=store.get('rss_status') or {}
    lines+=['','📰 Новости: '+{'running':'сбор выполняется','ok':'последний запуск завершён','error':'ошибка последнего запуска'}.get(job.get('state'),'нет данных'),
            'Последний запуск: '+stamp(job.get('at'))]
    feeds=store.get('rss_feeds') or {}
    if feeds:lines.append('RSS-запросы: успешно '+str(feeds.get('ok',0))+', ошибок '+str(feeds.get('failed',0))+' · '+stamp(feeds.get('at')))
    times=store.get('schedule');times=['08:00'] if times is None else times
    local=datetime.now(MSK)
    slots=[datetime.fromisoformat((local.date()+timedelta(days=d)).isoformat()+'T'+t).replace(tzinfo=MSK) for d in (0,1) for t in times]
    future=[slot for slot in slots if slot>local]
    next_label=min(future).strftime('%d.%m %H:%M МСК') if future else 'расписание выключено'
    passed=[local.date().isoformat()+' '+t for t in times if t<=local.strftime('%H:%M')]
    if passed and (store.get('last_slot') or '')<max(passed):next_label='ожидается запуск за '+max(passed)[-5:]+' МСК'
    if job.get('state')=='running':next_label='сбор уже выполняется'
    lines.append('Следующий запуск: '+next_label)
    if store.get('manual_request'):lines.append('Ручной срез: ожидает выполнения')
    alive=store.get('tg_alive')
    lines+=['','📣 Telegram: '+('сигнал '+stamp(alive)+(' — нет свежего сигнала' if now-alive>180 else '') if alive else 'нет данных о сборщике')]
    try:
        rows=store.db.execute('SELECT username,status,at FROM tg_source_status ORDER BY at DESC LIMIT 4').fetchall()
        for name,status,at in rows:lines.append('@'+name+': '+status[:100]+' · '+stamp(at))
        pause=store.db.execute('SELECT until FROM tg_limits WHERE id=1').fetchone()
        if pause and pause[0]>now:lines.append('Пауза Telegram до '+stamp(pause[0]))
    except sqlite3.Error:pass
    fed=store.get('fed_status') or {}
    lines+=['','🏢 ЕФРСБ: '+('есть ошибки проверки' if fed.get('errors') else 'последняя проверка завершена' if fed else 'нет данных'),
            'Проверка: '+stamp(fed.get('checked_at'))]
    last=store.get('fed_last_poll')
    if store.get('fed_watch'):lines.append('Следующая проверка: '+(stamp(max(now,last+(21600 if os.environ.get('CHECKO_API_KEY') else 900))) if last else 'ожидается первый запуск'))
    lines+=['','Checko:']
    try:
        count=store.db.execute('SELECT COUNT(*) FROM checko_requests WHERE at>?',(now-86400,)).fetchone()[0]
        lines.append('Попыток бота за 24 часа: '+str(count)+'/90 · резерв тарифа 10')
        quota=store.db.execute('SELECT at,used FROM checko_quota WHERE id=1').fetchone()
        if quota:lines.append('По ответу Checko: '+str(quota[1])+' за сутки сервиса · '+stamp(quota[0]))
    except sqlite3.Error:lines.append('нет данных о расходе')
    saved=store.get('backup_status') or {}
    lines+=['','💾 Копия базы: '+stamp(saved.get('at'))+(' · ошибка создания новой копии' if saved.get('error') else '')]
    return '\n'.join(lines)[:3500]
