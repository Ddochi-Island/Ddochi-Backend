# 텔레그램에서 매칭 결과 입력 — 매칭현황판의 "/r_<사랑이 뒤 8자리>" 명령 → 만남 O/X → 결과 버튼 → (사유 버튼 | 날짜 답장) → 저장.
# 교사 입력(/t_)과 같은 탭형 명령 + 합재양 카드와 같은 HMAC 버튼. 저장은 웹 결과입력과 같은 함수(record_*)를 씀.
import datetime
import html
import logging
import re

from django.conf import settings
from django.utils import timezone

from api.telegram import tel_router_client
from api.telegram.callback_hmac import sign_callback_data

logger = logging.getLogger('api.telegram.match_result_input')

ACTION = 'mr'
# 버튼 코드 → (라벨, 결과 코드). 콜백 데이터 64바이트 한도라 한 글자.
RESULTS = [('C', '취소', 'CANCEL'), ('D', '밀림', 'DELAY'), ('U', '비합', 'UNFIT'),
           ('X', '탈락', 'DROPOUT'), ('S', '2차만남', 'SECOND_MEET'), ('W', '상담연결', 'CONSULT_WIN')]
_RESULT_BY_CODE = {c: (label, rc) for c, label, rc in RESULTS}
# 사유가 필요한 결과 — 웹 결과입력(_RESULT_SUB_REASON_MAP)과 같은 사유
SUB_REASONS = {
    'C': [('경계취소', 'BOUNDARY_CANCEL'), ('갈부취소', 'CONFLICT_CANCEL'), ('환경취소', 'ENV_CANCEL'), ('연두취소', 'CONTACT_LOST_CANCEL')],
    'U': [('환경비합', 'ENV_UNFIT'), ('인성비합', 'PERSONALITY_UNFIT'), ('정신질환', 'MENTAL_HEALTH'), ('건강비합', 'HEALTH_UNFIT')],
    'X': [('경계탈락', 'BOUNDARY_DROPOUT'), ('갈부탈락', 'CONFLICT_DROPOUT')],
}
POSTPONE = {'D': '밀림처리', 'S': '2차만남'}
# 밀림 사유 — 밀림을 누르면 먼저 고르고(D1/D2) 그다음 날짜(2026-11-20). 웹 assets.DELAY_REASONS와 같은 순서
DELAY_REASONS = [('섭외자미룸', 'DELAY_RECRUIT_POSTPONE'), ('교사못구함', 'DELAY_NO_TEACHER')]
# 2026-11-25 결과 13개 목록 — 버튼 순서 그대로. 날짜가 필요한 건 (코드, 라벨), 바로 끝나는 건 E번호로 저장
SECOND_TERMS = [('단기', 'SECOND_SHORT'), ('장기', 'SECOND_LONG')]
ENDINGS = [('연락두절', 'CANCEL', 'CONTACT_LOST'), ('갈급부족', 'DROPOUT', 'LACK_OF_THIRST'), ('환경비합', 'UNFIT', 'ENV_UNFIT'),
           ('경계심', 'CANCEL', 'WARINESS'), ('중복섭외', 'CANCEL', 'DUPLICATE_RECRUIT'), ('정신질환', 'UNFIT', 'MENTAL_HEALTH'),
           ('인성비합', 'UNFIT', 'PERSONALITY_UNFIT'), ('병가', 'CANCEL', 'SICK_LEAVE')]
_E = {label: f'E{i + 1}' for i, (label, _, _) in enumerate(ENDINGS)}
FLAT = [('상담연결', 'W'), ('2차만남(단기)', 'S1'), ('2차만남(장기)', 'S2'), ('연락두절', _E['연락두절']), ('갈급부족', _E['갈급부족']),
        ('환경비합', _E['환경비합']), ('밀림(섭외자미룸)', 'D1'), ('밀림(교사못구함)', 'D2'), ('경계심', _E['경계심']),
        ('중복섭외', _E['중복섭외']), ('정신질환', _E['정신질환']), ('인성비합', _E['인성비합']), ('병가', _E['병가'])]
