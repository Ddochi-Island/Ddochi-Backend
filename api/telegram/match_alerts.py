# 매칭 알림 — 이름·결과 수정은 전도팀장 취합방, 만남 2시간 지나도 결과 없는 건은 지역별 만남취합창(2026-12-30)
import html
import logging

from api.telegram import tel_router_client
from api.telegram.matching_dashboard import team_for_sarang
from api.telegram.team_config import load_team_config, patch_team_config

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


_WD = '월화수목금토일'


def _when(ymdhm):
    """'2026-12-26 19:00' → '12/26(토) 19:00'."""
    import datetime
    if not ymdhm:
        return '날짜 미정'
    d = datetime.datetime.strptime(ymdhm, '%Y-%m-%d %H:%M')
    return f"{d:%m/%d}({_WD[d.weekday()]}) {d:%H:%M}"


def _match_info(client, match_id):
    """매칭 시도 한 줄 — 이름, 만남 일시, 차수, 결과 라벨('취소(연락두절)'처럼 결과+사유)."""
    return client.query_one(
        """SELECT spi.NAME, TO_CHAR(smh.MATCHED_AT, 'YYYY-MM-DD HH24:MI') AS MT, smh.MATCH_DEGREE AS DEG,
                  mrc.LABEL AS RES, msrc.LABEL AS SUB, smh.RESULT
             FROM SARANG_MATCH_HISTORIES smh
             JOIN SARANG s ON s.SARANG_ID = smh.SARANG_ID
             JOIN SARANG_PERSONAL_INFO spi ON spi.PERSONAL_INFO_ID = s.PERSONAL_INFO_ID
             LEFT JOIN MATCH_RESULT_CODES mrc ON mrc.RESULT_CODE = smh.RESULT
             LEFT JOIN MATCH_SUB_REASON_CODES msrc ON msrc.RESULT_CODE = smh.RESULT AND msrc.SUB_CODE = smh.SUB_REASON
            WHERE smh.MATCH_ID = :1""",
        [match_id],
    )


def _label(info):
    res, sub = info.get('res') or info.get('result'), info.get('sub')
    if not res:
        return None
    return f'{res}({sub})' if sub and sub != res else res


def notify_name_change(client, sarang_id, old, new, actor=None):
    """알림 실패가 수정 자체를 막지 않게 — 예외는 로그만."""
    if not old or old == new:
        return
    try:
        mt = client.query_one(
            """SELECT TO_CHAR(MATCHED_AT, 'YYYY-MM-DD HH24:MI') AS MT FROM SARANG_MATCH_HISTORIES WHERE SARANG_ID = :1
                ORDER BY MATCH_DEGREE DESC, ATTEMPT_COUNT DESC FETCH FIRST 1 ROWS ONLY""", [sarang_id],
        )
        when = f" · {_when(mt['mt'])} 만남" if mt and mt.get('mt') else ''
        _send(client, f'✏️ <b>섭외자 이름 수정</b>\n{_region(client, sarang_id).strip() or "-"}{when}\n'
                      f'이름: {html.escape(old)} → <b>{html.escape(new)}</b>{_by(client, actor)}')
    except Exception:
        logger.warning('[match_alerts] name change notify failed', exc_info=True)


def notify_unreject(client, sarang_id, reason, actor=None):
    """합재양 반려 취소 알림(2026-12-29) — 수정 알림과 같은 분들 태그."""
    try:
        r = client.query_one(
            """SELECT spi.NAME, TO_CHAR(hj.MATCH_SCHEDULED_AT, 'YYYY-MM-DD HH24:MI') AS MT
                 FROM SARANG s JOIN SARANG_PERSONAL_INFO spi ON spi.PERSONAL_INFO_ID = s.PERSONAL_INFO_ID
                 LEFT JOIN SARANG_HAB_JAE_YANG hj ON hj.SARANG_ID = s.SARANG_ID AND hj.IS_ACTIVE = 1
                WHERE s.SARANG_ID = :1""", [sarang_id],
        ) or {}
        when = f" · {_when(r['mt'])} 만남" if r.get('mt') else ''
        _send(client, f"↩️ <b>합재양 반려 취소</b>\n{_region(client, sarang_id)}{html.escape(r.get('name') or '-')}{when}\n"
                      f"반려({html.escape(reason or '-')}) → 재가 대기{_by(client, actor)}")
    except Exception:
        logger.warning('[match_alerts] unreject notify failed', exc_info=True)


def _result_text(client, p, new):
    return (f"✏️ <b>매칭 결과 수정</b>\n{p['region']}{html.escape(p['name'])} · {p['when']} {p['deg']}차 만남\n"
            f"결과: {html.escape(p['old'])} → <b>{html.escape(new)}</b>{_by(client, p.get('actor'))}")


