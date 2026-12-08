# 최종보고 취합 — 매일 21:30 전도팀장 방([완료])과 지역장 방([최종 완료]·[시트 완료])에 지역별 현황, 누른 칸은 ⭕️(2026-12-02, 지역장 2026-12-09)
import html
import logging
import uuid

from django.conf import settings
from django.utils import timezone

from api.telegram import tel_router_client
from api.telegram.callback_hmac import sign_callback_data
from api.telegram.team_config import load_team_config, patch_team_config
from api.util.business_date import appr_at_sql

logger = logging.getLogger('api.telegram.final_report')

TEAM_ID = '수지역'  # 방은 수지역 설정의 {state}ChatId(텔레그램 연결 창 수지역 탭)
# 취합 종류 — action(버튼 callback) → state(수지역 설정 키), 직책, cols=[(완료 저장 칸, 버튼, 알림 이름, callback 뒤에 붙는 글자)]
EVANGELIST = {'action': 'fr', 'state': 'finalReport', 'position': 'team_evangelist', 'who': '전도팀장',
              'cols': [('done', '✅ 완료', '최종보고', '')]}
REGION_LEAD = {'action': 'rl', 'state': 'regionReport', 'position': 'team_lead', 'who': '지역장',
               'cols': [('done', '✅ 최종 완료', '최종보고', ''), ('sheet', '📄 시트 완료', '시트', '.s')]}
KINDS = {k['action']: k for k in (EVANGELIST, REGION_LEAD)}
REGIONS = ('1', '2', '3', '4', '5', '6')
_LEADER_SQL = """SELECT mah.REGION_CODE AS REGION, m.NAME, m.TELEGRAM_ID
                   FROM MEMBER_POSITION_MAPPINGS p
                   JOIN MEMBERS m ON m.MEMBER_ID = p.MEMBER_ID AND m.DELETED_AT IS NULL
                   JOIN MEMBER_AFFILIATION_HISTORIES mah ON mah.MEMBER_ID = m.MEMBER_ID AND mah.IS_CURRENT = 1
                  WHERE p.POSITION_CODE = :1"""


def _leaders(client, cfg=None, kind=EVANGELIST):
    """지역 → [{name, telegram_id}] (전도팀장/지역장). cfg.{state}Extra {"7": {name, telegram_id}}는 테스트용 추가 칸."""
    out = {}
    for r in client.query(_LEADER_SQL, [kind['position']]):
        out.setdefault(str(r['region']), []).append(r)
    for reg, r in ((cfg or {}).get(kind['state'] + 'Extra') or {}).items():
        out.setdefault(str(reg), []).append({'region': str(reg), **r})
    return out


def _regions(leaders):
    return REGIONS + tuple(sorted(k for k in leaders if k not in REGIONS))


def _tag(r):
    """텔레그램 연결된 사람은 눌러서 알림 가는 태그, 아니면 이름만."""
    name = html.escape(r['name'])
    return f'<a href="tg://user?id={r["telegram_id"]}">{name}</a>' if r.get('telegram_id') else name


def build_text(leaders, *cols):
    """cols = 칸마다 완료한 지역({지역: 이름}) — 끝난 칸은 ⭕️, 안 끝난 칸은 담당자 태그."""
    lines = ['최종보고 완료']
    for reg in _regions(leaders):
        tags = ', '.join(_tag(r) for r in leaders.get(reg, [])) or '-'
        lines.append('/'.join([reg] + ['⭕️' if reg in done else tags for done in cols]))
    return '\n'.join(lines)


def _cols(state, kind):
    return [dict(state.get(c[0]) or {}) for c in kind['cols']]


def _markup(chat_id, key, leaders, cols, kind):
    """모든 지역이 끝낸 칸의 버튼은 뺌, 다 끝나면 None. key = 이번 발송 회차(날짜.랜덤) — 같은 날 먼저 보낸 테스트 메시지 버튼은 안 먹게."""
    secret = settings.TG_CALLBACK_HMAC_SECRET
    action, row = kind['action'], []
    for (_, text, _, suffix), done in zip(kind['cols'], cols):
        if not all(r in done for r in _regions(leaders)):
            args = key + suffix
            row.append({'text': text, 'callback_data': sign_callback_data(secret, action, args, chat_id) if secret else f'{action}|{args}'})
    return {'inline_keyboard': [row]} if row else None