# 날짜 안내 메시지에 박는 꼬리표 — 답장이 오면 tel_router가 이걸로 어느 건인지 알아냄(상태 저장 없이).
# 밀림은 사유 번호까지(D1/D2), 사유 없는 D는 이 변경 전에 보낸 안내 메시지
DATE_TAG_RE = re.compile(r'#r_([0-9A-Fa-f]{8})([DS]\d?)')


def parse_kind(kind):
    """'D'/'S'/'D1'/'D2'/'S1'/'S2' → (POSTPONE 키, 밀림 사유·2차 단기/장기 (라벨, 코드) 또는 None). 모르는 값이면 None."""
    kind = str(kind or '')
    if kind in POSTPONE:
        return kind, None
    reasons = {'D': DELAY_REASONS, 'S': SECOND_TERMS}.get(kind[:1])
    if reasons and len(kind) == 2 and kind[1].isdigit() and 1 <= int(kind[1]) <= len(reasons):
        return kind[0], reasons[int(kind[1]) - 1]
    return None


def _cb(chat_id, short, code):
    return sign_callback_data(settings.TG_CALLBACK_HMAC_SECRET, ACTION, f'{short}.{code}', chat_id)


def _find_open(client, short):
    """뒤 8자리로 사랑이 + 열린(결과 없는) 매칭 시도. 없으면 None."""
    return client.query_one(
        """SELECT s.SARANG_ID, spi.NAME,
                  TO_CHAR(smh.MATCHED_AT, 'MM/DD HH24:MI') AS MT
             FROM SARANG s
             JOIN SARANG_PERSONAL_INFO spi ON spi.PERSONAL_INFO_ID = s.PERSONAL_INFO_ID
             JOIN SARANG_MATCH_HISTORIES smh ON smh.SARANG_ID = s.SARANG_ID AND smh.RESULT IS NULL
            WHERE UPPER(SUBSTR(s.SARANG_ID, -8)) = UPPER(:1) AND s.DELETED_AT IS NULL
            ORDER BY smh.MATCH_DEGREE DESC, smh.ATTEMPT_COUNT DESC
            FETCH FIRST 1 ROWS ONLY""",
        [short],
    )


def _head(row):
    return f"🛡️ <b>{html.escape(row['name'] or '-')}</b> 매칭 결과" + (f" ({row['mt']})" if row['mt'] else '')


_MEET_PROMPT = '만남이 진행됐어?'
_BOTH = {label for label, _, sub in ENDINGS if sub in {
    'ENV_UNFIT', 'WARINESS', 'DUPLICATE_RECRUIT',
    'MENTAL_HEALTH', 'PERSONALITY_UNFIT', 'LACK_OF_THIRST',
}}


def result_options(met):
    for label, code in FLAT:
        if label in _BOTH:
            code += 'm' if met else 'n'
        elif code.startswith('E'):
            if (ENDINGS[int(code[1:]) - 1][1] in _MET) != met:
                continue
        elif (code[0] in ('W', 'S')) != met:
            continue
        yield label, code


def _result_keyboard(chat_id, short, met=None, *, signer=_cb):
    def button(label, code):
        return {'text': label, 'callback_data': signer(chat_id, short, code)}

    if met is None:
        return {'inline_keyboard': [[button('⭕️ 만났어', 'M1'), button('❌ 안 만났어', 'M0')]]}

    buttons = [button(label, code) for label, code in result_options(met)]
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    return {'inline_keyboard': rows + [[button('← 만남 여부 다시 선택', 'b')]]}


def _send(chat_id, text, markup=None, reply_to=None):
    payload = {'chat_id': chat_id, 'text': text, 'parse_mode': 'HTML'}
    if markup is not None:
        payload['reply_markup'] = markup
    if reply_to is not None:
        payload['reply_to_message_id'] = reply_to
    tel_router_client.enqueue('sendMessage', payload)


def _edit(chat_id, message_id, text, markup=None):
    tel_router_client.enqueue('editMessageText', {
        'chat_id': chat_id, 'message_id': message_id, 'text': text, 'parse_mode': 'HTML',
        'reply_markup': markup or {'inline_keyboard': []},
    })


