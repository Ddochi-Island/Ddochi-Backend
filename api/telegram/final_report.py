# 전도팀장 최종보고 — 매일 21:30 전도팀장 취합방에 지역별 현황 + [최종 완료]·[시트 완료] 버튼, 누른 칸은 ⭕️(2026-12-02, 시트 칸 2026-12-09)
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

TEAM_ID = '수지역'  # 방은 수지역 설정의 finalReportChatId(텔레그램 연결 창 수지역 탭)
ACTION = 'fr'
REGIONS = ('1', '2', '3', '4', '5', '6')
_LEADER_SQL = """SELECT mah.REGION_CODE AS REGION, m.NAME, m.TELEGRAM_ID
                   FROM MEMBER_POSITION_MAPPINGS p
                   JOIN MEMBERS m ON m.MEMBER_ID = p.MEMBER_ID AND m.DELETED_AT IS NULL
                   JOIN MEMBER_AFFILIATION_HISTORIES mah ON mah.MEMBER_ID = m.MEMBER_ID AND mah.IS_CURRENT = 1
                  WHERE p.POSITION_CODE = 'team_evangelist'"""


def _leaders(client, cfg=None):
    """지역 → [{name, telegram_id}] (전도팀장). cfg.finalReportExtra {"7": {name, telegram_id}}는 테스트용 추가 칸."""
    out = {}
    for r in client.query(_LEADER_SQL):
        out.setdefault(str(r['region']), []).append(r)
    for reg, r in ((cfg or {}).get('finalReportExtra') or {}).items():
        out.setdefault(str(reg), []).append({'region': str(reg), **r})
    return out


def _regions(leaders):
    return REGIONS + tuple(sorted(k for k in leaders if k not in REGIONS))


def _tag(r):
    """텔레그램 연결된 사람은 눌러서 알림 가는 태그, 아니면 이름만."""
    name = html.escape(r['name'])
    return f'<a href="tg://user?id={r["telegram_id"]}">{name}</a>' if r.get('telegram_id') else name


def build_text(leaders, done, sheet):
    """'지역/최종/시트' — 끝난 칸은 ⭕️, 안 끝난 칸은 전도팀장 태그."""
    lines = ['최종보고 완료']
    for reg in _regions(leaders):
        tags = ', '.join(_tag(r) for r in leaders.get(reg, [])) or '-'
        lines.append('/'.join([reg] + ['⭕️' if reg in col else tags for col in (done, sheet)]))
    return '\n'.join(lines)


SHEET_SUFFIX = '.s'  # [시트 완료] 버튼은 키 뒤에 붙여 구분


def _all(col, leaders):
    return all(r in col for r in _regions(leaders))


def _markup(chat_id, key, final=True, sheet=True):
    """모든 지역이 끝난 버튼은 뺌, 둘 다 끝나면 None. key = 이번 발송 회차(날짜.랜덤) — 같은 날 먼저 보낸 테스트 메시지 버튼은 안 먹게."""
    secret = settings.TG_CALLBACK_HMAC_SECRET
    btn = lambda text, args: {'text': text, 'callback_data': sign_callback_data(secret, ACTION, args, chat_id) if secret else f'{ACTION}|{args}'}
    row = ([btn('✅ 최종 완료', key)] if final else []) + ([btn('📄 시트 완료', key + SHEET_SUFFIX)] if sheet else [])
    return {'inline_keyboard': [row]} if row else None


def send_final_report(client):
    cfg = load_team_config(client, TEAM_ID)
    chat_id = cfg.get('finalReportChatId')
    if not chat_id:
        return {'skipped': True, 'reason': 'no_chat_id'}
    day = timezone.localdate().isoformat()
    key = f'{day}.{uuid.uuid4().hex[:6]}'
    res = tel_router_client.enqueue('sendMessage', {
        'chat_id': chat_id, 'text': build_text(_leaders(client, cfg), {}, {}), 'parse_mode': 'HTML',
        'reply_markup': _markup(chat_id, key)}, await_result=True)
    msg_id = (res.get('result') or {}).get('message_id') if res.get('ok') else None
    if not msg_id:
        logger.warning('[final_report] send rejected: %s', res.get('description'))
        return {'sent': False}
    # done은 통째로 비움(null) 뒤 새 날짜 — 어제 완료가 남지 않게
    patch_team_config(client, TEAM_ID, {'finalReport': None}, 'system')
    patch_team_config(client, TEAM_ID, {'finalReport': {'date': day, 'key': key, 'msgId': msg_id, 'done': {}, 'sheet': {}}}, 'system')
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


