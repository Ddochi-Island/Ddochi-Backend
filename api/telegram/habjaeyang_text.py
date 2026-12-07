# 텔레그램 "/h + 청년회 합재양 통합양식" — 텍스트를 읽어 교사 급구 명단에만 올림(혁명반이 웹 대신 급구 방에 올리던 양식, 매칭 데이터는 안 만듦, 2026-11-30)
import datetime
import re
import threading
from zoneinfo import ZoneInfo

from api.telegram.team_config import load_team_config

KST = ZoneInfo('Asia/Seoul')

FIELD_RE = re.compile(r'^\s*[-•·]\s*([^:：]+?)\s*[:：]\s*(.*)$')
# 항목 이름에 이 글자가 들어가면 그 웹 필드로(위에서부터 먼저 맞는 것)
_KEYS = [
    ('인도자', 'guideTm'), ('섭외유형', 'pathTool'), ('매칭', 'when'), ('이름', 'nameGA'), ('연락처', 'contact'),
    ('거주지', 'live'), ('MBTI', 'mbti'), ('학교', 'job'), ('일정', 'sch'), ('1년', 'plan'), ('신청 목적', 'purpose'),
    ('나의 이미지', 'selfImage'), ('되고 싶은', 'trouble'), ('인성', 'att'), ('경계', 'wary'), ('거리부담', 'dist'),
    ('특이사항', 'etc'), ('센터 환경', 'centerEnv'), ('약물', 'drug'), ('정신질환', 'mental'),
]


def _ox(v):
    v = v.strip()
    if '⭕' in v or v.upper().startswith('O'):
        return 'O'
    if '❌' in v or v.upper().startswith('X'):
        return 'X'
    return ''


def _travel(text, place):
    """'(과천까지 40분, 환승 1번)' → ('40분', '1회'). 양식 기본값 0분은 안 적은 걸로."""
    m = re.search(place + r'까지\s*(?:(\d+)\s*시간)?\s*(?:(\d+)\s*분)?[^)]*?환승\s*(\d+)', text)
    if not m or not (int(m.group(1) or 0) or int(m.group(2) or 0)):
        return '', ''
    mins = int(m.group(1) or 0) * 60 + int(m.group(2) or 0)
    return f'{mins}분', f'{m.group(3)}회'


def parse(text, today=None):
    """양식 텍스트 → 웹 합재양 필드(dict). 못 읽은 항목은 빈 값."""
    raw, key = {}, None
    for line in text.splitlines()[1:]:  # 첫 줄은 /h
        m = FIELD_RE.match(line)
        if m:
            key = next((k for word, k in _KEYS if word in m.group(1)), None)
            if key:
                raw[key] = m.group(2).strip()
        elif line.strip().startswith(('▪', '[')):
            key = None
        elif key and line.strip():
            raw[key] = (raw[key] + '\n' + line.strip()).strip()

    hj = {k: raw.get(k, '') for k in ('contact', 'job', 'sch', 'plan', 'purpose', 'selfImage', 'trouble',
                                      'att', 'wary', 'dist', 'etc')}
    hj['mbti'] = raw.get('mbti', '').upper()
    for k in ('centerEnv', 'drug', 'mental'):
        hj[k] = _ox(raw.get(k, ''))
    guide, _, tm = raw.get('guideTm', '').partition('/')
    hj['guide'], hj['tmName'] = guide.strip(), tm.strip()
    m = re.match(r'^([^(]+?)\s*(?:\((.+?)\))?$', raw.get('pathTool', ''))
    hj['path'], hj['tool'] = (m.group(1).strip(), (m.group(2) or '').strip()) if m else ('', '')
    # '김철민(남/22)' 말고도 '(남, 22살)'·'(22/남)'·'김철민 / 남 / 22'처럼 적어서 이름 뒤에서 성별·나이를 각각 찾음(2026-12-07)
    name, rest = re.match(r'^\s*([^\s(/,（]*)(.*)$', raw.get('nameGA', ''), re.S).groups()
    gender, age = re.search(r'[남여]', rest), re.search(r'(?<!\d)\d{2}(?!\d|\s*년)', rest)
    hj['subName'], hj['gender'], hj['age'] = name, gender.group() if gender else '', age.group() if age else ''
    live = raw.get('live', '')
    hj['nearSt'] = live.split('\n')[0].strip()
    hj['gwacheonMin'], hj['gwacheonTransfer'] = _travel(live, '과천')
    hj['centerMin'], hj['centerTransfer'] = _travel(live, '센터')

    hj['mtDate'] = hj['mtTime'] = hj['mtPlace'] = ''
    m = re.match(r'^(\d{1,2})\s*[./]\s*(\d{1,2})\D*?(\d{1,2})\s*[:시]\s*(\d{2})?\s*/\s*(.*)$', raw.get('when', ''))
    if m:
        today = today or datetime.datetime.now(KST).date()
        try:
            d = datetime.date(today.year, int(m.group(1)), int(m.group(2)))
            if d < today - datetime.timedelta(days=60):  # 12월에 1월 매칭을 적은 것
                d = d.replace(year=today.year + 1)
            hj['mtDate'], hj['mtTime'] = d.isoformat(), f'{int(m.group(3)):02d}:{m.group(4) or "00"}'
        except ValueError:
            pass
        hj['mtPlace'] = m.group(5).strip()
    return hj