def _last_result(client, short):
    """가장 최근에 입력된 결과(라벨) — 수정 버튼에 보여줌. 없으면 None."""
    r = client.query_one(
        """SELECT s.SARANG_ID, spi.NAME, TO_CHAR(smh.MATCHED_AT, 'MM/DD HH24:MI') AS MT, smh.SUB_REASON, COALESCE(msrc.LABEL, mrc.LABEL) AS LABEL
             FROM SARANG s
             JOIN SARANG_PERSONAL_INFO spi ON spi.PERSONAL_INFO_ID = s.PERSONAL_INFO_ID
             JOIN SARANG_MATCH_HISTORIES smh ON smh.SARANG_ID = s.SARANG_ID AND smh.RESULT IS NOT NULL
             LEFT JOIN MATCH_RESULT_CODES mrc ON mrc.RESULT_CODE = smh.RESULT
             LEFT JOIN MATCH_SUB_REASON_CODES msrc ON msrc.RESULT_CODE = smh.RESULT AND msrc.SUB_CODE = smh.SUB_REASON
            WHERE UPPER(SUBSTR(s.SARANG_ID, -8)) = UPPER(:1) AND s.DELETED_AT IS NULL
            ORDER BY smh.MATCH_DEGREE DESC, smh.ATTEMPT_COUNT DESC FETCH FIRST 1 ROWS ONLY""",
        [short],
    )
    if r and r.get('sub_reason') == 'ENV_CANCEL':
        r = {**r, 'label': '환경비합'}
    return r


_MET = ('UNFIT', 'DROPOUT', 'SECOND_MEET', 'CONSULT_WIN')  # 만남 진행 결과 — 인도잎 투입 O/X를 받음(2026-12-22)
_LEAF_ASK = '\n\n인도잎 투입했어?'


def _leaf_markup(chat_id, short):
    return {'inline_keyboard': [[{'text': '⭕ 투입', 'callback_data': _cb(chat_id, short, 'L1')},
                                 {'text': '❌ 미투입', 'callback_data': _cb(chat_id, short, 'L0')}]]}


def _done(chat_id, message_id, short, text, result):
    """결과 저장 완료 메시지 — 만남 진행 결과면 인도잎 투입 O/X 버튼을 붙임."""
    if result in _MET:
        _edit(chat_id, message_id, text + _LEAF_ASK, _leaf_markup(chat_id, short))
    else:
        _edit(chat_id, message_id, text)


def _edit_button(chat_id, short, label):
    return [{'text': f'✏️ 직전 결과({label}) 수정', 'callback_data': _cb(chat_id, short, 'R')}]


def start(client, short, chat_id, reply_to=None):
    """/r_ 명령 — 결과 고르는 버튼 메시지를 보냄. 이미 입력된 결과가 있으면 '직전 결과 수정' 버튼도(2026-11-27)."""
    short = short.upper()
    row, last = _find_open(client, short), _last_result(client, short)
    if not row and not last:
        _send(chat_id, '⚠️ 결과를 넣을 매칭 일정을 못 찾았어(잘못된 링크일 수 있어)', reply_to=reply_to)
        return
    if not row:  # 결과가 다 들어간 사람 — 수정만
        _send(chat_id, _head(last) + f"\n이미 <b>{html.escape(last['label'] or '-')}</b>(으)로 입력돼 있어",
              {'inline_keyboard': [_edit_button(chat_id, short, last['label'] or '-')]}, reply_to)
        return
    markup = _result_keyboard(chat_id, short)
    if last:
        markup['inline_keyboard'].append(_edit_button(chat_id, short, last['label'] or '-'))
    _send(chat_id, _head(row) + '\n' + _MEET_PROMPT, markup, reply_to)


def handle_callback(client, args, chat_id, message_id, actor_resolver, telegram_id=None):
    """버튼 탭 — 만남(⭕️) 결과인데 교사가 없으면 저장 안 하고 교사 먼저 입력하라고(결과 버튼은 그대로 다시)."""
    from api.views.assets import TeacherRequired
    from api.telegram.final_report_gate import ApprovalPending

    try:
        return _handle_callback(client, args, chat_id, message_id, actor_resolver, telegram_id)
    except ApprovalPending as e:
        _edit(chat_id, message_id, '📝 ' + str(e))
        return {'toast': '취합방에 재가 요청을 올렸어'}
    except TeacherRequired:
        short = str(args or '').partition('.')[0]
        row = _find_open(client, short)
        _edit(chat_id, message_id, (_head(row) + '\n' if row else '') + _NEED_TEACHER, _result_keyboard(chat_id, short))
        return {'toast': '교사 먼저 입력해줘'}


