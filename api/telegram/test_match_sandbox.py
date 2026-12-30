import os
from unittest import TestCase, mock

from api.telegram import match_sandbox as sandbox
from api.telegram import match_result_input as live


class SandboxTest(TestCase):
    def setUp(self):
        self.body = dict(chatType='private', chatId=123, fromId='123', messageId=7)
        for patch in (mock.patch.dict(os.environ, TG_MATCH_TEST_OWNER_ID='123'),
                      mock.patch.object(sandbox, 'settings', TG_CALLBACK_HMAC_SECRET='dummy')):
            patch.start()
            self.addCleanup(patch.stop)
        queue = mock.patch.object(live.tel_router_client, 'enqueue')
        self.queue = queue.start()
        self.addCleanup(queue.stop)

    def tap(self, code=None):
        self.queue.reset_mock()
        sandbox.dispatch(self.body, code)
        self.queue.assert_called_once()
        method, payload = self.queue.call_args.args
        self.assertEqual(method, 'sendMessage' if code is None else 'editMessageText')
        buttons = {}
        for row in payload['reply_markup']['inline_keyboard']:
            for button in row:
                data = button['callback_data']
                self.assertLessEqual(len(data.encode()), 64)
                self.assertTrue(data.startswith('mrtest|'))
                buttons[data.split('|')[1]] = button['text']
        return buttons, payload['text']

    def test_private_only(self):
        for change in [dict(chatType='group'), dict(fromId='999'), dict(chatId=999), dict(chatType=None)]:
            for code in [None, 'R', 'M0', 'E2n']:
                sandbox.dispatch({**self.body, **change}, code)
        with mock.patch.dict(os.environ, TG_MATCH_TEST_OWNER_ID=''):
            sandbox.dispatch(self.body)
            sandbox.dispatch(self.body, 'R')
        self.queue.assert_not_called()

    def test_edit(self):
        self.assertEqual(set(self.tap()[0]), {'R', 'M0', 'M1'})
        self.assertEqual(set(self.tap('R')[0]), {'M0', 'M1'})
        for choice, count in [('M0', 10), ('M1', 9)]:
            buttons, _ = self.tap(choice)
            self.assertEqual(len(buttons) - 1, count)
            for code, label in buttons.items():
                if code == 'b':
                    continue
                _, result = self.tap(code)
                self.assertIn(label, result)
                if code == 'E2n':
                    self.assertIn('CANCEL / LACK_OF_THIRST', result)
        self.assertEqual(set(self.tap('b')[0]), {'M0', 'M1'})