def handle(client, text, chat_id, msg_id, reply_to_id=None):
    """/h 처리 — 교사 급구 방에서만. 매칭 데이터는 안 만들고 급구 명단에 나올 값만 수지역 설정에 저장(2026-11-30).
    /h 메시지에 답장으로 /h만 보내면 그 건을 명단에서 뺌(교사 구해졌을 때)."""
    from api.telegram.team_config import patch_team_config
    from api.telegram.teacher_urgent import TEAM_ID, _REVOLUTION_CODES, send_teacher_urgent

    cfg = load_team_config(client, TEAM_ID)
    if str(chat_id) != str(cfg.get('teacherUrgentChatId') or ''):
        return '⚠️ /h 합재양은 교사 급구 방에서만 올릴 수 있어'
    manual = cfg.get('teacherUrgentManual') or {}
    today = datetime.datetime.now(KST).date().isoformat()
    stale = {k: None for k, v in manual.items() if v['mt_date'] < today or v['chat_id'] != str(chat_id)}

    if len(text.strip().splitlines()) <= 1:  # 답장으로 "/h" — 빼기
        key = str(reply_to_id or '')
        if key not in manual:
            return '⚠️ 명단에서 빼려면 올렸던 /h 합재양 메시지에 답장으로 /h 만 보내줘'
        patch_team_config(client, TEAM_ID, {'teacherUrgentManual': {**stale, key: None}}, 'system')
        threading.Thread(target=send_teacher_urgent, args=(client,), daemon=True).start()
        return '✅ 교사 급구 명단에서 뺐어'

    hj = parse(text)
    marks = ', '.join(f"'{c}'" for c in _REVOLUTION_CODES)
    guide = client.query_one(
        f"""SELECT mah.REGION_CODE AS REGION,
                  CASE WHEN EXISTS (SELECT 1 FROM MEMBER_POSITION_MAPPINGS p WHERE p.MEMBER_ID = m.MEMBER_ID
                                     AND p.POSITION_CODE IN ({marks})) THEN 1 ELSE 0 END AS REVOLUTION
             FROM MEMBERS m JOIN MEMBER_AFFILIATION_HISTORIES mah ON mah.MEMBER_ID = m.MEMBER_ID AND mah.IS_CURRENT = 1
            WHERE m.NAME = :1 AND m.DELETED_AT IS NULL FETCH FIRST 1 ROWS ONLY""",
        [hj['guide']],
    ) if hj['guide'] else None
    missing = [label for label, ok in (('인도자(또치에 등록된 이름)', guide), ('매칭 일시', hj['mtDate'])) if not ok]
    if missing:
        return '⚠️ 못 읽은 항목이 있어: ' + ', '.join(missing) + '\n양식 그대로 /h 다음 줄부터 붙여서 보내줘'
    if hj['mtDate'] < today:
        return '⚠️ 매칭 날짜가 이미 지났어'

    entry = {'region': guide['region'], 'revolution': guide['revolution'], 'name': hj['subName'], 'gender': hj['gender'], 'age': hj['age'],
             'mbti': hj['mbti'], 'mt_date': hj['mtDate'], 'mt_time': hj['mtTime'], 'match_location': hj['mtPlace'],
             'chat_id': str(chat_id)}
    patch_team_config(client, TEAM_ID, {'teacherUrgentManual': {**stale, str(msg_id): entry}}, 'system')
    threading.Thread(target=send_teacher_urgent, args=(client,), daemon=True).start()
    return (f"✅ 교사 급구 명단에 올렸어 ({hj['mtDate'][5:].replace('-', '/')} {hj['mtTime']} {hj['mtPlace']}, 오늘~3일 안 매칭만 보여)\n"
            '교사가 구해지면 이 메시지 말고 위 합재양 메시지에 답장으로 /h 만 보내줘')