_NEED_TEACHER = '⚠️ 교사가 아직 입력 안 됐어. 교사를 먼저 입력하고 결과를 골라줘\n예) <code>/t 섭외자이름 교사이름</code>'


def _handle_callback(client, args, chat_id, message_id, actor_resolver, telegram_id=None):
    """버튼 탭. args = '<short>.<code>' — code: 상담연결 W, 2차 단기/장기 S1/S2, 밀림 D1/D2, 끝(E1~E8), 미정(S10/S20/D10/D20), 뒤로(b).
    옛 버튼(C/U/X·C1/U2…·D·S·S0)도 그대로 받음."""
    from api.views.assets import met_result, record_match_result, record_postpone, reopen_last_result  # 순환 import 회피
    from api.telegram.final_report_gate import hold_fn

    short, _, code = str(args or '').partition('.')
    if code in ('L1', 'L0'):  # 인도잎 투입 O/X — 결과가 이미 들어간 뒤라 열린 시도 대신 직전 결과로 찾음
        from api.views.assets import set_guide_leaf
        last = _last_result(client, short)
        if not last or not set_guide_leaf(client, last['sarang_id'], code == 'L1'):
            _edit(chat_id, message_id, '⚠️ 인도잎을 기록할 만남 결과가 없어')
            return {'toast': '만남 결과가 없어'}
        mark = '⭕ 투입' if code == 'L1' else '❌ 미투입'
        _edit(chat_id, message_id, f"✅ {_head(last)}\n→ {html.escape(last['label'] or '-')} 입력 완료\n인도잎 {mark}",
              _leaf_markup(chat_id, short))  # 잘못 눌렀으면 다시 고를 수 있게 버튼은 남김
        return {'toast': f'인도잎 {mark} 저장'}
    if code == 'R':  # 직전 결과 수정 — 되돌리고 결과 버튼을 다시 보여줌
        last = _last_result(client, short)
        if not last:
            _edit(chat_id, message_id, '⚠️ 수정할 결과가 없어')
            return {'toast': '수정할 결과가 없어'}
        hold_fn(client, last['sarang_id'], telegram_id, '매칭 결과 수정', 'reopen_last_result', [last['sarang_id']])
        from api.telegram.match_alerts import member_name
        reopen_last_result(client, last['sarang_id'], member_name(client, telegram_id=telegram_id))
        row = _find_open(client, short)
        _edit(chat_id, message_id, _head(row) + f"\n✏️ {html.escape(last['label'] or '-')} 결과를 지웠어. 만남이 진행됐어?",
              _result_keyboard(chat_id, short))
        return {'toast': None}
    row = _find_open(client, short)
    if not row:
        _edit(chat_id, message_id, '⚠️ 이미 결과가 들어갔거나 일정이 없어')
        return {'toast': '이미 처리됐어'}
    head = _head(row)

    if code == 'b':
        _edit(chat_id, message_id, head + '\n' + _MEET_PROMPT, _result_keyboard(chat_id, short))
        return {'toast': None}

    if code in ('M1', 'M0'):
        met = code == 'M1'
        title = '⭕️ 만남 진행' if met else '❌ 만남 미진행'
        _edit(chat_id, message_id, f'{head}\n{title} · 사유/결과를 골라줘',
              _result_keyboard(chat_id, short, met))
        return {'toast': None}

    if code == 'W':
        hold_fn(client, row['sarang_id'], telegram_id, '매칭 결과 입력(상담연결)', 'record_match_result', [row['sarang_id'], 'CONSULT_WIN', None])
        record_match_result(client, row['sarang_id'], 'CONSULT_WIN', None)
        _done(chat_id, message_id, short, f'✅ {head}\n→ 상담연결 입력 완료', 'CONSULT_WIN')
        return {'toast': '상담연결 입력 완료'}

    ending = re.fullmatch(r'E(\d+)([mn]?)', code)
    if ending and 1 <= int(ending[1]) <= len(ENDINGS):
        label, result, sub = ENDINGS[int(ending[1]) - 1]
        if label in _BOTH and not ending[2]:  # 경계심·중복섭외·정신질환·인성비합은 만났는지 먼저(2026-11-25) — ⭕️/❌ 구분
            back = {'text': '← 뒤로', 'callback_data': _cb(chat_id, short, 'b')}
            btns = [{'text': '만났어 ⭕️', 'callback_data': _cb(chat_id, short, f'{code}m')},
                    {'text': '안 만났어 ❌', 'callback_data': _cb(chat_id, short, f'{code}n')}]
            _edit(chat_id, message_id, f'{head}\n{label} — 섭외자를 만났어?', {'inline_keyboard': [btns, [back]]})
            return {'toast': None}
        if ending[2]:
            result, sub = met_result(label, ending[2] == 'm')
        shown = label + {'m': '(만남)', 'n': '(안 만남)'}.get(ending[2], '')
        hold_fn(client, row['sarang_id'], telegram_id, f'매칭 결과 입력({shown})', 'record_match_result', [row['sarang_id'], result, sub])
        record_match_result(client, row['sarang_id'], result, sub)
        _done(chat_id, message_id, short, f'✅ {head}\n→ {shown} 입력 완료', result)
        return {'toast': f'{shown} 입력 완료'}

    if code in SUB_REASONS:  # 사유 고르기 — 13개 목록 전에 보낸 버튼(C/U/X)
        back = {'text': '← 뒤로', 'callback_data': _cb(chat_id, short, 'b')}
        btns = [{'text': label, 'callback_data': _cb(chat_id, short, f'{code}{i + 1}')} for i, (label, _) in enumerate(SUB_REASONS[code])]
        rows = [btns[i:i + 2] for i in range(0, len(btns), 2)] + [[back]]
        _edit(chat_id, message_id, f"{head}\n{_RESULT_BY_CODE[code][0]} 사유를 골라줘", {'inline_keyboard': rows})
        return {'toast': None}

    if len(code) >= 2 and code[0] in SUB_REASONS and code[1:].isdigit():
        reasons = SUB_REASONS[code[0]]
        idx = int(code[1:]) - 1
        if not 0 <= idx < len(reasons):
            return {'toast': '⚠️ 알 수 없는 사유'}
        label, sub = reasons[idx]
        hold_fn(client, row['sarang_id'], telegram_id, f'매칭 결과 입력({label})', 'record_match_result',
                [row['sarang_id'], _RESULT_BY_CODE[code[0]][1], sub])
        record_match_result(client, row['sarang_id'], _RESULT_BY_CODE[code[0]][1], sub)
        _done(chat_id, message_id, short, f'✅ {head}\n→ {label} 입력 완료', _RESULT_BY_CODE[code[0]][1])
        return {'toast': f'{label} 입력 완료'}

    if code == 'D':  # 밀림 — 사유 먼저
        back = {'text': '← 뒤로', 'callback_data': _cb(chat_id, short, 'b')}
        btns = [{'text': label, 'callback_data': _cb(chat_id, short, f'D{i + 1}')} for i, (label, _) in enumerate(DELAY_REASONS)]
        _edit(chat_id, message_id, f'{head}\n밀림 사유를 골라줘', {'inline_keyboard': [btns, [back]]})
        return {'toast': None}

    kind = parse_kind(code)
    if kind:  # 날짜 안내(2차만남 S, 밀림 사유 고른 뒤 D1/D2) — 답장으로 받음
        back = {'text': '← 뒤로', 'callback_data': _cb(chat_id, short, 'b')}
        undecided = {'text': '날짜 미정', 'callback_data': _cb(chat_id, short, f'{code}0')}
        label = _RESULT_BY_CODE[kind[0]][0] + (f'({kind[1][0]})' if kind[1] else '')
        _edit(chat_id, message_id,
              f"{head}\n{label} — 다음 만남 날짜를 <b>이 메시지에 답장</b>으로 보내줘\n예) <code>10/12 19:00</code>\n#r_{short}{code}",
              {'inline_keyboard': [[undecided, back]]})
        return {'toast': '날짜를 답장으로 보내줘'}

    if code.endswith('0') and parse_kind(code[:-1]):  # 날짜 미정(S0, D10/D20, 옛 버튼 D0)
        base, reason = parse_kind(code[:-1])
        actor = actor_resolver(client, row['sarang_id'])
        label = _RESULT_BY_CODE[base][0] + (f'({reason[0]})' if reason else '')
        sub_reason = reason[1] if reason else None
        hold_fn(client, row['sarang_id'], telegram_id, f'{label} 입력(날짜 미정)', 'record_postpone',
                [row['sarang_id'], POSTPONE[base], '미정', actor, '', sub_reason])
        record_postpone(client, row['sarang_id'], POSTPONE[base], '미정', actor, sub_reason=sub_reason)
        _done(chat_id, message_id, short, f'✅ {head}\n→ {label} (날짜 미정) 입력 완료', _RESULT_BY_CODE[base][1])
        return {'toast': '입력 완료'}

    return {'toast': '⚠️ 알 수 없는 버튼'}


