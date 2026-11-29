# 교사 급구 방 "/h + 합재양 양식" 메시지를 main(Django)으로 넘기고 답장 — 파싱·명단 반영은 main이 처리(/h 메시지에 답장 /h는 명단에서 빼기)
import logging
import re

import config
import telegram_client

logger = logging.getLogger('tel_router.habjaeyang_cmd')

CMD_RE = re.compile(r'^/h(?:@\S+)?(?:\s|$)')


def is_command(text):
    return bool(CMD_RE.match(text.strip()))


async def handle_command(http_client, message):
    chat_id = (message.get('chat') or {}).get('id')
    if chat_id is None:
        return
    try:
        resp = await http_client.post(
            f'{config.MAIN_SERVER_URL}/internal/telegram/habjaeyang-text',
            json={'text': message.get('text') or '', 'chatId': chat_id, 'messageId': message.get('message_id'),
                  'replyToId': (message.get('reply_to_message') or {}).get('message_id')},
            headers={'Authorization': f'Bearer {config.MAIN_INTERNAL_TELEGRAM_TOKEN}'},
            timeout=20.0,
        )
        text = resp.json().get('message') or '⚠️ 처리 실패'
    except Exception:
        logger.exception('habjaeyang-text call failed')
        text = '🚫 잠시 후 다시 시도해줘. (서버 연결 실패)'
    telegram_client.enqueue('sendMessage', {'chat_id': chat_id, 'text': text,
                                            'reply_to_message_id': message.get('message_id')})
