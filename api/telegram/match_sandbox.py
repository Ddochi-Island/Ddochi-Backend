"""Private /r_test. All state lives in signed buttons, never in match records."""
import os
import re

from django.conf import settings

from api.telegram import match_result_input as live
from api.telegram.callback_hmac import sign_callback_data

ACTION = 'mrtest'
HEAD = '🧪 테스트 전용 · 가상 만남 · 운영 기록 변경 없음'


def _sign(chat_id, short, code):
    return sign_callback_data(settings.TG_CALLBACK_HMAC_SECRET, ACTION, code, chat_id)


def _button(chat_id, label, code):
    return {'text': label, 'callback_data': _sign(chat_id, None, code)}


def dispatch(body, code=None):
    owner = os.environ.get('TG_MATCH_TEST_OWNER_ID', '').strip()
    chat = body.get('chatId')
    if (not re.fullmatch(r'[1-9][0-9]{0,18}', owner) or body.get('chatType') != 'private'
            or type(chat) is not int or str(chat) != owner or body.get('fromId') != owner):
        return {'toast': None}

    def question():
        return live._result_keyboard(chat, '', signer=_sign)

    def edit(text, keyboard):
        live._edit(chat, body['messageId'], HEAD + '\n' + text, keyboard)

    if code is None:
        markup = question()
        markup['inline_keyboard'].append([_button(chat, '✏️ 직전 결과(연습) 수정', 'R')])
        live._send(chat, HEAD + '\n' + live._MEET_PROMPT, markup)
    elif code in ('b', 'R'):
        prefix = '✏️ 가상 결과 수정 · ' if code == 'R' else ''
        edit(prefix + live._MEET_PROMPT, question())
    elif code in ('M0', 'M1'):
        met = code == 'M1'
        title = '⭕️ 만남 진행' if met else '❌ 만남 미진행'
        edit(f'{title} · 사유/결과를 골라줘', live._result_keyboard(chat, '', met, signer=_sign))
    else:
        from api.views.assets import met_result
        for met in (True, False):
            label = {c: name for name, c in live.result_options(met)}.get(code)
            if label:
                break
        else:
            return {'toast': '새 테스트 카드를 열어줘'}
        if code.startswith('E'):
            result, sub = met_result(label, met)
        elif code == 'W':
            result, sub = live._RESULT_BY_CODE[code][1], None
        else:
            base, reason = live.parse_kind(code)
            result, sub = live._RESULT_BY_CODE[base][1], reason[1]
        mark = '⭕️' if met else '❌'
        edit(f'{mark} {label}\n예상 코드: {result} / {sub or "—"}',
             {'inline_keyboard': [[_button(chat, '처음부터 다시', 'b'),
                                   _button(chat, '직전 결과 수정', 'R')]]})
    return {'toast': None}
