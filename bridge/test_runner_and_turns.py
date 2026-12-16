import json, sqlite3, threading, unittest
from unittest.mock import patch
import background as b
import context_store as c
import dispatcher
import runner
import shadow


class RunnerAndTurnsTests(unittest.TestCase):
    def test_codex_options(self):
        self.assertEqual(runner.group_config.codex_options({}), [])
        self.assertEqual(runner.group_config.codex_options(dict(model="gpt-6.3-astra", effort="medium")),
                         ["-m", "gpt-6.3-astra", "-c", 'model_reasoning_effort="medium"'])

    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        c.setup(self.db)
        shadow.setup(self.db)
        b.setup(self.db)
        self.start = self.db.execute('SELECT enabled_ms FROM context_settings').fetchone()[0]

    def tearDown(self):
        self.db.close()

    def test_native_multiturn_alternation_and_prefix_stability(self):
        s1 = c.archive(self.db, c.PILOT, dict(id='om_1', sender='ou_example_6', sender_type='user', time=str(self.start), type='text', text='你好呀'))
        self.db.execute('INSERT INTO send_receipts VALUES (?,?,?,?)', ('om_b1', 'om_1', '{"text":"在呢，咋啦"}', self.start / 1000 + 5))
        s2 = c.archive(self.db, c.PILOT, dict(id='om_2', sender='ou_example_8', sender_type='user', time=str(self.start + 15000), type='text', text='聊点正事'))
        j1 = b.enqueue(self.db, 'mt-1', 'at', {'text': 'hi'}, s2, 'om_2')
        sys1, turns1, _ = b.build_conversation(self.db, dict(self.db.execute('SELECT * FROM bg_jobs WHERE id=?', (j1,)).fetchone()))

        self.assertEqual([t['role'] for t in turns1], ['user', 'assistant', 'user'])
        self.assertIn('owner: "你好呀"', turns1[0]['content'])
        self.assertIn('在呢，咋啦', turns1[1]['content'])
        self.assertIn('成员甲: "聊点正事"', turns1[2]['content'])

        # Append a new user message: system + earlier turns must stay byte-for-byte identical.
        s3 = c.archive(self.db, c.PILOT, dict(id='om_3', sender='ou_example_8', sender_type='user', time=str(self.start + 25000), type='text', text='补一句'))
        j2 = b.enqueue(self.db, 'mt-2', 'at', {'text': 'hi2'}, s3, 'om_3')
        sys2, turns2, _ = b.build_conversation(self.db, dict(self.db.execute('SELECT * FROM bg_jobs WHERE id=?', (j2,)).fetchone()))
        self.assertEqual(sys1, sys2)
        self.assertEqual(turns1[:2], turns2[:2])

    def test_anthropic_runner_sets_cache_breakpoints_and_reads_usage(self):
        captured = {}

        def fake_post(url, headers, body, timeout):
            captured['url'] = url
            captured['body'] = body
            return {
                'content': [{'type': 'tool_use', 'name': 'emit_turn', 'input': {'summary': 'ok'}}],
                'usage': {'input_tokens': 100, 'cache_creation_input_tokens': 50, 'cache_read_input_tokens': 850, 'output_tokens': 20},
            }

        with patch.object(runner, '_http_post_json', side_effect=fake_post):
            data, usage = runner.run_json(
                'SYS',
                [{'role': 'user', 'content': 'u1'}, {'role': 'assistant', 'content': 'a1'}, {'role': 'user', 'content': 'u2'}],
                {'type': 'object'},
                threading.Event(),
                config={'backend': 'anthropic_http', 'api_key': 'test-key'},
            )
        self.assertEqual(data, {'summary': 'ok'})
        self.assertEqual(usage['input_tokens'], 1000)
        self.assertEqual(usage['cached_input_tokens'], 850)
        self.assertEqual(captured['body']['system'][0]['cache_control'], {'type': 'ephemeral'})
        self.assertEqual(captured['body']['messages'][1]['content'][0]['cache_control'], {'type': 'ephemeral'})

    def test_shadow_low_signal_filter_and_exact_wake_delay(self):
        self.assertIsNone(shadow.next_wake_delay(self.db, 100))
        s1 = c.archive(self.db, c.PILOT, dict(id='om_ls', sender='ou_test', sender_type='user', time=str(self.start), type='text', text='收到'))
        shadow.observe(self.db, s1, False, now=100, text='收到')
        self.assertIsNone(shadow.next_wake_delay(self.db, 100))

        # Substantive message schedules exact 45s cold delay.
        s2 = c.archive(self.db, c.PILOT, dict(id='om_real', sender='ou_test', sender_type='user', time=str(self.start + 1000), type='text', text='明天几点开会'))
        shadow.observe(self.db, s2, False, now=100, text='明天几点开会')
        self.assertAlmostEqual(shadow.next_wake_delay(self.db, 110), 35.0)

        # In hot window, low-signal acknowledgement IS observed and delay drops to 8s.
        self.db.execute('INSERT INTO send_receipts VALUES (?,?,?,?)', ('om_bot', 'om_real', '{"text":"十点"}', 120))
        s3 = c.archive(self.db, c.PILOT, dict(id='om_ok', sender='ou_test', sender_type='user', time=str(self.start + 2000), type='text', text='好的'))
        shadow.observe(self.db, s3, False, now=125, text='好的')
        self.assertAlmostEqual(shadow.next_wake_delay(self.db, 127), 6.0)

    def test_dispatcher_unknown_backend_rejected(self):
        with self.assertRaises(ValueError):
            dispatcher.dispatch('hi', '.', config='nonexistent')


if __name__ == '__main__':
    unittest.main()
