"""Offline regression tests. Never use live feeds, API keys or production files."""
import os
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch, Mock

import generate_digest as g


class Regression(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(tmp.name)
        self.enterContext(patch.object(g.requests.sessions.Session, 'request',
                                       side_effect=AssertionError('network')))
        self.enterContext(patch.multiple(g, CHANNELS={'bankrollo': g.CHANNELS['bankrollo']},
                                         ERRORS=[], OPENROUTER_API_KEY='offline', IMAGES_ENABLED=False,
                                         log=Mock(), fetch_source=Mock(return_value=None),
                                         fetch_history=Mock(return_value=[])))
        self.today = g.datetime.now(g.MSK).date()
        self.day = (self.today - g.timedelta(days=1)).isoformat()
        self.cut = self.today - g.timedelta(days=30)
        self.guid = 'digest-bankrollo-' + self.day
        self.feed = Path('feed_bankrollo.xml')
        self.rows = {i:dict(channel='bankrollo', link=f'https://t.me/bankrollo/{i}',
                            msgid=i, text=f'Цена товара составила {i} рублей.',
                            date=self.day, ts=self.day+'T10:00:00+00:00') for i in range(1,10)}

    def build(self):
        g.build_digest_for_date(self.rows, self.day, self.cut, g.load_digest_state())

    def test_partial_resume_and_late(self):
        yes = '📌 Установлена новая цена.'
        with patch.object(g, '_summarize_chunk', side_effect=[[yes]+[None]*7,None]):
            self.build()
        state = g.load_digest_state()[self.guid]
        self.assertEqual(len(state), 8)
        self.assertEqual(list(state.values()).count(None), 7)
        self.assertFalse(self.feed.exists())
        with patch.object(g, '_summarize_chunk', return_value=[yes]) as fn:
            self.build()
            self.build()
            fn.assert_called_once()
            self.assertEqual([p['msgid'] for p in fn.call_args.args[0]], [9])
            self.rows[10] = dict(self.rows[1],msgid=10,link='https://t.me/bankrollo/10',
                                 text='Дополнительный факт о рынке.')
            self.build()
        items = g.load_existing_items(self.feed,self.cut,'')
        self.assertEqual([p['guid'] for p in items],[self.guid])
        self.assertEqual(items[0]['description'].count('Ссылка'),3)

    def test_interruption(self):
        with patch.object(g, '_summarize_chunk', side_effect=[[None]*8,RuntimeError()]):
            with self.assertRaises(RuntimeError):
                self.build()
        self.assertEqual(len(g.load_digest_state()[self.guid]),8)

    def test_timeout(self):
        with patch.object(g.time,'monotonic',side_effect=[g._RUN_STARTED,g._RUN_STARTED+600]), \
             patch.object(g,'_summarize_chunk',return_value=[None]*8):
            self.assertEqual(g.summarize_batch(list(self.rows.values()),''), [None]*8)

    def test_history_midnight_and_storage_before_filter(self):
        d = (self.today - g.timedelta(days=2)).isoformat()
        page = ''.join(f'<div class="tgme_widget_message" data-post="bankrollo/{i}">'
                       f'<a class="tgme_widget_message_date"><time datetime="{d}T{t}:00Z"></time></a>'
                       f'<div class="tgme_widget_message_bubble">{body}</div></div>'
                       for i,t,body in [(1,'20:59',''),(2,'21:00','<div class="tgme_widget_message_text">Лотерея без выигрыша</div>')])
        entries = g.parse_history_page(page,'bankrollo')
        g.fetch_history.return_value = entries+[dict(entries[1],link='https://t.me/bankrollo/3'),
                                                dict(link='https://t.me/bankrollo/4')]
        g.collect_posts()
        a = g.load_archive()
        self.assertEqual(len(a),3)
        self.assertTrue(a['bankrollo:1']['technical'])
        self.assertEqual(a['bankrollo:1']['date'],d)
        self.assertEqual(a['bankrollo:2']['date'],self.day)
        self.assertEqual(a['bankrollo:3']['text'],a['bankrollo:2']['text'])

    def test_corruption(self):
        for value in ('{','[]','{}','{"x":{}}'):
            g.ARCHIVE_PATH.write_text(value)
            with self.assertRaises(ValueError):
                g.collect_posts()
            self.assertEqual(g.ARCHIVE_PATH.read_text(),value)

    def test_bad_xml(self):
        self.feed.write_text('<rss>')
        with self.assertRaises(g.ET.ParseError):
            self.build()
        self.assertEqual(self.feed.read_text(),'<rss>')

    def test_all_skip(self):
        answer = Mock(status_code=200)
        answer.json.return_value = {'choices':[{'message':{'content':'["SKIP","SKIP","SKIP"]'}}]}
        with patch.object(g,'get_models',return_value=['offline']),patch.object(g,'_call_openrouter',return_value=answer):
            self.assertEqual(g._summarize_chunk(list(self.rows.values())[:3],''), [None]*3)

    def test_no_unfiltered_fallback(self):
        with patch.object(g,'OPENROUTER_API_KEY',''):
            self.build()
        self.assertFalse(self.feed.exists())
        self.assertEqual(g.load_digest_state()[self.guid],{})

    def test_new_facts(self):
        self.assertNotEqual(g.text_fingerprint('а'*300+'1'),g.text_fingerprint('а'*300+'2'))
        for s in ('Курс доллара вырос на 35%','Авиабилеты подорожали','Росстат сообщил об инфляции'):
            self.assertFalse(g.keyword_excluded(s,'',g.CHANNELS['bankrollo']))

    def test_keep_linked_old_page(self):
        old = g.POSTS_DIR/'bankrollo'/'2001-01-01.html'
        old.parent.mkdir(parents=True)
        old.write_text('old')
        self.feed.write_text('https://example.test/'+old.as_posix()+'#p5')
        g.prune_old_pages()
        self.assertTrue(old.exists())
        self.feed.write_text('updated')
        g.prune_old_pages()
        self.assertFalse(old.exists())
