import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock,patch
from control import Store,Controller
from access import ScopedStore
from tgmonitor import post_routes

def config():
    return {'categories':{'a':{'title':'Банки','queries':['банк'],'keywords':['банк']},
                          'b':{'title':'Торги','queries':['торги'],'keywords':['торги']}},
            'targets':[{'chat_id':'123','title':'Иван','categories':['a']},
                       {'chat_id':'456','title':'Анна','categories':['b']}]}

class SubscriptionTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.store=Store(Path(self.tmp.name)/'s.db',config());self.addCleanup(self.store.db.close)
        self.api=Mock();self.c=Controller(self.store,self.api,123)
    def click(self,action,user=123):
        self.c.handle({'callback_query':{'id':'q','from':{'id':user},'data':action,
          'message':{'chat':{'id':user,'type':'private'}}}})
    def test_existing_topic_keywords_and_recipient_subscriptions_route_posts(self):
        watch={'username':'public_news','categories':['a','b'],'keywords':['ДРУГОЕ'],'targets':['999']}
        self.assertEqual(post_routes(watch,'БАНК объявил торги',self.store.config()),[('123',['Банки']),('456',['Торги'])])
        changed=self.store.config();changed['categories']['a']['keywords']=['залог']
        self.assertEqual(post_routes(watch,'банк',changed),[])
    def test_overlapping_topics_send_one_post_per_person(self):
        c=self.store.config();c['targets'][0]['categories']=['a','b']
        self.assertEqual(post_routes({'categories':['a','b']},'банк, торги',c)[0],('123',['Банки','Торги']))
    def test_legacy_channels_do_not_silently_broaden_audience(self):
        self.assertEqual(post_routes({'keywords':[],'targets':['123']},'банк',self.store.config()),[])
    def test_bulk_assignment_requires_confirmation_and_covers_future_topics(self):
        self.click('targets_all')
        self.assertEqual(self.store.config()['targets'][0]['categories'],['a'])
        nonce=self.store.get('session')['nonce']
        with patch('control.validate_target'):
            self.click('targets_all_apply:'+nonce)
        c=self.store.config();c['categories']['c']={'title':'Новое','queries':['q'],'keywords':['k']};self.store.put('config',c)
        self.assertTrue(all(t['categories']==['a','b','c'] for t in self.store.config()['targets']))
        self.assertEqual(ScopedStore(self.store,456).config()['targets'][0]['categories'],['a','b','c'])
    def test_failed_bulk_validation_is_atomic(self):
        old=self.store.config();self.click('targets_all');nonce=self.store.get('session')['nonce']
        with patch('control.validate_target',side_effect=[None,ValueError('no permission')]):
            self.click('targets_all_apply:'+nonce)
        self.assertEqual(self.store.config(),old)
    def test_unsubscribing_one_topic_stops_automatic_all_topics(self):
        c=self.store.config();c['targets'][0]['all_categories']=True;self.store.put('config',c)
        self.click('toggle:a:123')
        self.assertEqual(self.store.config()['targets'][0]['categories'],['b'])
        self.assertFalse(self.store.config()['targets'][0].get('all_categories',False))
    def test_remove_recipient_confirmed_and_detached_from_all_sources(self):
        self.store.put('fed_watch',{'inn':{'targets':['123','456']}})
        self.store.put('tg_watch',{'public_news':{'targets':['123','456'],'categories':['a']}})
        self.click('deltarget:123')
        self.assertEqual(len(self.store.config()['targets']),2)
        self.click('deltarget_confirm:'+self.store.get('session')['nonce'])
        self.assertEqual([t['chat_id'] for t in self.store.config()['targets']],['456'])
        self.assertEqual(self.store.get('fed_watch')['inn']['targets'],['456'])
        self.assertEqual(self.store.get('tg_watch')['public_news']['targets'],['456'])
    def test_unauthorized_bulk_and_stale_confirmation(self):
        self.click('targets_all',999);self.assertIsNone(self.store.get('session'))
        self.click('targets_all');nonce=self.store.get('session')['nonce']
        c=self.store.config();c['targets'].pop();self.store.put('config',c)
        self.click('targets_all_apply:'+nonce)
        self.assertEqual(self.store.config()['targets'][0]['categories'],['a'])

    def test_channel_checkbox_uses_existing_topics_and_preserves_legacy_data(self):
        legacy={'username':'public_news','generation':'keep','keywords':['старое'],'targets':['123']}
        self.store.put('tg_watch',{'public_news':legacy})
        self.click('tg_topics:public_news')
        self.click('tg_topic:public_news:a')
        watch=self.store.get('tg_watch')['public_news']
        self.assertEqual(watch['categories'],['a'])
        self.assertEqual(watch['keywords'],['старое'])
        self.assertEqual(watch['generation'],'keep')
        self.assertEqual(post_routes(watch,'Банк',self.store.config()),[('123',['Банки'])])

    def test_cancelled_removal_cannot_be_confirmed_with_old_button(self):
        self.click('deltarget:123');nonce=self.store.get('session')['nonce']
        self.click('recipient_card:123')
        self.click('deltarget_confirm:'+nonce)
        self.assertEqual(len(self.store.config()['targets']),2)

    def test_source_all_topics_and_subscriber_all_topics_include_future_topic(self):
        c=self.store.config();c['targets'][0]['all_categories']=True
        c['categories']['c']={'title':'Залоги','queries':['q'],'keywords':['залог']}
        self.assertEqual(post_routes({'all_categories':True},'залог',c),[('123',['Залоги'])])

    def test_menus_are_valid_single_message_keyboards_with_pagination(self):
        c=self.store.config()
        c['targets']=[{'chat_id':str(i),'title':'Человек '+str(i),'categories':[]} for i in range(1,21)]
        self.store.put('config',c)
        self.store.put('tg_watch',{'public_news':{'username':'public_news','categories':['a']}})
        for action in ('menu','topics','targets','targets_page:1','recipient_card:1','recipient_topics:1','assign:a','assign:a:1','tg_menu','tg_list','tg_card:public_news','tg_topics:public_news'):
            self.api.reset_mock();self.click(action)
            messages=[call for call in self.api.call_args_list if call.args[0]=='sendMessage']
            self.assertEqual(len(messages),1,action)
            for row in messages[0].kwargs['reply_markup']['inline_keyboard']:
                self.assertIsInstance(row,list)
                for button in row:
                    self.assertIsInstance(button['text'],str)
                    self.assertLessEqual(len(button['callback_data'].encode('utf-8')),64)
            self.assertLess(len(messages[0].kwargs['text'].encode('utf-16-le'))//2,4096)
        self.click('targets_page:1')
        callbacks=[b['callback_data'] for row in self.api.call_args.kwargs['reply_markup']['inline_keyboard'] for b in row]
        self.assertIn('recipient_card:9',callbacks)
        self.assertNotIn('recipient_card:1',callbacks)