def for_each_kind(client, fn):
    """크론용 — 전도팀장·지역장 취합을 차례로, 한쪽이 실패해도 다른 쪽은 보냄."""
    out = {}
    for kind in KINDS.values():
        try:
            out[kind['state']] = fn(client, kind=kind)
        except Exception as e:
            logger.exception('[final_report] %s failed', kind['state'])
            out[kind['state']] = {'sent': False, 'error': str(e)}
    return out


def send_final_report(client, kind=EVANGELIST):
    cfg = load_team_config(client, TEAM_ID)
    chat_id = cfg.get(kind['state'] + 'ChatId')
    if not chat_id:
        return {'skipped': True, 'reason': 'no_chat_id'}
    day = timezone.localdate().isoformat()
    key = f'{day}.{uuid.uuid4().hex[:6]}'
    leaders, cols = _leaders(client, cfg, kind), _cols({}, kind)
    res = tel_router_client.enqueue('sendMessage', {
        'chat_id': chat_id, 'text': build_text(leaders, *cols), 'parse_mode': 'HTML',
        'reply_markup': _markup(chat_id, key, leaders, cols, kind)}, await_result=True)
    msg_id = (res.get('result') or {}).get('message_id') if res.get('ok') else None
    if not msg_id:
        logger.warning('[final_report] send rejected: %s', res.get('description'))
        return {'sent': False}
    # done은 통째로 비움(null) 뒤 새 날짜 — 어제 완료가 남지 않게
    patch_team_config(client, TEAM_ID, {kind['state']: None}, 'system')
    patch_team_config(client, TEAM_ID, {kind['state']: {'date': day, 'key': key, 'msgId': msg_id, **{c[0]: {} for c in kind['cols']}}}, 'system')
    return {'sent': True, 'messageId': msg_id}


SUMMARY_TAG_MEMBER_ID = '00380415-00068'  # 합찾수 보고에 태그할 사람 — 이어진(2026-12-07 사용자 지정)


def build_found_summary(client, day):
    """오늘의 합찾수 — 그날 재가된 건(23시부터 다음날)을 '지역/수(섭외자/경로/도구, ...)'로. 지역 기준은 '오늘의 추수' 재가와 같음(찾은 사람 소속)."""
    rows = client.query(
        f"""SELECT mah.REGION_CODE AS REGION, spi.NAME, hj.ROUTE, hj.TOOL
              FROM SARANG s
              JOIN SARANG_PERSONAL_INFO spi ON spi.PERSONAL_INFO_ID = s.PERSONAL_INFO_ID
              JOIN MEMBER_AFFILIATION_HISTORIES mah
                ON mah.MEMBER_ID = COALESCE((SELECT x.INTRODUCER_MEMBER_ID FROM SARANG_INFLOW_DETAILS x WHERE x.SARANG_ID = s.SARANG_ID), s.INFLOW_MEMBER_ID) AND mah.IS_CURRENT = 1
              LEFT JOIN SARANG_HAB_JAE_YANG hj ON hj.SARANG_ID = s.SARANG_ID AND hj.IS_ACTIVE = 1
             WHERE EXISTS (SELECT 1 FROM SARANG_ACTIVITY_LOGS al WHERE al.SARANG_ID = s.SARANG_ID AND al.EVENT_TYPE = '재가처리'
                            AND TRUNC(CAST({appr_at_sql('al.CREATED_AT')} AT TIME ZONE 'Asia/Seoul' AS DATE)) = TO_DATE(:1, 'YYYY-MM-DD'))
             ORDER BY spi.NAME""", [day])
    by_region = {}
    for r in rows:
        by_region.setdefault(str(r['region']), []).append('/'.join(html.escape(v) for v in (r['name'], r['route'], r['tool']) if v))
    tag = client.query_one("SELECT NAME, TELEGRAM_ID FROM MEMBERS WHERE MEMBER_ID = :1", [SUMMARY_TAG_MEMBER_ID])
    lines = ['오늘의 합찾수']
    for reg in REGIONS:
        people = by_region.get(reg, [])
        lines.append(f"{reg}/{len(people)}" + (f"({', '.join(people)})" if people else ''))
    return '\n'.join(lines + (['', f"{_tag({**tag, 'name': '어진 전서님'})}, 모든 지역 최종보고가 끝나서 오늘의 합찾수 전해드려요! 📋", '전도팀장님들 오늘도 정말 고생 많으셨어요 🧡'] if tag else []))