def send_final_report_reminder(client, now=None):
    """21:50~22:30 5분마다 — 아직 완료 안 한 지역 전도팀장을 태그해 현황을 다시 올림(22:20·22:25는 마감 경고)."""
    cfg = load_team_config(client, TEAM_ID)
    chat_id, state = cfg.get('finalReportChatId'), cfg.get('finalReport') or {}
    now = now or timezone.localtime()
    day = now.date().isoformat()
    if not chat_id or state.get('date') != day:
        return {'skipped': True, 'reason': 'no_report_today'}
    leaders, done, sheet = _leaders(client, cfg), state.get('done') or {}, state.get('sheet') or {}
    markup = _markup(chat_id, state.get('key') or day, not _all(done, leaders), not _all(sheet, leaders))
    if not markup:
        return {'skipped': True, 'reason': 'all_done'}
    head = '🚨🚨곧 수정 불가로 마감됩니다' if now.strftime('%H:%M') in URGENT_TIMES else '⏰ 아직 최종보고 안 한 지역이 있어요'
    res = tel_router_client.enqueue('sendMessage', {
        'chat_id': chat_id, 'text': head + '\n' + build_text(leaders, done, sheet), 'parse_mode': 'HTML',
        'reply_markup': markup}, await_result=True)
    return {'sent': bool(res.get('ok'))}


def handle_callback(client, key, chat_id, message_id, telegram_id):
    """[최종 완료]·[시트 완료] — 누른 사람이 전도팀장이면 그 지역의 해당 칸을 ⭕️로 바꿔 누른 메시지를 수정(이번 회차 첫 보고·독촉 어느 것이든)."""
    field, label = ('sheet', '시트') if key.endswith(SHEET_SUFFIX) else ('done', '최종보고')
    key = key.removesuffix(SHEET_SUFFIX)
    cfg = load_team_config(client, TEAM_ID)
    state = cfg.get('finalReport') or {}
    if not state or (state.get('key') or state.get('date')) != key:
        return {'toast': '⚠️ 지난 보고야. 오늘 올라온 메시지에서 눌러줘'}
    leaders = _leaders(client, cfg)
    me = next((r for rs in leaders.values() for r in rs
               if telegram_id and str(r.get('telegram_id')) == str(telegram_id)), None)
    if not me:
        return {'toast': '⚠️ 전도팀장만 누를 수 있어(또치에 텔레그램 연결이 안 돼 있으면 안 눌려)'}
    region = str(me['region'])
    first_press = region not in (state.get(field) or {})
    if first_press:
        patch_team_config(client, TEAM_ID, {'finalReport': {field: {region: me['name']}}}, 'system')
        state = load_team_config(client, TEAM_ID).get('finalReport') or {}  # 동시에 누른 다른 지역까지 보고 '모두 완료'를 판단
    cols = {f: dict(state.get(f) or {}) for f in ('done', 'sheet')}
    cols[field][region] = me['name']
    all_done = _all(cols['done'], leaders)
    markup = _markup(chat_id, key, not all_done, not _all(cols['sheet'], leaders))
    payload = {'chat_id': chat_id, 'message_id': message_id, 'text': build_text(leaders, cols['done'], cols['sheet']), 'parse_mode': 'HTML'}
    if markup:
        payload['reply_markup'] = markup
    try:
        tel_router_client.enqueue('editMessageText', payload)
    except Exception:
        logger.warning('[final_report] edit failed', exc_info=True)
    if field == 'done' and first_press and all_done:  # 마지막 지역이 [최종 완료]를 누른 순간 한 번만(시트와 무관)
        try:
            tel_router_client.enqueue('sendMessage', {'chat_id': chat_id, 'text': build_found_summary(client, state['date']), 'parse_mode': 'HTML'})
        except Exception:
            logger.warning('[final_report] summary failed', exc_info=True)
    return {'toast': f'⭕️ {region}지역 {label} 완료!'}