def parse_date(text, today=None):
    """'10/12 19:00', '10.12 7:30', '10-12 19시' → 'YYYY-MM-DD HH:MM'. 올해 기준, 한 달 넘게 지난 날짜면 내년. 못 읽으면 None."""
    m = re.search(r'(\d{1,2})\s*[/.\-월]\s*(\d{1,2})\s*일?\s+(\d{1,2})\s*(?::|시)\s*(\d{1,2})?', str(text or ''))
    if not m:
        return None
    mo, d, h, mi = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4) or 0)
    today = today or timezone.localdate()
    try:
        dt = datetime.datetime(today.year, mo, d, h, mi)
        if dt.date() < today - datetime.timedelta(days=30):
            dt = dt.replace(year=today.year + 1)
    except ValueError:
        return None
    return dt.strftime('%Y-%m-%d %H:%M')


def handle_date_reply(client, short, kind, text, chat_id, reply_to, prompt_message_id, actor_resolver, telegram_id=None):
    """날짜 안내 메시지에 단 답장 — 밀림/2차만남 저장."""
    from api.views.assets import record_postpone

    row = _find_open(client, short)
    if not row:
        _send(chat_id, '⚠️ 이미 결과가 들어갔거나 일정이 없어', reply_to=reply_to)
        return
    when = parse_date(text)
    if not when:
        _send(chat_id, '⚠️ 날짜를 못 읽었어. <code>10/12 19:00</code>처럼 보내줘', reply_to=reply_to)
        return
    base, reason = parse_kind(kind)
    label = _RESULT_BY_CODE[base][0] + (f'({reason[0]})' if reason else '')
    from api.views.assets import PastDelayDate, TeacherRequired, check_delay_date
    try:  # 재가 요청(hold)으로 넘기기 전에 막음 — 지난 날짜 밀림은 반영 안 함(2026-12-26)
        check_delay_date(POSTPONE[base], when)
    except PastDelayDate as e:
        _send(chat_id, f'⚠️ {e}', reply_to=reply_to)
        return
    from api.telegram.final_report_gate import ApprovalPending, hold_fn
    actor, sub_reason = actor_resolver(client, row['sarang_id']), (reason[1] if reason else None)
    try:
        hold_fn(client, row['sarang_id'], telegram_id, f"{label} 입력({when[5:].replace('-', '/')})", 'record_postpone',
                [row['sarang_id'], POSTPONE[base], when, actor, '', sub_reason])
        ok = record_postpone(client, row['sarang_id'], POSTPONE[base], when, actor, sub_reason=sub_reason)
    except ApprovalPending as e:
        _send(chat_id, '📝 ' + str(e), reply_to=reply_to)
        return
    except TeacherRequired:
        _send(chat_id, _NEED_TEACHER, reply_to=reply_to)
        return
    if ok == 'time':  # 같은 날 시간만 바뀐 밀림 — 시간 수정으로
        label = '같은 날이라 시간 수정'
    done = f"✅ {_head(row)}\n→ {label} ({when[5:].replace('-', '/')}) 입력 완료"
    if prompt_message_id:
        _edit(chat_id, prompt_message_id, done)
    if base == 'S':  # 2차만남 — 만남 진행이라 인도잎 투입 O/X도
        _send(chat_id, done + _LEAF_ASK, _leaf_markup(chat_id, short.upper()), reply_to)
    else:
        _send(chat_id, done, reply_to=reply_to)