URGENT_TIMES = ('22:20', '22:25')


def send_final_report_reminder(client, now=None, kind=EVANGELIST):
    """21:50~22:30 5분마다 — 아직 안 끝난 칸이 있는 지역 담당자를 태그해 현황을 다시 올림(22:20·22:25는 마감 경고)."""
    cfg = load_team_config(client, TEAM_ID)
    chat_id, state = cfg.get(kind['state'] + 'ChatId'), cfg.get(kind['state']) or {}
    now = now or timezone.localtime()
    day = now.date().isoformat()
    if not chat_id or state.get('date') != day:
        return {'skipped': True, 'reason': 'no_report_today'}
    leaders, cols = _leaders(client, cfg, kind), _cols(state, kind)
    markup = _markup(chat_id, state.get('key') or day, leaders, cols, kind)
    if not markup:
        return {'skipped': True, 'reason': 'all_done'}
    head = '🚨🚨곧 수정 불가로 마감됩니다' if now.strftime('%H:%M') in URGENT_TIMES else '⏰ 아직 최종보고 안 한 지역이 있어요'
    res = tel_router_client.enqueue('sendMessage', {
        'chat_id': chat_id, 'text': head + '\n' + build_text(leaders, *cols), 'parse_mode': 'HTML',
        'reply_markup': markup}, await_result=True)
    return {'sent': bool(res.get('ok'))}


def handle_callback(client, key, chat_id, message_id, telegram_id, kind=EVANGELIST):
    """[완료]류 버튼 — 누른 사람이 담당자(전도팀장/지역장)면 그 지역의 해당 칸을 ⭕️로 바꿔 누른 메시지를 수정(이번 회차 첫 보고·독촉 어느 것이든)."""
    idx = next((i for i, c in enumerate(kind['cols']) if c[3] and key.endswith(c[3])), 0)
    field, _, label, suffix = kind['cols'][idx]
    key = key.removesuffix(suffix)
    cfg = load_team_config(client, TEAM_ID)
    state = cfg.get(kind['state']) or {}
    if not state or (state.get('key') or state.get('date')) != key:
        return {'toast': '⚠️ 지난 보고야. 오늘 올라온 메시지에서 눌러줘'}
    leaders = _leaders(client, cfg, kind)
    me = next((r for rs in leaders.values() for r in rs
               if telegram_id and str(r.get('telegram_id')) == str(telegram_id)), None)
    if not me:
        return {'toast': f'⚠️ {kind["who"]}만 누를 수 있어(또치에 텔레그램 연결이 안 돼 있으면 안 눌려)'}
    region = str(me['region'])
    first_press = region not in (state.get(field) or {})
    if first_press:
        patch_team_config(client, TEAM_ID, {kind['state']: {field: {region: me['name']}}}, 'system')
        state = load_team_config(client, TEAM_ID).get(kind['state']) or {}  # 동시에 누른 다른 지역까지 보고 '모두 완료'를 판단
    cols = _cols(state, kind)
    cols[idx][region] = me['name']
    markup = _markup(chat_id, key, leaders, cols, kind)  # 다 끝나면 버튼 내림
    payload = {'chat_id': chat_id, 'message_id': message_id, 'text': build_text(leaders, *cols), 'parse_mode': 'HTML'}
    if markup:
        payload['reply_markup'] = markup
    try:
        tel_router_client.enqueue('editMessageText', payload)
    except Exception:
        logger.warning('[final_report] edit failed', exc_info=True)
    if kind is EVANGELIST and first_press and not markup:  # 합찾수 보고는 전도팀장 방에만, 마지막 지역이 누른 순간 한 번
        try:
            tel_router_client.enqueue('sendMessage', {'chat_id': chat_id, 'text': build_found_summary(client, state['date']), 'parse_mode': 'HTML'})
        except Exception:
            logger.warning('[final_report] summary failed', exc_info=True)
    return {'toast': f'⭕️ {region}지역 {label} 완료!'}