def notify_result_edit(client, sarang_id, match_id, actor=None):
    """결과를 되돌리기 직전에 부름 — 지워질 결과만 기억해두고, 새 결과가 들어오면 finish_result_edit이
    '이전 → 새 결과'로 한 번 알림(2026-12-29 — 다시 입력 중 메시지 없이)."""
    try:
        info = _match_info(client, match_id)
        if not info:
            return
        p = {'sarang': sarang_id, 'region': _region(client, sarang_id), 'name': info['name'] or '-', 'when': _when(info['mt']),
             'deg': info['deg'] or '1', 'old': _label(info) or '-', 'actor': actor}
        patch_team_config(client, TEAM_ID, {'resultEditPending': {match_id: p}}, 'system')
    except Exception:
        logger.warning('[match_alerts] result edit notify failed', exc_info=True)


def finish_result_edit(client, match_id):
    """결과 입력 직후 — 이 시도가 수정 중이던 건이면 '이전 → 새 결과' 알림을 보냄."""
    try:
        p = (load_team_config(client, TEAM_ID).get('resultEditPending') or {}).get(match_id)
        if not p:
            return
        patch_team_config(client, TEAM_ID, {'resultEditPending': {match_id: None}}, 'system')
        info = _match_info(client, match_id)
        _send(client, _result_text(client, p, (info and _label(info)) or '-'))
    except Exception:
        logger.warning('[match_alerts] result edit finish failed', exc_info=True)


def send_result_reminders(client):
    """10분마다 — 만남 2시간 지난 지 10분 안 된, 결과 없는 매칭을 지역별 만남취합창(matchingChatId)에.
    태그 = 전도팀장 + 인도자, 교사가 인도자와 같은 지역이면 교사도(2026-12-30)."""
    rows = client.query(
        f"""SELECT s.SARANG_ID, spi.NAME, TO_CHAR(smh.MATCHED_AT, 'MM/DD HH24:MI') AS MT, gmah.REGION_CODE AS TEAM,
                   gm.NAME AS G_NAME, gm.TELEGRAM_ID AS G_TG, tm.NAME AS T_NAME, tm.TELEGRAM_ID AS T_TG, tmah.REGION_CODE AS T_TEAM
              FROM SARANG_MATCH_HISTORIES smh
              JOIN SARANG s ON s.SARANG_ID = smh.SARANG_ID AND s.DELETED_AT IS NULL
              JOIN SARANG_PERSONAL_INFO spi ON spi.PERSONAL_INFO_ID = s.PERSONAL_INFO_ID
              LEFT JOIN SARANG_HAB_JAE_YANG hj ON hj.SARANG_ID = s.SARANG_ID AND hj.IS_ACTIVE = 1
              LEFT JOIN MEMBERS gm ON gm.MEMBER_ID = hj.GUIDE_MEMBER_ID
              LEFT JOIN MEMBER_AFFILIATION_HISTORIES gmah ON gmah.MEMBER_ID = hj.GUIDE_MEMBER_ID AND gmah.IS_CURRENT = 1
              LEFT JOIN MEMBERS tm ON tm.MEMBER_ID = hj.TEACHER_MEMBER_ID
              LEFT JOIN MEMBER_AFFILIATION_HISTORIES tmah ON tmah.MEMBER_ID = hj.TEACHER_MEMBER_ID AND tmah.IS_CURRENT = 1
             WHERE smh.RESULT IS NULL
               AND smh.MATCHED_AT <= {_KST_NOW} - {REMIND_AFTER_HOURS * 60}/1440
               AND smh.MATCHED_AT > {_KST_NOW} - {REMIND_AFTER_HOURS * 60 + REMIND_WINDOW_MIN}/1440
             ORDER BY smh.MATCHED_AT"""
    )
    if not rows:
        return {'sent': 0, 'count': 0}
    from api.telegram.final_report import _leaders
    leaders = _leaders(client)  # 지역 → 담당 전도팀장
    by_team = {}
    for r in rows:
        team = r.get('team') or team_for_sarang(client, r['sarang_id'])  # 인도자 없으면 소개자/유입자 지역
        tags = list(leaders.get(str(team), []))
        if r.get('g_name'):
            tags.append({'name': r['g_name'], 'telegram_id': r.get('g_tg')})
        if r.get('t_name') and r.get('t_team') and str(r['t_team']) == str(r.get('team')):
            tags.append({'name': r['t_name'], 'telegram_id': r.get('t_tg')})
        tag = ' '.join(_tag(x) for x in tags)
        by_team.setdefault(str(team), []).append(
            f"• {html.escape(r['name'] or '-')} ({r['mt']}) /r_{r['sarang_id'][-8:].upper()}" + (f' {tag}' if tag else ''))
    sent = 0
    for team, lines in by_team.items():
        chat_id = load_team_config(client, team).get('matchingChatId') if team != 'None' else None
        if not chat_id:
            logger.warning('[match_alerts] %s지역 만남취합창 없음 — 결과 입력 알림 %d건 못 보냄', team, len(lines))
            continue
        text = f'⏰ <b>만남 {REMIND_AFTER_HOURS}시간이 지났는데 결과 입력이 안 됐어요</b>\n' + '\n'.join(lines) + '\n결과 입력해주세요!'
        tel_router_client.enqueue('sendMessage', {'chat_id': chat_id, 'text': text, 'parse_mode': 'HTML'})
        sent += 1
    return {'sent': sent, 'count': len(rows)}
