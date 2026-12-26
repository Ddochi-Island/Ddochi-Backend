# 전도팀장 취합방 알림 — 섭외자 이름 수정·매칭 결과 수정, 만남 2시간 지나도 결과 없는 건(2026-12-26)
import html
import logging

from api.telegram import tel_router_client
from api.telegram.matching_dashboard import team_for_sarang
from api.telegram.team_config import load_team_config

logger = logging.getLogger('api.telegram.match_alerts')

TEAM_ID = '수지역'  # 방 = 수지역 설정의 finalReportChatId(전도팀장 취합방)
REMIND_AFTER_HOURS = 2
REMIND_WINDOW_MIN = 10  # 크론 간격(sql/52)과 같아야 한 건이 딱 한 번 걸림
_KST_NOW = "CAST(SYSTIMESTAMP AT TIME ZONE 'Asia/Seoul' AS DATE)"  # MATCHED_AT은 한국 시각을 +00:00으로 저장
# 이름·결과 수정 알림에 태그할 사람 — 이어진 수부전서, 신예은 전서, 손건하 전교(2026-12-26 사용자 지정)
EDIT_WATCHER_IDS = ('00380415-00068', '00360322-00097', '00360830-00243')


def _send(client, text):
    chat_id = load_team_config(client, TEAM_ID).get('finalReportChatId')
    if not chat_id:
        return False
    tel_router_client.enqueue('sendMessage', {'chat_id': chat_id, 'text': text, 'parse_mode': 'HTML'})
    return True


def _region(client, sarang_id):
    team = team_for_sarang(client, sarang_id)
    return f'{team}지역 ' if team else ''


def member_name(client, member_id=None, telegram_id=None):
    if not member_id and not telegram_id:
        return None
    row = client.query_one(
        f"SELECT NAME FROM MEMBERS WHERE {'MEMBER_ID' if member_id else 'TELEGRAM_ID'} = :1 AND DELETED_AT IS NULL",
        [member_id or str(telegram_id)],
    )
    return row['name'] if row else None


def _tag(r):
    from api.telegram.final_report import _tag as tag  # 순환 import 회피 — 텔레그램 연결 안 된 사람은 이름만
    return tag(r)


def _by(client, actor):
    rows = client.query(f"SELECT MEMBER_ID, NAME, TELEGRAM_ID FROM MEMBERS WHERE MEMBER_ID IN ({', '.join(f':{i + 1}' for i in range(len(EDIT_WATCHER_IDS)))})",
                        list(EDIT_WATCHER_IDS))
    order = {n: i for i, n in enumerate(EDIT_WATCHER_IDS)}
    tags = ' '.join(_tag(r) for r in sorted(rows, key=lambda r: order.get(r.get('member_id'), 0)))
    return (f'\n수정: {html.escape(actor)}' if actor else '') + (f'\n{tags}' if tags else '')


def notify_name_change(client, sarang_id, old, new, actor=None):
    """알림 실패가 수정 자체를 막지 않게 — 예외는 로그만."""
    if not old or old == new:
        return
    try:
        _send(client, f'✏️ <b>섭외자 이름 수정</b>\n{_region(client, sarang_id)}{html.escape(old)} → <b>{html.escape(new)}</b>{_by(client, actor)}')
    except Exception:
        logger.warning('[match_alerts] name change notify failed', exc_info=True)


def notify_result_edit(client, sarang_id, match_id, actor=None):
    """결과를 되돌리기 직전에 부름(지워질 결과 라벨을 읽어야 해서)."""
    try:
        r = client.query_one(
            """SELECT spi.NAME, TO_CHAR(smh.MATCHED_AT, 'MM/DD HH24:MI') AS MT, COALESCE(msrc.LABEL, mrc.LABEL, smh.RESULT) AS LABEL
                 FROM SARANG_MATCH_HISTORIES smh
                 JOIN SARANG s ON s.SARANG_ID = smh.SARANG_ID
                 JOIN SARANG_PERSONAL_INFO spi ON spi.PERSONAL_INFO_ID = s.PERSONAL_INFO_ID
                 LEFT JOIN MATCH_RESULT_CODES mrc ON mrc.RESULT_CODE = smh.RESULT
                 LEFT JOIN MATCH_SUB_REASON_CODES msrc ON msrc.RESULT_CODE = smh.RESULT AND msrc.SUB_CODE = smh.SUB_REASON
                WHERE smh.MATCH_ID = :1""",
            [match_id],
        )
        if not r:
            return
        when = f" ({r['mt']})" if r['mt'] else ''
        _send(client, f"✏️ <b>매칭 결과 수정</b>\n{_region(client, sarang_id)}{html.escape(r['name'] or '-')}{when}\n"
                      f"'{html.escape(r['label'] or '-')}' 결과를 지우고 다시 입력해요{_by(client, actor)}")
    except Exception:
        logger.warning('[match_alerts] result edit notify failed', exc_info=True)


def send_result_reminders(client):
    """10분마다 — 만남 시각에서 2시간이 지난 지 10분 안 된, 결과 없는 매칭을 한 메시지로."""
    rows = client.query(
        f"""SELECT s.SARANG_ID, spi.NAME, TO_CHAR(smh.MATCHED_AT, 'MM/DD HH24:MI') AS MT
              FROM SARANG_MATCH_HISTORIES smh
              JOIN SARANG s ON s.SARANG_ID = smh.SARANG_ID AND s.DELETED_AT IS NULL
              JOIN SARANG_PERSONAL_INFO spi ON spi.PERSONAL_INFO_ID = s.PERSONAL_INFO_ID
             WHERE smh.RESULT IS NULL
               AND smh.MATCHED_AT <= {_KST_NOW} - {REMIND_AFTER_HOURS * 60}/1440
               AND smh.MATCHED_AT > {_KST_NOW} - {REMIND_AFTER_HOURS * 60 + REMIND_WINDOW_MIN}/1440
             ORDER BY smh.MATCHED_AT"""
    )
    if not rows:
        return {'sent': False, 'count': 0}
    from api.telegram.final_report import _leaders
    leaders = _leaders(client)  # 지역 → 담당 전도팀장(태그)
    lines = []
    for r in rows:
        team = team_for_sarang(client, r['sarang_id'])
        tags = ' '.join(_tag(x) for x in leaders.get(str(team), []))
        lines.append(f"• {f'{team}지역 ' if team else ''}{html.escape(r['name'] or '-')} ({r['mt']}) /r_{r['sarang_id'][-8:].upper()}"
                     + (f' {tags}' if tags else ''))
    text = f'⏰ <b>만남 {REMIND_AFTER_HOURS}시간이 지났는데 결과 입력이 안 됐어요</b>\n' + '\n'.join(lines) + '\n결과 입력해주세요!'
    return {'sent': _send(client, text), 'count': len(rows)}
