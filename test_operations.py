import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock,patch
from control import Store,Controller,TelegramError
from filters import matches_topic
import operations

class OperationsTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/'state.db'
        self.store=Store(self.path,{'categories':{'a':{'title':'Банки','queries':['банк'],'keywords':['банк','суд']}},'targets':[]})
        self.addCleanup(self.store.db.close)
        self.api=Mock();self.c=Controller(self.store,self.api,123)
    def click(self,action,user=123,message_id=None):
        message={'chat':{'id':user,'type':'private'}}
        if message_id:message['message_id']=message_id
        self.c.handle({'callback_query':{'id':'q','from':{'id':user},'data':action,'message':message}})
    def test_shared_filters_any_all_and_exclusions(self):
        topic={'keywords':['банк','СУД']}
        self.assertTrue(matches_topic(topic,'Банк объявил новость'))
        self.assertFalse(matches_topic(dict(topic,match_mode='all'),'банк'))
        self.assertTrue(matches_topic(dict(topic,match_mode='all'),'банк: решение суда'))
        self.assertFalse(matches_topic(dict(topic,excluded_keywords=['РЕКЛАМА']),'Банк: реклама'))
        self.assertFalse(matches_topic({'keywords':[]},'любое'))
    def test_audit_and_group_undo_preserve_delivery_history(self):
        self.store.db.execute('CREATE TABLE sent_test (id INTEGER)');self.store.db.execute('INSERT INTO sent_test VALUES(7)');self.store.db.commit()
        before=self.store.config()
        with self.store.actor_scope(456):
            self.store.put('config',dict(before,news_limit=12));self.store.put('tg_watch',{'public_news':{'categories':['a']}})
        group=operations.history(self.store)[0]['group']
        self.assertEqual(operations.history(self.store)[0]['actor'],456)
        operations.undo(self.store,group,123,123)
        self.assertEqual(self.store.config(),before)
        self.assertIsNone(self.store.get('tg_watch'))
        self.assertEqual(self.store.db.execute('SELECT id FROM sent_test').fetchone()[0],7)
    def test_stale_undo_cannot_overwrite_newer_settings(self):
        with self.store.actor_scope(123):self.store.put('schedule',['08:00'])
        group=operations.history(self.store)[0]['group']
        with self.store.actor_scope(456):self.store.put('schedule',['12:00'])
        with self.assertRaises(ValueError):operations.undo(self.store,group,123,123)
        self.assertEqual(self.store.get('schedule'),['12:00'])
    def test_only_owner_can_undo_access_rights(self):
        with self.store.actor_scope(123):self.store.put('access_admins',{'456':{'name':'Иван'}})
        group=operations.history(self.store)[0]['group']
        with self.assertRaises(ValueError):operations.undo(self.store,group,456,123)
    def test_backup_is_consistent_and_restoreable_without_secrets_files(self):
        self.store.put('schedule',['12:00'])
        filename=operations.backup(self.store)
        with closing(sqlite3.connect(filename)) as db:
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0],'ok')
            self.assertEqual(json.loads(db.execute("SELECT value FROM control WHERE key='schedule'").fetchone()[0]),['12:00'])
        self.assertEqual(Path(filename).parent,self.path.parent/'backups')
    def test_compact_menu_edits_current_card_and_not_modified_does_not_duplicate(self):
        self.api.return_value={'message_id':10}
        self.click('menu',message_id=10)
        self.assertTrue(any(c.args[0]=='editMessageText' for c in self.api.call_args_list))
        def api(method,**kw):
            if method=='editMessageText':raise TelegramError('same',code=400,not_modified=True)
        self.api.reset_mock();self.api.side_effect=api
        self.click('menu',message_id=10)
        self.assertFalse(any(c.args[0]=='sendMessage' for c in self.api.call_args_list))
    def test_deleted_card_falls_back_to_new_message(self):
        def api(method,**kw):
            if method=='editMessageText':raise TelegramError('deleted',code=400)
            return {'message_id':11}
        self.api.side_effect=api;self.click('menu',message_id=10)
        self.assertTrue(any(c.args[0]=='sendMessage' for c in self.api.call_args_list))
    def test_status_uses_cached_quota_and_unknown_not_healthy(self):
        text=operations.status_text(self.store)
        self.assertIn('нет данных',text)
        self.assertIn('Checko',text)
        self.assertIn('Следующий',text)

    def test_filter_ui_is_audited_and_shared_with_telegram(self):
        self.click('filter_mode:a')
        self.click('edit:a:excluded_keywords')
        self.c.handle({'message':{'from':{'id':123},'chat':{'id':123,'type':'private'},'text':'реклама, услуги'}})
        topic=self.store.config()['categories']['a']
        self.assertEqual(topic['match_mode'],'all')
        self.assertEqual(topic['excluded_keywords'],['реклама','услуги'])
        from tgmonitor import post_routes
        config=self.store.config();config['targets']=[{'chat_id':'123','categories':['a']}]
        self.assertEqual(post_routes({'categories':['a']},'Банк: суд и реклама',config),[])
        self.assertEqual(post_routes({'categories':['a']},'Банк: суд',config),[('123',['Банки'])])
        self.assertEqual(operations.history(self.store)[0]['actor'],123)

    def test_ui_undo_is_confirmed_and_cannot_replay(self):
        self.click('filter_mode:a')
        group=operations.history(self.store)[0]['group']
        self.click('audit_prepare:'+group)
        nonce=self.store.get('session')['nonce']
        self.assertEqual(self.store.config()['categories']['a']['match_mode'],'all')
        self.click('audit_apply:'+nonce)
        self.assertNotIn('match_mode',self.store.config()['categories']['a'])
        self.click('audit_apply:'+nonce)
        self.assertNotIn('match_mode',self.store.config()['categories']['a'])

    def test_backup_retention_and_periodic_failure_keeps_last_good_copy(self):
        for _ in range(9):operations.backup(self.store)
        self.assertEqual(len(list((self.path.parent/'backups').glob('*.sqlite3'))),7)
        old=self.store.get('backup_status');old['at']=time.time()-90000;self.store.put('backup_status',old)
        with patch('operations.backup',side_effect=OSError('secret')):operations.maintenance(self.store)
        status=self.store.get('backup_status')
        self.assertTrue(status['error']);self.assertEqual(status['file'],old['file'])
        self.assertNotIn('secret',json.dumps(status))

    def test_backups_are_owner_only_and_no_requests_without_authorization(self):
        self.c.owner=999
        with patch('operations.backup') as make:
            self.click('backup_make')
            make.assert_not_called()
        self.api.reset_mock();self.click('status',user=456)
        self.api.assert_not_called()

    def test_rss_filters_use_same_rules_and_footer_is_removed(self):
        import bot
        import calendar
        from datetime import datetime,timezone
        entries=[{'title':'банк: суд','link':'https://example.org/a','published_parsed':datetime.now(timezone.utc).utctimetuple()},
                 {'title':'банк: суд, реклама','link':'https://example.org/b','published_parsed':datetime.now(timezone.utc).utctimetuple()}]
        config=self.store.config();config['categories']['a'].update(match_mode='all',excluded_keywords=['реклама'])
        with patch('bot.requests.get',return_value=Mock(content=b'feed')),patch('bot.feedparser.parse',return_value=Mock(entries=entries,get=lambda name:False)):
            items=bot.collect_news(config)
        self.assertEqual(len(items),1)
        text=bot.format_digest(items)
        self.assertIn('https://example.org/a',text)
        self.assertNotIn('RSS',text)
        self.assertNotIn('не проверенный',text)

    def test_grouped_delete_can_restore_all_recipient_assignments(self):
        config=self.store.config();config['targets']=[{'chat_id':'456','title':'Иван','categories':['a']}];self.store.put('config',config)
        self.store.put('fed_watch',{'inn':{'targets':['456']}})
        self.store.put('tg_watch',{'public_news':{'targets':['456']}})
        self.click('deltarget:456');self.click('deltarget_confirm:'+self.store.get('session')['nonce'])
        group=operations.history(self.store)[0]['group']
        operations.undo(self.store,group,123,123)
        self.assertEqual(self.store.config()['targets'][0]['chat_id'],'456')
        self.assertEqual(self.store.get('fed_watch')['inn']['targets'],['456'])
        self.assertEqual(self.store.get('tg_watch')['public_news']['targets'],['456'])

    def test_existing_database_upgrades_without_changing_configuration(self):
        path=Path(self.tmp.name)/'old.db'
        initial={'categories':{'old':{'queries':['q'],'keywords':['банк']}},'targets':[]}
        with closing(sqlite3.connect(path)) as db:
            db.execute('CREATE TABLE control (key TEXT PRIMARY KEY,value TEXT NOT NULL)')
            db.execute('INSERT INTO control VALUES(?,?)',('config',json.dumps(initial)));db.commit()
        upgraded=Store(path,{})
        try:
            self.assertEqual(upgraded.config(),initial)
            self.assertEqual(operations.history(upgraded),[])
            self.assertTrue(matches_topic(upgraded.config()['categories']['old'],'БАНК'))
        finally:upgraded.db.close()

    def test_filters_reject_invalid_types_and_rss_errors_are_visible(self):
        from filters import validate_filters
        for topic in ({'match_mode':'bad'},{'excluded_keywords':'слово'},{'excluded_keywords':[None]}):
            with self.assertRaises(ValueError):validate_filters(topic)
        import bot,requests
        report=Mock()
        with patch('bot.requests.get',side_effect=requests.ConnectionError('hidden')):
            self.assertEqual(bot.collect_news(self.store.config(),diagnostics=report),[])
        self.assertEqual(report.call_args.args[0]['failed'],1)
        self.assertEqual(report.call_args.args[0]['ok'],0)

    def test_menu_edit_not_modified_api_flag_does_not_expose_description(self):
        from control import Telegram
        response=Mock(status_code=400,json=lambda:{'ok':False,'error_code':400,'description':'Bad Request: message is not modified SECRET'})
        with patch('control.requests.post',return_value=response):
            with self.assertRaises(TelegramError) as error:Telegram('hidden')('editMessageText')
        self.assertTrue(error.exception.not_modified)
        self.assertNotIn('SECRET',str(error.exception))

    def test_explicit_command_opens_fresh_panel_at_bottom(self):
        self.store.put('panel_message_id',10)
        self.api.return_value={'message_id':11}
        self.c.handle({'message':{'from':{'id':123},'chat':{'id':123,'type':'private'},'text':'/start'}})
        self.assertFalse(any(c.args[0]=='editMessageText' for c in self.api.call_args_list))
        self.assertEqual(self.store.get('panel_message_id'),11)

    def test_undo_cannot_replay_after_a_new_action_coincidentally_matches(self):
        with self.store.actor_scope(123):self.store.put('schedule',['12:00'])
        group=operations.history(self.store)[0]['group']
        operations.undo(self.store,group,123,123)
        with self.store.actor_scope(123):self.store.put('schedule',['12:00'])
        with self.assertRaisesRegex(ValueError,'уже отменено'):operations.undo(self.store,group,123,123)

    def test_callback_is_not_overridden_by_slash_in_old_panel_text(self):
        self.c.handle({'callback_query':{'id':'q','from':{'id':123},'data':'targets',
            'message':{'chat':{'id':123,'type':'private'},'text':'/start'}}})
        self.assertIn('Получатели рассылки',self.api.call_args.kwargs['text'])
