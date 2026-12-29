# shed 연동 검증 — CORS 미들웨어 + shed-webhook 페이로드 분기 (DB 없이 도는 최소 테스트)
import json
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, override_settings
from django.http import JsonResponse
from django.utils import timezone

ALLOWED = 'https://shed-event.vercel.app'


@override_settings(CORS_ALLOWED_ORIGINS=[ALLOWED])
class ShedCorsTests(SimpleTestCase):
    def test_preflight_allowed_origin(self):
        r = self.client.options(
            '/api/shed/users', HTTP_ORIGIN=ALLOWED,
            HTTP_ACCESS_CONTROL_REQUEST_METHOD='GET', HTTP_ACCESS_CONTROL_REQUEST_HEADERS='x-shed-key',
        )
        self.assertEqual(r.status_code, 204)
        self.assertEqual(r['Access-Control-Allow-Origin'], ALLOWED)
        self.assertIn('X-Shed-Key', r['Access-Control-Allow-Headers'])

    def test_preflight_disallowed_origin(self):
        r = self.client.options('/api/shed/users', HTTP_ORIGIN='https://evil.example')
        self.assertEqual(r.status_code, 403)
        self.assertNotIn('Access-Control-Allow-Origin', r)

    def test_actual_request_gets_cors_header(self):
        r = self.client.get('/api/shed/users', HTTP_ORIGIN=ALLOWED, HTTP_X_SHED_KEY='bogus')
        self.assertEqual(r.status_code, 401)
        self.assertEqual(r['Access-Control-Allow-Origin'], ALLOWED)

    def test_other_paths_untouched(self):
        r = self.client.options('/api/shed-webhook', HTTP_ORIGIN=ALLOWED)
        self.assertNotIn('Access-Control-Allow-Origin', r)


@override_settings(SHED_INTERNAL_KEY='k')
class ShedWebhookTests(SimpleTestCase):
    BASE = {'name': '홍길동', 'phone': '010-1234-5678', 'age': 22, 'event': '2', 'region': '수원', 'rest': '휴식'}

    def _post(self, payload, query_one_results):
        client = MagicMock()
        client.query_one.side_effect = query_one_results
        with patch('api.views.assets.DataRouterClient', return_value=client):
            r = self.client.post('/api/shed-webhook', data=json.dumps(payload),
                                 content_type='application/json', HTTP_X_SHED_KEY='k')
        return r, client

    def test_transfer_payload_inserted_as_submitted(self):
        # GAS의 이관하기 페이로드(type 없음 + env/introducer) → 바로 submitted, 유입자는 이름으로 사번 조회
        payload = {**self.BASE, 'env': '무난', 'reaction': '좋음', 'introducer': '김유입',
                   'tmLocation': '강남역', 'tmDatetime': '2026-10-01T15:00'}
        r, client = self._post(payload, [None, {'member_id': 'M1'}])
        self.assertEqual(r.status_code, 200)
        args = client.exec.call_args[0][1]
        self.assertIn('submitted', args)
        self.assertIn('무난', args)
        self.assertIn('M1', args)

    def test_plain_application_stays_pending(self):
        r, client = self._post(self.BASE, [None])
        self.assertEqual(r.status_code, 200)
        args = client.exec.call_args[0][1]
        self.assertIn('pending', args)
        self.assertNotIn('submitted', args)

    def test_duplicate_is_skipped(self):
        r, client = self._post({**self.BASE, 'env': '무난'}, [{'intake_id': 'X'}])
        self.assertEqual(r.json()['skipped'], True)
        client.exec.assert_not_called()

    def test_helpers_carried_with_sabun_and_name_fallback(self):
        # 추첨 낙첨자(조력자): 사번 있으면 그대로, 'existing' placeholder면 이름으로 MEMBERS 조회
        payload = {**self.BASE, 'env': '무난', 'introducer': '당첨', 'introducerSabun': 'S1',
                   'helperNames': ['낙첨A', '낙첨B'], 'helperSabuns': ['S2', 'existing']}
        r, client = self._post(payload, [None, {'member_id': 'S3'}])
        self.assertEqual(r.status_code, 200)
        args = client.exec.call_args[0][1]
        self.assertIn('S1', args)
        self.assertIn('S2, S3', args)


class DailyReportErrorTests(SimpleTestCase):
    def test_unexpected_exception_returns_readable_message(self):
        # 빈 알림창 방지: 예상 못 한 예외도 {success:false, message}로 내려가야 함
        client = MagicMock()
        client.query_one.side_effect = RuntimeError('boom')
        with patch('api.auth.gate.auth_jwt.verify', return_value={'sabun': 'S1'}), \
                patch('api.views.daily_report.DataRouterClient', return_value=client):
            r = self.client.post('/api/daily-report', data=json.dumps({'name': '홍길동'}),
                                 content_type='application/json', HTTP_AUTHORIZATION='Bearer x')
        self.assertEqual(r.status_code, 500)
        self.assertFalse(r.json()['success'])
        self.assertIn('boom', r.json()['message'])


class TeacherAssignTests(SimpleTestCase):
    ROW = {'sarang_id': 'SID', 'name': '최지수', 'hab_jae_yang_id': 'HJ1'}

    def _run(self, raw, query_results):
        from api.views.internal_telegram import _assign_teacher
        client = MagicMock()
        client.query_one.side_effect = query_results
        with patch('api.views.internal_telegram.refresh_matching_dashboard_for_sarang') as refresh:
            return _assign_teacher(client, 'EF420476', raw), client, refresh

    def test_success_updates_teacher_and_refreshes_dashboard(self):
        res, client, refresh = self._run('김교사', [self.ROW, {'member_id': 'T1'}])
        self.assertTrue(res['ok'])
        self.assertEqual(client.exec.call_args[0][1], ['T1', None, 'HJ1'])
        refresh.assert_called_once()

    def test_other_region_teacher_stored_as_override(self):
        res, client, _ = self._run('이명훈(타지역)', [self.ROW])
        self.assertTrue(res['ok'])
        self.assertEqual(client.exec.call_args[0][1], [None, '이명훈(타지역)', 'HJ1'])

    def test_unknown_teacher_name_changes_nothing(self):
        res, client, refresh = self._run('없는사람', [self.ROW, None])
        self.assertFalse(res['ok'])
        client.exec.assert_not_called()
        refresh.assert_not_called()

    def test_unknown_short_code_changes_nothing(self):
        res, client, _ = self._run('김교사', [None])
        self.assertFalse(res['ok'])
        client.exec.assert_not_called()

    def test_dash_clears_teacher(self):
        res, client, refresh = self._run('-', [self.ROW])
        self.assertTrue(res['ok'])
        self.assertIn('해제', res['message'])
        self.assertEqual(client.exec.call_args[0][1], [None, None, 'HJ1'])
        refresh.assert_called_once()


class ProspectDashboardDateTests(SimpleTestCase):
    def test_group_by_fix_date_then_approval_date(self):
        from datetime import date
        from api.telegram.prospect_dashboard import _display_date
        today = date(2026, 11, 11)
        # 재가 전 → 만남 픽스 날
        self.assertEqual(_display_date({'approval_status': 'pending', 'fix_date': '2026-11-08', 'hj_date': '2026-11-09'}, today), date(2026, 11, 8))
        # 재가 후 → 재가한 날
        self.assertEqual(_display_date({'approval_status': 'approved', 'appr_date': '2026-11-10', 'fix_date': '2026-11-08'}, today), date(2026, 11, 10))
        # 만남 픽스 기록 없음(합재양 바로 등록) → 합재양 작성일
        self.assertEqual(_display_date({'approval_status': 'pending', 'fix_date': None, 'hj_date': '2026-11-09'}, today), date(2026, 11, 9))
        # 재가됐지만 재가 기록 없음(옛 데이터) → 만남 픽스 날
        self.assertEqual(_display_date({'approval_status': 'approved', 'appr_date': None, 'fix_date': '2026-11-08'}, today), date(2026, 11, 8))
        # 재가 전, 만남이 3일 넘게 뒤 → 만남 3일 전으로 당김
        self.assertEqual(_display_date({'approval_status': 'pending', 'fix_date': '2026-11-04', 'mt_date': '2026-11-30'}, today), date(2026, 11, 27))
        # 만남이 3일 이내 → 그대로
        self.assertEqual(_display_date({'approval_status': 'pending', 'fix_date': '2026-11-12', 'mt_date': '2026-11-15'}, today), date(2026, 11, 12))

    def test_approved_kept_two_days_after_approval(self):
        from datetime import date
        from api.telegram.prospect_dashboard import _approved_expired
        cutoff = date(2026, 9, 26)
        old_find = date(2026, 9, 23)
        self.assertFalse(_approved_expired({'approval_status': 'approved', 'appr_date': '2026-09-28'}, old_find, cutoff))
        self.assertTrue(_approved_expired({'approval_status': 'approved', 'appr_date': '2026-09-25'}, old_find, cutoff))
        self.assertTrue(_approved_expired({'approval_status': 'approved', 'appr_date': None}, old_find, cutoff))
        self.assertFalse(_approved_expired({'approval_status': 'pending', 'appr_date': None}, old_find, cutoff))


class ActivityGroupTests(SimpleTestCase):
    def test_new_criteria_groups(self):
        from api.telegram.team_stats import _activity_group
        from api.views.daily_report import _ACTIVITY_CODE_TO_KO, _ACTIVITY_KO_TO_CODE
        # 2026-11-22 기준 환산 — 대면·전단지·오프찾 → A, 비대면 → 대체
        self.assertEqual(_activity_group('offlineSearch'), 'offline')
        self.assertEqual(_activity_group('flyer'), 'offline')
        self.assertEqual(_activity_group('online'), 'substitute')
        self.assertEqual(_activity_group('offlineB'), 'offlineB')
        self.assertEqual(_activity_group('substitute'), 'substitute')
        self.assertIsNone(_activity_group('none'))
        self.assertEqual(_ACTIVITY_CODE_TO_KO['flyer'], '대면 활동 A단계!')
        self.assertEqual(_ACTIVITY_CODE_TO_KO['online'], '대체 활동!')
        self.assertEqual(_ACTIVITY_KO_TO_CODE['대면 활동 B단계!'], 'offlineB')
        self.assertEqual(_ACTIVITY_KO_TO_CODE['전단지 활동!'], 'offline')


class TruncTests(SimpleTestCase):
    def test_char_columns_keep_full_korean_length(self):
        from api.views.assets import _trunc, _trunc_chars
        text = '가' * 100
        self.assertEqual(len(_trunc_chars(text, 100)), 100)   # 100 CHAR 컬럼 → 100자 그대로
        self.assertEqual(len(_trunc(text, 100)), 33)           # 바이트 기준이면 33자로 잘리던 문제
        self.assertEqual(_trunc_chars(None, 100), None)
        self.assertLessEqual(len(_trunc('가' * 200, 255).encode('utf-8')), 255)  # 바이트 컬럼(ETC)은 여전히 바이트 한도

    def test_etc_allows_1000_korean_chars(self):
        from api.views.assets import _trunc_chars
        self.assertEqual(len(_trunc_chars('가' * 1200, 1000)), 1000)


class GroupLeadScopeTests(SimpleTestCase):
    def test_widest_tier_wins_for_concurrent_positions(self):
        from api.views.short_card import _tier_rank
        self.assertEqual(min(['area_lead', 'group_lead'], key=_tier_rank), 'group_lead')
        self.assertEqual(min(['group_lead', 'team_evangelist'], key=_tier_rank), 'team_evangelist')
        self.assertEqual(min(['general', 'sub_area_lead'], key=_tier_rank), 'sub_area_lead')

    def test_group_scope_covers_group_districts(self):
        from api.views.short_card import _scope_sql
        sql, args = _scope_sql({'position_code': 'group_lead', 'region_code': '3', 'district_code': '2',
                                'group_districts': ['1', '2', '3']}, 'S')
        self.assertIn('DISTRICT_CODE IN (:2, :3, :4)', sql)
        self.assertEqual(args, ['3', '1', '2', '3'])

    def test_group_lead_without_group_sees_nothing_extra(self):
        from api.views.short_card import _scope_sql
        sql, args = _scope_sql({'position_code': 'group_lead', 'region_code': '3', 'district_code': None,
                                'group_districts': []}, 'S')
        self.assertEqual(args, ['3', '__none__'])


class SproutApprovalTests(SimpleTestCase):
    FULL = {'gender': '남', 'age': '22', 'relation': 'x', 'phone': 'x', 'residence': 'x', 'school_major': 'x',
            'personality': 'x', 'hobby': 'x', 'has_partner': 'x', 'family_relation': 'x', 'environment': 'x',
            'desired_image': 'x', 'recent_concern': 'x', 'family_atmosphere': 'x', 'human_relations': 'x'}

    def test_stage2_plus_approval_is_sprout(self):
        from api.views.short_card import _journal_stage
        self.assertEqual(_journal_stage({**self.FULL, 'sprout_status': None}), '새싹')
        self.assertEqual(_journal_stage({**self.FULL, 'sprout_status': 'pending'}), '새싹')
        # 3단계까지 다 채운 떡잎은 꽃(밭 게임 1차)
        self.assertEqual(_journal_stage({**self.FULL, 'sprout_status': 'approved'}), '꽃')
        # 3단계는 비어도 2단계까지 채우고 재가되면 떡잎(2026-10-05)
        no3 = {**self.FULL, 'desired_image': None, 'recent_concern': None, 'family_atmosphere': None, 'human_relations': None}
        self.assertEqual(_journal_stage({**no3, 'sprout_status': 'approved'}), '떡잎')
        self.assertEqual(_journal_stage({**self.FULL, 'hobby': None, 'sprout_status': 'approved'}), '씨앗')

    def test_who_can_decide_sprout(self):
        from api.views.short_card import _can_decide_sprout
        lead = {'position_code': 'group_lead', 'region_code': '3', 'group_districts': ['1', '2']}
        self.assertTrue(_can_decide_sprout(lead, '3', '2'))
        self.assertFalse(_can_decide_sprout(lead, '3', '4'))   # 다른 반 구역
        self.assertFalse(_can_decide_sprout(lead, '5', '1'))   # 다른 지역
        self.assertTrue(_can_decide_sprout({'position_code': 'team_evangelist', 'region_code': '3', 'group_districts': []}, '3', '4'))
        self.assertFalse(_can_decide_sprout({'position_code': 'area_lead', 'region_code': '3', 'group_districts': []}, '3', '1'))
        self.assertTrue(_can_decide_sprout({'position_code': 'admin', 'region_code': None, 'group_districts': []}, '6', '1'))


class ReferralCodeTests(SimpleTestCase):
    def test_code_is_stable_16_chars_and_secret_dependent(self):
        from api.util.referral import referral_code
        a = referral_code('10001', 'secret-a')
        self.assertEqual(a, referral_code('10001', 'secret-a'))
        self.assertEqual(len(a), 16)
        self.assertNotIn('10001', a)
        self.assertNotEqual(a, referral_code('10001', 'secret-b'))
        self.assertNotEqual(a, referral_code('10002', 'secret-a'))

    def test_batch_resolve_matches_without_member_id(self):
        from api.util import referral
        rows = [{'member_id': '10001', 'name': '홍길동', 'region_code': '3'},
                {'member_id': '10002', 'name': '김철수', 'region_code': '6'}]
        code = referral.referral_code('10002', 's')
        with patch.object(referral, 'DataRouterClient') as dr:
            dr.return_value.query.return_value = rows
            out = referral.resolve_referral_codes([code, 'nomatch', ''], 's')
        self.assertEqual(out, {code: {'name': '김철수', 'region': '6'}})

    @override_settings(PIONEER_INTERNAL_KEY='k')
    def test_resolve_endpoint_requires_key(self):
        r = self.client.post('/api/referral/resolve', data=json.dumps({'codes': ['x']}), content_type='application/json')
        self.assertEqual(r.status_code, 401)
        r = self.client.post('/api/referral/resolve', data=json.dumps({'codes': ['x']}),
                             content_type='application/json', HTTP_X_PIONEER_KEY='wrong')
        self.assertEqual(r.status_code, 401)


class SproutDeciderTests(SimpleTestCase):
    def test_region_lead_decides_any_region(self):
        from api.views.short_card import _can_decide_sprout
        ctx = {'position_code': 'region_lead', 'region_code': '1', 'district_code': '1', 'group_districts': []}
        self.assertTrue(_can_decide_sprout(ctx, '6', '3'))
        team_lead = {**ctx, 'position_code': 'team_lead'}
        self.assertFalse(_can_decide_sprout(team_lead, '6', '3'))
        self.assertTrue(_can_decide_sprout(team_lead, '1', '3'))
        self.assertTrue(_can_decide_sprout({**ctx, 'position_code': 'region_general_secretary'}, '6', '3'))
        for code in ('region_clerk', 'region_mission_clerk'):
            self.assertFalse(_can_decide_sprout({**ctx, 'position_code': code}, '1', '1'))


class SproutBoardTests(SimpleTestCase):
    def test_rich_blocks_counts_districts_and_roster(self):
        from api.telegram import sprout_board as b
        full = {f: 'x' for f in ['age', 'gender', 'phone', 'residence', 'school_major', 'environment', 'relation',
                                 'personality', 'hobby', 'has_partner', 'family_relation', 'desired_image',
                                 'recent_concern', 'family_atmosphere', 'human_relations']}
        groups = [{'region_code': '1', 'group_name': '1반', 'district_codes': '1,2'},
                  {'region_code': '1', 'group_name': '2반', 'district_codes': '3'}]
        cards = [{**full, 'region_code': '1', 'district_code': '1', 'name': '<지인>', 'author_name': '인도자', 'sprout_status': 'approved'},
                 {**full, 'region_code': '1', 'district_code': '3', 'name': 'b', 'author_name': 'c', 'sprout_status': 'pending'}]
        districts = [{'region_code': '1', 'district_code': d} for d in ('1', '2', '3')]
        with patch.object(b, '_fetch', return_value=(groups, cards, districts)):
            blocks = b.build_blocks(None)
        main = blocks[4]['blocks'][0]['cells']
        texts = lambda row: [c['text']['text'] if isinstance(c['text'], dict) else c['text'] for c in row]
        self.assertEqual(texts(main[0]), ['지역', '반', '반', '합계', '대기'])
        self.assertEqual(texts(main[1]), ['1지역', '1반 1/5', '2반 0/5', '1/10', '1'])
        self.assertEqual(texts(blocks[2]['blocks'][0]['cells'][1]), ['1지역', '1', '0', '0', '1'])
        roster = blocks[3]['blocks'][0]['blocks'][0]['cells']
        self.assertEqual(texts(roster[1]), ['1구역', '<지인>', '인도자'])


class RegionShedBoardTests(SimpleTestCase):
    def test_region_group_resolves_to_single_region(self):
        from api.telegram import shed_union_dashboards as u
        self.assertEqual(u._union_regions(None, '3'), ['3'])
        self.assertEqual(u._team_id_for_group('3'), '3')
        self.assertEqual(u._team_id_for_group('135'), '135 연합')
        self.assertEqual(u._group_label('3'), '3지역')
        self.assertEqual(u._group_label('246'), '질적찾기')

    def test_region_timetable_uses_135_style(self):
        from api.telegram.shed_union_dashboards import _sched_person
        r = {'caller_name': None, 'introducer_name': '유입', 'sender_name': '선문자'}
        self.assertEqual(_sched_person('4', r), '선문자')
        self.assertEqual(_sched_person('246', r), '유입')


@override_settings(TG_CALLBACK_HMAC_SECRET='s')
class TelegramMatchResultTests(SimpleTestCase):
    ROW = {'sarang_id': 'A' * 24 + '36017851', 'name': '홍길동', 'mt': '10/08 19:00'}

    def _run(self, code):
        from api.telegram import match_result_input as m
        sent = []
        with patch.object(m, '_find_open', return_value=self.ROW), \
             patch.object(m.tel_router_client, 'enqueue', side_effect=lambda meth, p, **k: sent.append((meth, p))), \
             patch('api.views.assets.record_match_result', return_value=True) as rmr, \
             patch('api.views.assets.record_postpone', return_value=True) as rp, \
             patch('api.telegram.final_report_gate._any_locked', return_value=False):
            toast = m.handle_callback(None, f'36017851.{code}', -100123, 7, lambda c, sid: 'actor')
        return toast, sent, rmr, rp

    def test_parse_date(self):
        import datetime
        from api.telegram.match_result_input import parse_date
        today = datetime.date(2026, 10, 8)
        self.assertEqual(parse_date('10/12 19:00', today), '2026-10-12 19:00')
        self.assertEqual(parse_date('10.12 7시', today), '2026-10-12 07:00')
        self.assertEqual(parse_date('1/3 19:30', today), '2027-01-03 19:30')
        self.assertIsNone(parse_date('내일 저녁', today))

    def test_callback_data_fits_telegram_limit(self):
        from api.telegram.match_result_input import _cb
        self.assertLessEqual(len(_cb(-1001234567890, '36017851', 'U4').encode()), 64)

    def test_sub_reason_records_result(self):
        _, sent, rmr, _ = self._run('U2')
        rmr.assert_called_once_with(None, self.ROW['sarang_id'], 'UNFIT', 'PERSONALITY_UNFIT')
        self.assertIn('인성비합 입력 완료', sent[-1][1]['text'])

    def test_consult_win_and_undecided_postpone(self):
        _, _, rmr, _ = self._run('W')
        rmr.assert_called_once_with(None, self.ROW['sarang_id'], 'CONSULT_WIN', None)
        _, _, _, rp = self._run('S0')
        rp.assert_called_once_with(None, self.ROW['sarang_id'], '2차만남', '미정', 'actor', sub_reason=None)

    def test_postpone_prompt_carries_tag(self):
        # 밀림은 사유 먼저(D → D1/D2 버튼), 사유를 고르면 날짜 안내에 사유 번호까지 꼬리표로
        _, sent, rmr, rp = self._run('D')
        self.assertIn('밀림 사유', sent[-1][1]['text'])
        _, sent, rmr, rp = self._run('D2')
        self.assertIn('#r_36017851D2', sent[-1][1]['text'])
        rmr.assert_not_called(); rp.assert_not_called()

    def test_flat_list_buttons(self):
        # 13개 목록(2026-11-25) — 끝나는 건 바로 저장, 2차 단기/장기는 날짜 안내에 꼬리표
        from api.telegram.match_result_input import FLAT, _result_keyboard, parse_kind
        self.assertEqual(len(FLAT), 13)
        # 만남 O/X 먼저(2026-12-26 이어진) — 처음엔 두 버튼, 고른 뒤엔 그쪽 결과만 + 뒤로. 둘을 합치면 13개 결과가 다 나옴
        kb = _result_keyboard(-100123, '36017851')
        self.assertEqual(sum(len(r) for r in kb['inline_keyboard']), 2)
        shown = {b['text'] for met in (True, False) for r in _result_keyboard(-100123, '36017851', met)['inline_keyboard'][:-1] for b in r}
        self.assertEqual(shown, {label for label, _ in FLAT})
        _, sent, rmr, _ = self._run('E2')  # 갈급부족은 바로 저장
        rmr.assert_called_once_with(None, self.ROW['sarang_id'], 'DROPOUT', 'LACK_OF_THIRST')
        self.assertIn('갈급부족 입력 완료', sent[-1][1]['text'])
        _, sent, _, _ = self._run('S2')
        self.assertIn('#r_36017851S2', sent[-1][1]['text'])
        self.assertIn('2차만남(장기)', sent[-1][1]['text'])
        _, _, _, rp = self._run('S10')
        rp.assert_called_once_with(None, self.ROW['sarang_id'], '2차만남', '미정', 'actor', sub_reason='SECOND_SHORT')
        self.assertEqual(parse_kind('S1'), ('S', ('단기', 'SECOND_SHORT')))

    def test_delay_reason_undecided_and_kind(self):
        from api.telegram.match_result_input import parse_kind
        _, sent, _, rp = self._run('D10')
        rp.assert_called_once_with(None, self.ROW['sarang_id'], '밀림처리', '미정', 'actor', sub_reason='DELAY_RECRUIT_POSTPONE')
        self.assertIn('섭외자미룸', sent[-1][1]['text'])
        self.assertEqual(parse_kind('D2'), ('D', ('교사못구함', 'DELAY_NO_TEACHER')))
        self.assertEqual(parse_kind('D'), ('D', None))  # 사유 기능 전에 보낸 안내 메시지
        self.assertIsNone(parse_kind('D9'))


class TelegramNameCommandTests(SimpleTestCase):
    def _post(self, body, found):
        from api.views import internal_telegram as it
        with patch.object(it, 'check_internal_auth', return_value=True), \
             patch.object(it, 'DataRouterClient'), \
             patch.object(it, 'find_open_matches', return_value=found), \
             patch.object(it, '_assign_teacher', return_value={'ok': True, 'message': 'done'}) as assign:
            r = self.client.post('/internal/telegram/teacher-assign', data=json.dumps(body), content_type='application/json')
        return json.loads(r.content), assign

    def test_teacher_by_name(self):
        one = [{'sarang_id': 'x', 'short': 'AB12CD34', 'name': '홍길동', 'mt': '10/08 19:00', 'guide': '나유진'}]
        res, assign = self._post({'name': '홍길동', 'teacherName': '김철수', 'chatId': -1}, one)
        assign.assert_called_once()
        self.assertEqual(assign.call_args[0][1:], ('AB12CD34', '김철수'))
        two = one + [{**one[0], 'short': 'FF00FF00', 'mt': '10/09 18:00'}]
        res, assign = self._post({'name': '홍길동', 'teacherName': '김철수', 'chatId': -1}, two)
        assign.assert_not_called()
        self.assertIn('2명', res['message'])
        self.assertIn('/t_ff00ff00 김철수', res['message'])
        res, _ = self._post({'name': '없음', 'teacherName': '김철수', 'chatId': -1}, [])
        self.assertIn('못 찾았어', res['message'])


class JournalEditPermissionTests(SimpleTestCase):
    def test_author_or_district_lead(self):
        from api.views.short_card import _can_edit_journal
        client = MagicMock()
        self.assertTrue(_can_edit_journal(client, 'A', 'A'))
        client.query_one.assert_not_called()
        client.query_one.return_value = {'ok': '1'}
        self.assertTrue(_can_edit_journal(client, 'LEAD', 'A'))
        self.assertEqual(client.query_one.call_args[0][1], ['A', 'LEAD'])
        client.query_one.return_value = None
        self.assertFalse(_can_edit_journal(client, 'OTHER', 'A'))


class ShedGachaRegionTests(SimpleTestCase):
    def _run(self, region, rnd):
        from api.views import assets
        f = assets.run_shed_gacha
        while hasattr(f, '__wrapped__'):
            f = f.__wrapped__
        client = MagicMock()
        client.query_one.return_value = {'introducer_member_id': 'INFLOW', 'region_code': region, **getattr(self, 'extra', {})}
        client.exec.return_value = 1
        req = MagicMock(method='POST', body=json.dumps({'docId': 'S', 'inflowName': '유입', 'tmName': '티엠'}).encode())
        with patch.object(assets, 'DataRouterClient', return_value=client), \
             patch.object(assets, '_member_id_by_name', return_value='TM'), \
             patch.object(assets, 'send_habjaeyang_to_telegram'), \
             patch.object(assets.random, 'random', return_value=rnd) as roll:
            res = json.loads(f(req).content)
        return res, client.exec.call_args[0][1][0], roll

    def test_roulette_only_in_regions_1_and_5(self):
        res, guide, roll = self._run('1', 0.3)
        self.assertEqual((res['roulette'], res['winner'], guide), (True, 'tm', 'TM'))
        res, guide, _ = self._run('5', 0.9)
        self.assertEqual((res['winner'], guide), ('inflow', 'INFLOW'))
        res, guide, roll = self._run('3', 0.0)
        self.assertEqual((res['roulette'], res['winner'], guide), (False, 'inflow', 'INFLOW'))
        roll.assert_not_called()


class ShedGachaPublicTests(ShedGachaRegionTests):
    def test_roulette_only_in_regions_1_and_5(self):
        pass  # 부모 케이스는 공개 아님 — 여기선 공개 건만

    def test_public_item_always_goes_to_tm(self):
        import datetime
        from django.utils import timezone
        today = timezone.localdate()
        old = (today - datetime.timedelta(days=5)).isoformat()
        self.extra = {'received_day': '2026-10-08', 'inflow_day': old, 'calls': '0'}
        res, guide, roll = self._run('3', 0.99)  # 룰렛 없는 지역이어도
        self.assertEqual((res['public'], res['winner'], guide), (True, 'tm', 'TM'))
        res, guide, roll = self._run('1', 0.99)  # 룰렛 지역이어도 룰렛 안 돌림
        self.assertEqual((res['roulette'], res['winner']), (False, 'tm'))
        roll.assert_not_called()
        self.extra = {'received_day': '2026-10-08', 'inflow_day': today.isoformat(), 'calls': '4'}
        res, _, _ = self._run('3', 0.0)
        self.assertEqual(res['winner'], 'tm')
        self.extra = {'received_day': '2026-10-01', 'inflow_day': old, 'calls': '9'}  # 합당한자 이전 건은 해당 없음
        res, guide, _ = self._run('3', 0.0)
        self.assertEqual((res['public'], guide), (False, 'INFLOW'))


class FarmGameTests(SimpleTestCase):
    def test_species_is_stable_and_weighted(self):
        from collections import Counter
        from api.views.farm import plant_species
        self.assertEqual(plant_species('ABC'), plant_species('ABC'))
        n = 20000
        counts = Counter(plant_species(f'{i:032X}')['rarity'] for i in range(n))
        self.assertAlmostEqual(counts['common'] / n, 0.75, delta=0.03)
        self.assertAlmostEqual(counts['rare'] / n, 0.20, delta=0.03)
        self.assertAlmostEqual(counts['legend'] / n, 0.05, delta=0.02)

    def test_missing_rewards_cumulative_and_only_mine(self):
        from api.views.farm import missing_stage_rewards
        cards = [{'member_id': 'me', 'short_card_id': 'A', 'stage': '떡잎'},
                 {'member_id': 'other', 'short_card_id': 'B', 'stage': '꽃'}]
        got = {('stage_씨앗', 'A')}
        self.assertEqual(missing_stage_rewards(cards, 'me', got),
                         [('stage_새싹', 'A', 3), ('stage_떡잎', 'A', 10)])

    def test_award_returns_balance_and_gain(self):
        from api.views.farm import award_stage_sunshine
        client = MagicMock()
        client.query.return_value = [{'reason': 'stage_씨앗', 'ref_id': 'A', 'amount': '1'}]
        client.exec.return_value = 1
        bal, gained = award_stage_sunshine(client, 'me', [{'member_id': 'me', 'short_card_id': 'A', 'stage': '새싹'}])
        self.assertEqual((bal, gained), (4, 3))
        sql, args = client.exec.call_args[0]
        self.assertIn('IGNORE_ROW_ON_DUPKEY_INDEX', sql)
        self.assertEqual(args, ['me', 'stage_새싹', 'A', 3])

    def test_award_rechecks_balance_on_race(self):
        from api.views.farm import award_stage_sunshine
        client = MagicMock()
        client.query.return_value = []
        client.exec.return_value = 0            # 다른 요청이 먼저 넣음
        client.query_one.return_value = {'total': '1'}
        self.assertEqual(award_stage_sunshine(client, 'me', [{'member_id': 'me', 'short_card_id': 'A', 'stage': '씨앗'}]), (1, 1))


class LastMeetDateTests(SimpleTestCase):
    def test_last_at_follows_latest_scheduled_meeting(self):
        from api.views.erp import _match_summary
        m = lambda d, a, at, res=None: {'match_degree': str(d), 'attempt_count': str(a), 'matched_at': at, 'result': res, 'result_label': None}
        # 매칭 이력 없음 → 합재양 만남 예정일
        self.assertEqual(_match_summary([], '2026-11-24T14:00')['last_at'], '2026-11-24T14:00')
        # 1차 24일 → 2차 26일로 잡히면 26일
        self.assertEqual(_match_summary([m(1, 1, '2026-11-24T14:00Z', 'SECOND_MEET'), m(2, 1, '2026-11-26T14:00Z')], None)['last_at'], '2026-11-26T14:00Z')
        # 밀림 다음 날짜가 아직 미정이면 마지막으로 잡혔던 날
        self.assertEqual(_match_summary([m(1, 1, '2026-11-24T14:00Z', 'DELAY'), m(1, 2, None)], None)['last_at'], '2026-11-24T14:00Z')

    def test_meets_one_row_per_meeting(self):
        from api.views.erp import _match_summary
        m = lambda d, a, at, res=None, lab=None: {'match_degree': str(d), 'attempt_count': str(a), 'matched_at': at,
                                                 'result': res, 'result_label': lab}
        # 1차 11/28 → 2차 11/29: 두 줄, 1차 결과에 2차 날짜
        meets = _match_summary([m(2, 1, '2026-11-29T14:00Z'), m(1, 1, '2026-11-28T14:00Z', 'SECOND_MEET', '2차만남')], None)['meets']
        self.assertEqual([(x['stage'], x['at'][:10], x['result']) for x in meets],
                         [('1차', '2026-11-28', '2차만남(11/29)'), ('2차', '2026-11-29', '진행 예정')])
        self.assertEqual(meets[0]['term'], '단기')
        # 이력 없음 → 합재양 예정일 한 줄
        self.assertEqual(_match_summary([], '2026-11-24T14:00')['meets'][0]['at'], '2026-11-24T14:00')


class MatchingBoardTests(SimpleTestCase):
    """지역 매칭현황판 — 2차 날짜 미정은 맨 아래 '언제 만나시나요', 수지역은 오늘~4일 뒤까지(2026-11-25)"""

    def _row(self, sid, deg, date, result, name):
        return {'sarang_id': sid, 'match_id': f'{sid}{deg}', 'match_degree': str(deg), 'attempt_count': '1',
                'mt_date': date, 'mt_time': '17:00' if date else None, 'result': result,
                'result_label': '2차만남' if result else None, 'sub_reason_label': None,
                'pi_name': name, 'guide_name': '인도', 'teacher_name': '', 'region': '1'}

    @patch('api.telegram.matching_dashboard.timezone.localdate')
    def test_second_meet_undated_listed_at_bottom(self, today):
        import datetime
        from api.telegram.matching_dashboard import _build_text
        today.return_value = datetime.date(2026, 11, 25)
        rows = [self._row('A', 1, '2026-11-24', 'SECOND_MEET', '홍길동'), self._row('A', 2, None, None, '홍길동'),
                self._row('B', 1, '2026-11-29', None, '김철수')]
        text = _build_text('1', rows)
        self.assertIn('🤔 2차 언제 만나시나요~?\n<code>홍길동|인도|</code>', text)
        self.assertNotIn('날짜 미정', text)
        self.assertIn('김철수', _build_text('수지역', rows))  # 4일 뒤(11/29)까지 보임
        self.assertIn('\n1지역|17:00|김철수|인도||\n', _build_text('수지역', rows))  # 수지역 판은 <code> 없이
        rows[2]['mt_date'] = '2026-11-30'
        self.assertNotIn('김철수', _build_text('수지역', rows).split('<blockquote')[0])

    @patch('api.telegram.matching_dashboard.timezone.localdate')
    def test_undated_result_uses_next_date(self, today):
        # 1차 날짜가 비고 결과(2차만남)만 난 건 — 다음 시도 날짜로 판단해 '날짜 미정'에 계속 남지 않게(2026-11-28)
        import datetime
        from api.telegram.matching_dashboard import _build_text
        today.return_value = datetime.date(2026, 11, 28)
        rows = [self._row('A', 1, None, 'SECOND_MEET', '홍길동'), self._row('A', 2, '2026-11-27', 'DROPOUT', '홍길동')]
        self.assertNotIn('날짜 미정', _build_text('수지역', rows))  # 지난 날짜라 수지역 판에선 바로 빠짐
        self.assertIn('날짜 미정', _build_text('1', rows))  # 지역 판은 2일 유예
        today.return_value = datetime.date(2026, 11, 30)
        self.assertNotIn('날짜 미정', _build_text('1', rows))


class MatchingCronSplitTests(SimpleTestCase):
    """매칭현황판 크론 payload로 방 나누기 — 지역판 매시간, 수지역판 3시간(2026-11-25)"""

    def _run(self, body):
        from django.test import RequestFactory
        from api.views import cron_internal
        req = RequestFactory().post('/internal/cron/send-matching-dashboard', data=json.dumps(body), content_type='application/json')
        with patch.object(cron_internal, 'check_internal_auth', return_value=True), \
                patch.object(cron_internal, 'DataRouterClient'), \
                patch.object(cron_internal, 'list_prospect_chat_team_ids', return_value=['1', '2', '수지역']), \
                patch.object(cron_internal, 'send_fresh_matching_dashboard', return_value={'sent': True}):
            return set(json.loads(cron_internal.send_matching_dashboard(req).content)['results'])

    def test_split(self):
        self.assertEqual(self._run({'exclude': ['수지역']}), {'1', '2'})
        self.assertEqual(self._run({'only': ['수지역']}), {'수지역'})
        self.assertEqual(self._run({}), {'1', '2', '수지역'})


class MatchMetSplitTests(TelegramMatchResultTests):
    """경계심·중복섭외·정신질환·인성비합 — 만났으면 ⭕️(탈락·비합), 안 만났으면 ❌(취소)(2026-11-25)"""

    def test_met_result_mapping(self):
        from api.views.assets import met_result
        self.assertEqual(met_result('경계심', True), ('DROPOUT', 'WARINESS'))
        self.assertEqual(met_result('경계심', False), ('CANCEL', 'WARINESS'))
        self.assertEqual(met_result('정신질환', False), ('CANCEL', 'MENTAL_HEALTH'))
        self.assertEqual(met_result('정신질환', None), ('UNFIT', 'MENTAL_HEALTH'))  # 안 물어본 옛 화면
        self.assertEqual(met_result('갈급부족', True), ('DROPOUT', 'LACK_OF_THIRST'))

    def test_telegram_asks_then_records(self):
        _, sent, rmr, _ = self._run('E4')
        rmr.assert_not_called()
        self.assertIn('섭외자를 만났어?', sent[-1][1]['text'])
        _, sent, rmr, _ = self._run('E4m')
        rmr.assert_called_once_with(None, self.ROW['sarang_id'], 'DROPOUT', 'WARINESS')
        self.assertIn('경계심(만남) 입력 완료', sent[-1][1]['text'])
        _, _, rmr, _ = self._run('E7n')
        rmr.assert_called_once_with(None, self.ROW['sarang_id'], 'CANCEL', 'PERSONALITY_UNFIT')


class GuideLeafTests(TelegramMatchResultTests):
    """만남 진행 결과면 인도잎 투입 O/X를 받아 직전 만남 시도에 저장(2026-12-22)"""

    def test_met_result_asks_leaf_cancel_does_not(self):
        _, sent, _, _ = self._run('W')
        self.assertIn('인도잎 투입했어?', sent[-1][1]['text'])
        _, sent, _, _ = self._run('E1')  # 연락두절 — 취소라 안 물어봄
        self.assertNotIn('인도잎', sent[-1][1]['text'])
        _, sent, _, _ = self._run('E4n')  # 경계심(안 만남) — 취소
        self.assertNotIn('인도잎', sent[-1][1]['text'])

    def test_leaf_button_saves(self):
        from api.telegram import match_result_input as m
        last = {'sarang_id': 'S1', 'name': '홍길동', 'mt': '10/08 19:00', 'label': '상담연결'}
        sent = []
        with patch.object(m, '_last_result', return_value=last), \
             patch.object(m.tel_router_client, 'enqueue', side_effect=lambda meth, p, **k: sent.append((meth, p))), \
             patch('api.views.assets.set_guide_leaf', return_value=True) as sgl:
            m.handle_callback(None, '36017851.L0', -100123, 7, lambda c, sid: 'actor')
        sgl.assert_called_once_with(None, 'S1', False)
        self.assertIn('인도잎 ❌ 미투입', sent[-1][1]['text'])

    def test_set_guide_leaf_targets_latest_met_attempt(self):
        from api.views.assets import set_guide_leaf
        client = MagicMock()
        client.query_one.return_value = {'match_id': 'M2'}
        self.assertTrue(set_guide_leaf(client, 'S1', True))
        self.assertIn("RESULT IN ('UNFIT', 'DROPOUT', 'SECOND_MEET', 'CONSULT_WIN')", client.query_one.call_args[0][0])
        client.exec.assert_called_once_with('UPDATE SARANG_MATCH_HISTORIES SET GUIDE_LEAF_JOINED = :1 WHERE MATCH_ID = :2', [1, 'M2'])
        client.query_one.return_value = None
        self.assertFalse(set_guide_leaf(client, 'S1', False))


class MatchAlertsTests(SimpleTestCase):
    """전도팀장 취합방 알림 — 이름 수정·결과 수정·2시간 결과 미입력(2026-12-26)"""

    def _patches(self, m, sent):
        return (patch.object(m, 'load_team_config', return_value={'finalReportChatId': '-100FR'}),
                patch.object(m, 'team_for_sarang', return_value='3'),
                patch.object(m.tel_router_client, 'enqueue', side_effect=lambda meth, p, **k: sent.append(p)))

    def test_name_change(self):
        from api.telegram import match_alerts as m
        sent = []
        a, b, c = self._patches(m, sent)
        client = MagicMock()
        client.query.return_value = [{'member_id': '00360322-00097', 'name': '신예은', 'telegram_id': None},
                                     {'member_id': '00380415-00068', 'name': '이어진', 'telegram_id': '111'}]
        client.query_one.return_value = {'mt': '2026-12-26 19:00'}
        with a, b, c:
            m.notify_name_change(client, 'S1', '김철수', '김철민', '홍길동')
            m.notify_name_change(client, 'S1', '김철민', '김철민', '홍길동')  # 안 바뀌면 안 보냄
        self.assertEqual(len(sent), 1)
        self.assertIn('\n<a href="tg://user?id=111">이어진</a> 신예은', sent[0]['text'])  # 지정 순서, 미연결은 이름만
        self.assertEqual(sent[0]['chat_id'], '-100FR')
        self.assertIn('3지역 · 12/26(토) 19:00 만남\n이름: 김철수 → <b>김철민</b>', sent[0]['text'])
        self.assertIn('수정: 홍길동', sent[0]['text'])

    def test_result_reminders(self):
        """지역별 만남취합창 — 전팀+인도자, 교사는 인도자와 같은 지역일 때만(2026-12-30)"""
        from api.telegram import match_alerts as m
        client = MagicMock()
        client.query.return_value = [
            {'sarang_id': 'a' * 24 + '36017851', 'name': '김철민', 'mt': '12/26 19:00', 'team': '3',
             'g_name': '인도A', 'g_tg': '444', 't_name': '교사A', 't_tg': '555', 't_team': '3'},
            {'sarang_id': 'b' * 24 + '11112222', 'name': '이영희', 'mt': '12/26 19:05', 'team': '5',
             'g_name': '인도B', 'g_tg': None, 't_name': '교사B', 't_tg': '666', 't_team': '3'}]
        sent = []
        cfgs = {'3': {'matchingChatId': '-1003'}, '5': {'matchingChatId': '-1005'}}
        with patch.object(m, 'load_team_config', side_effect=lambda c, t: cfgs.get(t, {})), \
                patch.object(m.tel_router_client, 'enqueue', side_effect=lambda meth, p, **k: sent.append(p)), \
                patch('api.telegram.final_report._leaders', return_value={'3': [{'name': '조하영', 'telegram_id': '333'}]}):
            self.assertEqual(m.send_result_reminders(client), {'sent': 2, 'count': 2})
            client.query.return_value = []
            self.assertEqual(m.send_result_reminders(client)['count'], 0)
        sql = client.query.call_args[0][0]
        self.assertIn('- 120/1440', sql)
        self.assertIn('- 130/1440', sql)
        by_chat = {p['chat_id']: p['text'] for p in sent}
        self.assertIn('• 김철민 (12/26 19:00) /r_36017851 <a href="tg://user?id=333">조하영</a> '
                      '<a href="tg://user?id=444">인도A</a> <a href="tg://user?id=555">교사A</a>', by_chat['-1003'])
        self.assertIn('• 이영희 (12/26 19:05) /r_11112222 인도B', by_chat['-1005'])
        self.assertNotIn('교사B', by_chat['-1005'])

    def test_result_edit_shows_old_then_new(self):
        from api.telegram import match_alerts as m
        client = MagicMock()
        client.query.return_value = []
        client.query_one.return_value = {'name': '김철민', 'mt': '2026-12-26 19:00', 'deg': '1', 'res': '취소', 'sub': '연락두절'}
        sent, cfg = [], {'finalReportChatId': '-100FR'}

        def enqueue(meth, payload, **k):
            sent.append((meth, payload))
            return {'ok': True, 'result': {'message_id': 55}}

        def patch_cfg(client_, team, patch_, author):
            for k, v in patch_['resultEditPending'].items():
                pend = cfg.setdefault('resultEditPending', {})
                pend.pop(k) if v is None else pend.__setitem__(k, v)

        with patch.object(m, 'load_team_config', side_effect=lambda *a: cfg), patch.object(m, 'patch_team_config', side_effect=patch_cfg), \
                patch.object(m, 'team_for_sarang', return_value='3'), patch.object(m.tel_router_client, 'enqueue', side_effect=enqueue):
            m.notify_result_edit(client, 'S1', 'M1', '홍길동')
            self.assertEqual(sent, [])  # 지울 때는 안 보냄
            client.query_one.return_value = {'name': '김철민', 'mt': '2026-12-26 19:00', 'deg': '1', 'res': '상담연결', 'sub': None}
            m.finish_result_edit(client, 'M1')
            self.assertEqual(sent[-1][0], 'sendMessage')
            self.assertIn('3지역 김철민 · 12/26(토) 19:00 1차 만남\n결과: 취소(연락두절) → <b>상담연결</b>\n수정: 홍길동', sent[-1][1]['text'])
            self.assertEqual(cfg['resultEditPending'], {})
            n = len(sent)
            m.finish_result_edit(client, 'M1')  # 수정 중이 아닌 건은 그대로
            self.assertEqual(len(sent), n)

    def test_reopen_notifies_before_clearing(self):
        from api.views import assets
        client = MagicMock()
        with patch.object(assets, 'notify_result_edit') as n:
            assets._reopen_match(client, 'S1', {'match_id': 'M1', 'd': '1', 'n': '1'}, '홍길동')
        n.assert_called_once_with(client, 'S1', 'M1', '홍길동')


class PastDelayDateTests(SimpleTestCase):
    """밀림인데 밀린 날짜가 오늘보다 과거면 반영 안 함(2026-12-26)"""

    def test_check(self):
        import datetime
        from api.views.assets import PastDelayDate, check_delay_date
        with patch('api.views.assets.timezone.localdate', return_value=datetime.date(2026, 12, 26)):
            with self.assertRaises(PastDelayDate):
                check_delay_date('밀림처리', '2026-12-25 19:00')
            check_delay_date('밀림처리', '2026-12-26 09:00')  # 오늘은 시간 지났어도 됨(같은 날 시간 수정)
            check_delay_date('밀림처리', '미정')
            check_delay_date('2차만남', '2026-12-01 19:00')

    def test_record_postpone_blocks_before_writing(self):
        import datetime
        from api.views.assets import PastDelayDate, record_postpone
        client = MagicMock()
        client.query_one.return_value = {'match_id': 'M1', 'match_degree': '1', 'attempt_count': '1', 'teacher_member_id': None,
                                         'match_location': None, 'mt_day': '2026-12-24'}
        with patch('api.views.assets.timezone.localdate', return_value=datetime.date(2026, 12, 26)):
            with self.assertRaises(PastDelayDate):
                record_postpone(client, 'S1', '밀림처리', '2026-12-25 19:00', 'S')
        client.tx.assert_not_called()
        client.exec.assert_not_called()


class UnrejectTests(SimpleTestCase):
    """합재양 반려 취소(2026-12-29) — 반려 카드에 버튼, 누르면 대기로 + 취합방 알림"""

    def test_rejected_card_has_unreject_button(self):
        from api.telegram.habjaeyang import build_hj_keyboard
        kb = build_hj_keyboard('S' * 32, None, None, True, True, 'rejected')
        self.assertEqual([b['text'] for b in kb['inline_keyboard'][-1]], ['🚫 반려됨', '↩️ 반려 취소'])
        self.assertTrue(kb['inline_keyboard'][-1][1]['callback_data'].endswith('|v'))

    def test_cancel_rejection(self):
        from api.views import assets
        client = MagicMock()
        client.query_one.return_value = {'hab_jae_yang_id': 'H1', 'approval_status': 'rejected', 'reject_reason': '매칭취소'}
        with patch.object(assets, 'notify_unreject') as n, patch.object(assets, 'member_name', return_value='홍길동'):
            self.assertIsNone(assets._cancel_habjaeyang_rejection(client, 'S1', 'M1'))
        self.assertIn("APPROVAL_STATUS = 'pending', REJECT_REASON = NULL", client.exec.call_args[0][0])
        self.assertEqual(client.exec.call_args[0][1], ['H1'])
        n.assert_called_once_with(client, 'S1', '매칭취소', '홍길동')
        client.query_one.return_value = {'hab_jae_yang_id': 'H1', 'approval_status': 'approved', 'reject_reason': None}
        self.assertEqual(assets._cancel_habjaeyang_rejection(client, 'S1', 'M1'), '반려된 합재양이 아니에요')

    def test_web_unreject(self):
        from api.views import assets
        with patch('api.auth.gate.auth_jwt.verify', return_value={'sabun': 'S1'}), \
                patch.object(assets, 'DataRouterClient', return_value=MagicMock()), \
                patch('api.telegram.final_report_gate._any_locked', return_value=False), \
                patch.object(assets, '_cancel_habjaeyang_rejection', return_value=None) as c, \
                patch.object(assets, 'refresh_telegram_after_approval') as r:
            resp = self.client.post('/api/update-approval', data=json.dumps({'rowIndex': 'X1', 'status': '반려취소'}),
                                    content_type='application/json', HTTP_AUTHORIZATION='Bearer x')
        self.assertTrue(resp.json()['success'])
        self.assertEqual(c.call_args[0][1:], ('X1', 'S1'))
        r.assert_called_once()

    def test_telegram_button_runs_cancel(self):
        from api.views import internal_telegram as it
        with patch.object(it, '_resolve_actor', return_value='M1'), patch.object(it.final_report_gate, 'hold_fn'), \
                patch.object(it, '_cancel_habjaeyang_rejection', return_value=None) as c, patch.object(it, '_refresh_after_approval') as r:
            out = it._handle_hj(MagicMock(), 'S1.v', -100, 7, 123)
        c.assert_called_once()
        r.assert_called_once()
        self.assertIn('반려 취소 완료', out['toast'])


class TeacherUrgentTests(SimpleTestCase):
    def test_line_format(self):
        from api.telegram.teacher_urgent import build_text
        r = lambda **k: {'sarang_id': 'A', 'region': '3', 'gender': '여', 'age': '20', 'mbti': 'enfj', 'mt_date': '2026-11-26',
                         'mt_time': '16:00', 'match_location': '사당역 6출', 'revolution': '0', **k}
        text = build_text([r(), r(sarang_id='B', mt_time='13:30', revolution='1', match_location='사당(페니힐스)')], {'A': 'https://t.me/c/1/2'})
        self.assertIn('■ 11/26(목)\n3지역 여 20살 16시 사당 ENFJ\nhttps://t.me/c/1/2', text)
        self.assertIn('🔫3지역 여 20살 13:30 사당 ENFJ', text)
        self.assertIn('3지역 김0민 여 20살', build_text([r(name='김철민')]))
        from api.telegram.teacher_urgent import _mask
        self.assertEqual([_mask(n) for n in ('김민', '남궁철민', '', None)], ['김0', '남00민', '', ''])


class ReopenLastResultTests(SimpleTestCase):
    def test_reopen_deletes_followup_and_clears_result(self):
        from unittest.mock import MagicMock, patch
        from api.views.assets import reopen_last_result
        client = MagicMock()
        client.query_one.return_value = {'match_id': 'M1', 'd': '1', 'n': '1', 'result': 'SECOND_MEET', 'label': '단기'}
        with patch('api.views.assets.refresh_matching_dashboard_for_sarang'):
            self.assertEqual(reopen_last_result(client, 'S'), '단기')
        stmts = client.tx.call_args[0][0]
        self.assertIn('DELETE', stmts[0]['sql'])
        self.assertEqual(stmts[0]['args'], ['S', 1, 1, 1])  # 다음 차수 또는 같은 차수 뒤 시도(결과 전)
        self.assertEqual(stmts[1]['args'], ['M1'])
        client.query_one.return_value = None
        self.assertIsNone(reopen_last_result(client, 'S'))


class DeleteMatchLogTests(SimpleTestCase):
    def _post(self, row):
        client = MagicMock()
        client.query_one.return_value = row
        with patch('api.auth.gate.auth_jwt.verify', return_value={'sabun': 'S1'}), \
                patch('api.views.assets.DataRouterClient', return_value=client), \
                patch('api.views.assets.member_name', return_value='홍길동'), patch('api.views.assets.notify_result_edit'):
            r = self.client.post('/api/delete-log', data=json.dumps({'rowIndex': 'S', 'id': 'M1', 'source': 'match'}),
                                 content_type='application/json', HTTP_AUTHORIZATION='Bearer x')
        return r, client

    def test_deletes_followup_attempt(self):
        # 밀림 결과를 지우면 그때 생긴 다음 시도도 지워야 열린 시도가 2개로 안 남음(홍성준 건)
        r, client = self._post({'match_id': 'M1', 'd': '1', 'n': '1', 'later': '0'})
        self.assertTrue(r.json()['success'])
        stmts = client.tx.call_args[0][0]
        self.assertIn('DELETE', stmts[0]['sql'])
        self.assertEqual(stmts[0]['args'], ['S', 1, 1, 1])
        self.assertEqual(stmts[1]['args'], ['M1'])

    def test_refuses_when_later_result_exists(self):
        r, client = self._post({'match_id': 'M1', 'd': '1', 'n': '1', 'later': '1'})
        self.assertEqual(r.status_code, 409)
        client.tx.assert_not_called()


class CancelApprovalTests(SimpleTestCase):
    def test_cancel_reverts_to_pending(self):
        from api.views.assets import _cancel_habjaeyang_approval
        client = MagicMock()
        client.query_one.side_effect = [{'hab_jae_yang_id': 'HJ', 'approval_status': 'approved'}, {'n': '0'}]
        self.assertIsNone(_cancel_habjaeyang_approval(client, 'S', 'U'))
        sqls = ' | '.join(x['sql'] for x in client.tx.call_args[0][0])
        self.assertIn("APPROVAL_STATUS = 'pending'", sqls)
        self.assertIn('DELETE FROM SARANG_MATCH_HISTORIES', sqls)
        self.assertIn("EVENT_TYPE = '재가처리'", sqls)

    def test_blocked_when_result_exists_or_not_approved(self):
        from api.views.assets import _cancel_habjaeyang_approval
        client = MagicMock()
        client.query_one.side_effect = [{'hab_jae_yang_id': 'HJ', 'approval_status': 'approved'}, {'n': '1'}]
        self.assertIn('결과', _cancel_habjaeyang_approval(client, 'S', 'U'))
        client.query_one.side_effect = [{'hab_jae_yang_id': 'HJ', 'approval_status': 'pending'}]
        self.assertIsNotNone(_cancel_habjaeyang_approval(client, 'S', 'U'))
        client.tx.assert_not_called()


class HjCardUnapproveTests(SimpleTestCase):
    def test_approved_card_has_cancel_button(self):
        from api.telegram.habjaeyang import build_hj_keyboard
        rows = build_hj_keyboard('S', None, None, True, True, 'approved')['inline_keyboard']
        self.assertEqual([b['text'] for b in rows[1]], ['🎉 재가 완료', '↩️ 재가 취소'])
        self.assertEqual(rows[1][1]['callback_data'], 'hj|S|u')

    def test_unapprove_callback(self):
        from api.views import internal_telegram as it
        with patch.object(it, '_resolve_actor', return_value='U'), \
                patch.object(it, '_cancel_habjaeyang_approval', return_value=None) as cancel, \
                patch.object(it, '_refresh_after_approval') as refresh:
            self.assertIn('재가 취소 완료', it._handle_hj(MagicMock(), 'S.u', 1, 2, 3)['toast'])
        cancel.assert_called_once()
        refresh.assert_called_once()
        with patch.object(it, '_resolve_actor', return_value='U'), \
                patch.object(it, '_cancel_habjaeyang_approval', return_value='이미 매칭 결과가 입력된 건이라 재가 취소할 수 없어요'):
            self.assertIn('⚠️', it._handle_hj(MagicMock(), 'S.u', 1, 2, 3)['toast'])


class TeacherRequiredTests(SimpleTestCase):
    def test_met_result_blocked_without_teacher(self):
        from api.views.assets import TeacherRequired, record_match_result
        client = MagicMock()
        client.query_one.side_effect = [{'match_id': 'M1'}, {'ok': '0'}]
        with self.assertRaises(TeacherRequired):
            record_match_result(client, 'S', 'DROPOUT', 'LACK_OF_THIRST')
        client.tx.assert_not_called()

    def test_not_met_result_needs_no_teacher(self):
        from api.views.assets import record_match_result
        client = MagicMock()
        client.query_one.side_effect = [{'match_id': 'M1'}]
        with patch('api.views.assets.refresh_matching_dashboard_for_sarang'):
            self.assertTrue(record_match_result(client, 'S', 'CANCEL', 'CONTACT_LOST'))
        client.tx.assert_called_once()

    def test_telegram_button_asks_teacher_first(self):
        from api.telegram import match_result_input as mri
        from api.views.assets import TeacherRequired
        with patch.object(mri, '_handle_callback', side_effect=TeacherRequired('x')), \
                patch.object(mri, '_find_open', return_value=None), \
                patch.object(mri, '_edit') as edit, patch.object(mri, '_result_keyboard', return_value={}):
            self.assertIn('교사', mri.handle_callback(MagicMock(), 'ABCD1234.E2', 1, 2, None)['toast'])
        self.assertIn('교사를 먼저', edit.call_args[0][2])


class ErpAccessTests(SimpleTestCase):
    def test_access_follows_admin_gate(self):
        for admin, code in ((True, 200), (None, 403)):
            with patch('api.auth.gate.auth_jwt.verify', return_value={'sabun': 'S1'}), \
                    patch('api.views.erp.DataRouterClient'), patch('api.views.erp._is_admin', return_value=admin):
                r = self.client.post('/api/erp/access', data='{}', content_type='application/json', HTTP_AUTHORIZATION='Bearer x')
            self.assertEqual(r.status_code, code)


class SameDayPostponeTests(SimpleTestCase):
    CUR = {'match_id': 'M1', 'match_degree': '1', 'attempt_count': '1', 'teacher_member_id': None,
           'match_location': '사당', 'mt_day': '2026-12-02'}

    def test_same_day_delay_only_changes_time(self):
        from api.views.assets import record_postpone
        client = MagicMock()
        client.query_one.return_value = self.CUR
        with patch('api.views.assets.refresh_matching_dashboard_for_sarang'), \
                patch('api.views.assets.timezone.localdate', return_value=__import__('datetime').date(2026, 12, 2)):
            self.assertEqual(record_postpone(client, 'S', '밀림처리', '2026-12-02 20:00', 'U'), 'time')
        client.exec.assert_called_once()
        self.assertEqual(client.exec.call_args[0][1], ['2026-12-02 20:00', 'M1'])
        client.tx.assert_not_called()

    def test_other_day_delay_still_postpones(self):
        from api.views.assets import record_postpone
        client = MagicMock()
        client.query_one.return_value = self.CUR
        with patch('api.views.assets.refresh_matching_dashboard_for_sarang'), \
                patch('api.views.assets.timezone.localdate', return_value=__import__('datetime').date(2026, 12, 2)):
            self.assertIs(record_postpone(client, 'S', '밀림처리', '2026-12-03 20:00', 'U'), True)
        self.assertIn('DELAY', client.tx.call_args[0][0][0]['args'])


class FinalReportTests(SimpleTestCase):
    LEADERS = [{'region': '1', 'name': '황성빈', 'telegram_id': '11'}, {'region': '2', 'name': '유은솔', 'telegram_id': None}]

    def test_text_marks_done_and_tags_rest(self):
        from api.telegram.final_report import build_text, _leaders
        client = MagicMock()
        client.query.return_value = self.LEADERS
        text = build_text(_leaders(client), {'1': '황성빈'})
        self.assertTrue(text.startswith('최종보고 완료\n1/⭕️\n2/유은솔\n3/-'))
        self.assertIn('<a href="tg://user?id=11">황성빈</a>', build_text(_leaders(client), {}))

    def test_leader_press_marks_region(self):
        from api.telegram import final_report as fr
        client = MagicMock()
        client.query.return_value = self.LEADERS
        cfg = {'finalReport': {'date': '2026-12-02', 'msgId': 7, 'done': {}}}
        with patch.object(fr, 'load_team_config', return_value=cfg), patch.object(fr, 'patch_team_config') as ptc, \
                patch.object(fr.tel_router_client, 'enqueue') as enq:
            self.assertIn('1지역', fr.handle_callback(client, '2026-12-02', -100, 7, '11')['toast'])
        ptc.assert_called_once_with(client, '수지역', {'finalReport': {'done': {'1': '황성빈'}}}, 'system')
        self.assertIn('1/⭕️', enq.call_args[0][1]['text'])

    def test_region_lead_report_has_final_and_sheet(self):
        from api.telegram import final_report as fr
        client = MagicMock()
        client.query.return_value = self.LEADERS
        every = {r: 'x' for r in '123456'}
        cfg = {'regionReportChatId': '-200', 'regionReport': {'date': '2026-12-02', 'key': '2026-12-02.abc123', 'done': {**every}, 'sheet': {}}}
        with patch.object(fr, 'load_team_config', return_value=cfg), patch.object(fr, 'patch_team_config') as ptc, \
                patch.object(fr.tel_router_client, 'enqueue', return_value={'ok': True, 'result': {'message_id': 5}}) as enq:
            res = fr.handle_callback(client, '2026-12-02.abc123.s', -200, 7, '11', fr.REGION_LEAD)
            self.assertIn('1지역 시트 완료', res['toast'])
            ptc.assert_called_once_with(client, '수지역', {'regionReport': {'sheet': {'1': '황성빈'}}}, 'system')
            enq.assert_called_once()  # 합찾수 보고는 전도팀장 방에만
            sent = enq.call_args[0][1]
            self.assertIn('1/⭕️/⭕️\n2/⭕️/유은솔', sent['text'])
            self.assertEqual([b['text'] for b in sent['reply_markup']['inline_keyboard'][0]], ['📄 시트 완료'])
            self.assertIn('지역장만', fr.handle_callback(client, '2026-12-02.abc123', -200, 7, '99', fr.REGION_LEAD)['toast'])
            # 전도팀장 방이 연결 안 돼 있어도 지역장 방은 발송
            out = fr.for_each_kind(client, fr.send_final_report)
            self.assertTrue(out['finalReport']['skipped'] and out['regionReport']['sent'])
            self.assertEqual([b['text'] for b in enq.call_args[0][1]['reply_markup']['inline_keyboard'][0]], ['✅ 최종 완료', '📄 시트 완료'])
            self.assertEqual(client.query.call_args[0][1], ['team_lead'])
            cfg['regionReport']['sheet'] = every
            now = timezone.make_aware(timezone.datetime(2026, 12, 2, 22, 0))
            self.assertEqual(fr.send_final_report_reminder(client, now, fr.REGION_LEAD)['reason'], 'all_done')

    def test_last_press_posts_found_summary_once(self):
        from api.telegram import final_report as fr
        client = MagicMock()
        client.query.side_effect = lambda sql, args=None: self.LEADERS if 'POSITION_CODE' in sql else [
            {'region': '3', 'name': '박노윤', 'route': '인스타디엠', 'tool': '레터링'}, {'region': '3', 'name': '김철수', 'route': '큐알', 'tool': None}]
        client.query_one.return_value = {'name': '이어진', 'telegram_id': '55'}
        for done, sends in (({r: 'x' for r in '23456'}, 1), ({r: 'x' for r in '123456'}, 0), ({r: 'x' for r in '2345'}, 0)):
            cfg = {'finalReport': {'date': '2026-12-02', 'done': done}}
            with patch.object(fr, 'load_team_config', return_value=cfg), patch.object(fr, 'patch_team_config'), \
                    patch.object(fr.tel_router_client, 'enqueue') as enq:
                fr.handle_callback(client, '2026-12-02', -100, 7, '11')
            msgs = [c.args[1]['text'] for c in enq.call_args_list if c.args[0] == 'sendMessage']
            self.assertEqual(len(msgs), sends)
            if msgs:
                self.assertEqual(msgs[0], '오늘의 합찾수\n1/0\n2/0\n3/2(박노윤/인스타디엠/레터링, 김철수/큐알)\n4/0\n5/0\n6/0\n\n'
                                          '<a href="tg://user?id=55">어진 전서님</a>, 모든 지역 최종보고가 끝나서 오늘의 합찾수 전해드려요! 📋\n'
                                          '전도팀장님들 오늘도 정말 고생 많으셨어요 🧡')

    def test_non_leader_or_old_message_rejected(self):
        from api.telegram import final_report as fr
        client = MagicMock()
        client.query.return_value = self.LEADERS
        cfg = {'finalReport': {'date': '2026-12-02', 'msgId': 7, 'done': {}}}
        with patch.object(fr, 'load_team_config', return_value=cfg), patch.object(fr, 'patch_team_config') as ptc:
            self.assertIn('전도팀장만', fr.handle_callback(client, '2026-12-02', -100, 7, '99')['toast'])
            self.assertIn('지난', fr.handle_callback(client, '2026-12-01', -100, 6, '11')['toast'])
        ptc.assert_not_called()

    def test_earlier_same_day_message_rejected_after_new_send(self):
        from api.telegram import final_report as fr
        client = MagicMock()
        client.query.return_value = self.LEADERS
        cfg = {'finalReport': {'date': '2026-12-02', 'key': '2026-12-02.abc123', 'msgId': 8, 'done': {}}}
        with patch.object(fr, 'load_team_config', return_value=cfg), patch.object(fr, 'patch_team_config') as ptc, \
                patch.object(fr.tel_router_client, 'enqueue'):
            self.assertIn('지난', fr.handle_callback(client, '2026-12-02', -100, 7, '11')['toast'])
            ptc.assert_not_called()
            self.assertIn('1지역', fr.handle_callback(client, '2026-12-02.abc123', -100, 8, '11')['toast'])

    def test_extra_test_region_from_config(self):
        from api.telegram import final_report as fr
        client = MagicMock()
        client.query.return_value = self.LEADERS
        cfg = {'finalReportExtra': {'7': {'name': '김재민', 'telegram_id': '77'}},
               'finalReport': {'date': '2026-12-02', 'msgId': 7, 'done': {}}}
        self.assertTrue(fr.build_text(fr._leaders(client, cfg), {}).endswith('7/<a href="tg://user?id=77">김재민</a>'))
        with patch.object(fr, 'load_team_config', return_value=cfg), patch.object(fr, 'patch_team_config'), \
                patch.object(fr.tel_router_client, 'enqueue') as enq:
            self.assertIn('7지역', fr.handle_callback(client, '2026-12-02', -100, 7, '77')['toast'])
        self.assertIn('7/⭕️', enq.call_args[0][1]['text'])


class MatchingExtraChatTests(SimpleTestCase):
    def test_teacher_urgent_refreshed_before_boards(self):
        from api.telegram import matching_dashboard as md
        calls = []
        with patch('api.telegram.teacher_urgent.refresh_teacher_urgent', side_effect=lambda c: calls.append('urgent')), \
                patch.object(md, 'team_for_sarang', return_value='4'), \
                patch.object(md, 'refresh_matching_dashboard', side_effect=lambda c, t, **k: calls.append(t)):
            md.refresh_matching_dashboard_for_sarang(MagicMock(), 'S')
        self.assertEqual(calls, ['urgent', '4', '수지역'])

    def test_all_regions_board_also_goes_to_previous_chat(self):
        from unittest.mock import MagicMock, patch
        from api.telegram import matching_dashboard as md
        cfg = {'matchingChatId': '-100NEW'}
        with patch.object(md, 'load_team_config', return_value=cfg), patch.object(md, '_fetch_rows', return_value=[]), \
                patch.object(md, 'send_fresh_dashboard', return_value={'sent': True}) as sf:
            md.send_fresh_matching_dashboard(MagicMock(), '수지역')
            self.assertEqual([c.args[2] for c in sf.call_args_list], ['-100NEW', '-1002663285433'])
            sf.reset_mock()
            md.send_fresh_matching_dashboard(MagicMock(), '3')
            self.assertEqual(len(sf.call_args_list), 1)  # 지역 판은 그대로 한 방

    def test_previous_chat_repins_new_board(self):
        from unittest.mock import MagicMock, patch
        from api.telegram import matching_dashboard as md
        # 수지역 판은 이전 판을 안 지우고(delete_previous=False) 두 방 모두 이전 고정 풀고 새 판 고정(2026-12-02)
        cfg = {'matchingChatId': '-100NEW', 'lastMatchingMsgId': 5, 'lastMatchingMsgId_-1002663285433': 10}
        with patch.object(md, 'load_team_config', return_value=cfg), patch.object(md, '_fetch_rows', return_value=[]), \
                patch.object(md, 'send_fresh_dashboard', return_value={'sent': True, 'newMessageId': 11}) as sf, \
                patch.object(md.tel_router_client, 'enqueue') as enq:
            md.send_fresh_matching_dashboard(MagicMock(), '수지역')
        self.assertEqual([c.kwargs['delete_previous'] for c in sf.call_args_list], [False, False])
        self.assertEqual([(c.args[0], c.args[1]['chat_id'], c.args[1]['message_id']) for c in enq.call_args_list],
                         [('unpinChatMessage', '-100NEW', 5), ('pinChatMessage', '-100NEW', 11),
                          ('unpinChatMessage', '-1002663285433', 10), ('pinChatMessage', '-1002663285433', 11)])

    def test_region_board_still_deletes_previous(self):
        from unittest.mock import MagicMock, patch
        from api.telegram import matching_dashboard as md
        with patch.object(md, 'load_team_config', return_value={'matchingChatId': '-1003'}), \
                patch.object(md, '_fetch_rows', return_value=[]), \
                patch.object(md, 'send_fresh_dashboard', return_value={'sent': True, 'newMessageId': 11}) as sf, \
                patch.object(md.tel_router_client, 'enqueue') as enq:
            md.send_fresh_matching_dashboard(MagicMock(), '3')
        self.assertTrue(sf.call_args.kwargs['delete_previous'])
        enq.assert_not_called()


class TeacherUrgentSendTests(SimpleTestCase):
    def test_posts_card_once_then_list_with_links(self):
        from unittest.mock import MagicMock, patch
        from api.telegram import teacher_urgent as tu
        row = {'sarang_id': 'A', 'region': '3', 'gender': '여', 'age': '20', 'mbti': 'ENFJ', 'mt_date': '2026-11-27',
               'mt_time': '16:00', 'match_location': '사당', 'revolution': '0'}
        cfg = {'teacherUrgentChatId': '-1003763878670', 'teacherUrgentCards': {'GONE': 1}, 'teacherUrgentCardsChatId': '-1003763878670'}
        with patch.object(tu, 'load_team_config', return_value=cfg), patch.object(tu, 'fetch_rows', return_value=[row]), \
                patch.object(tu, 'patch_team_config') as ptc, patch.object(tu, 'send_fresh_dashboard', return_value={'sent': True}) as sf, patch.object(tu.time, 'sleep'), \
                patch.object(tu.tel_router_client, 'enqueue', return_value={'ok': True, 'result': {'message_id': 77}}) as enq, \
                patch('api.telegram.habjaeyang._fetch', return_value={'x': 1}), patch('api.telegram.habjaeyang._build_text', return_value='카드'):
            tu.send_teacher_urgent(MagicMock())
        self.assertEqual(enq.call_count, 1)  # 카드 한 장
        self.assertEqual(ptc.call_args[0][2], {'teacherUrgentCards': {'GONE': None, 'A': 77}, 'teacherUrgentCardsChatId': '-1003763878670',
                                               'teacherUrgentCardErrors': []})  # 빠진 GONE은 null로 지움
        self.assertIn('https://t.me/c/3763878670/77', sf.call_args[0][3])

    def test_chat_change_reposts_cards(self):
        # 급구 방을 바꾸면 이전 방 카드는 버리고 새 방에 다시 올림(2026-11-29)
        from unittest.mock import MagicMock, patch
        from api.telegram import teacher_urgent as tu
        row = {'sarang_id': 'A', 'region': '3', 'gender': '여', 'age': '20', 'mbti': 'ENFJ', 'mt_date': '2026-11-27',
               'mt_time': '16:00', 'match_location': '사당', 'revolution': '0'}
        cfg = {'teacherUrgentChatId': '-100NEW', 'teacherUrgentCards': {'A': 1}}  # 방 기록 없는 옛 카드
        with patch.object(tu, 'load_team_config', return_value=cfg), patch.object(tu, 'fetch_rows', return_value=[row]), \
                patch.object(tu, 'patch_team_config') as ptc, patch.object(tu, 'send_fresh_dashboard', return_value={'sent': True}), \
                patch.object(tu.time, 'sleep'), \
                patch.object(tu.tel_router_client, 'enqueue', return_value={'ok': True, 'result': {'message_id': 5}}) as enq, \
                patch('api.telegram.habjaeyang._fetch', return_value={'x': 1}), patch('api.telegram.habjaeyang._build_text', return_value='카드'):
            tu.send_teacher_urgent(MagicMock())
        self.assertEqual(enq.call_args[0][1]['chat_id'], '-100NEW')
        self.assertEqual(ptc.call_args[0][2]['teacherUrgentCards'], {'A': 5})

    def test_refresh_edits_today_list(self):
        from unittest.mock import MagicMock, patch
        from django.utils import timezone
        from api.telegram import teacher_urgent as tu
        cfg = {'teacherUrgentChatId': '-1003763878670', 'lastTeacherUrgentMsgId': 9, 'teacherUrgentCards': {},
               'lastTeacherUrgentMsgDate': timezone.localdate().isoformat()}
        with patch.object(tu, 'load_team_config', return_value=cfg), patch.object(tu, 'fetch_rows', return_value=[]), \
                patch.object(tu.tel_router_client, 'enqueue') as enq:
            tu.refresh_teacher_urgent(MagicMock())
            self.assertEqual(enq.call_args[0][0], 'editMessageText')
            self.assertIn('교사가 필요한 매칭이 없어요', enq.call_args[0][1]['text'])
            # 새로 들어온 사람은 카드부터 올리고 링크를 단 목록으로 고침
            row = {'sarang_id': 'B', 'region': '2', 'gender': '여', 'age': '19', 'mbti': 'ESFP', 'mt_date': '2026-11-29',
                   'mt_time': '18:00', 'match_location': '사당', 'revolution': '0'}
            enq.reset_mock()
            enq.return_value = {'ok': True, 'result': {'message_id': 88}}
            with patch.object(tu, 'fetch_rows', return_value=[row]), patch.object(tu, 'patch_team_config'), \
                    patch('api.telegram.habjaeyang._fetch', return_value={'x': 1}), patch('api.telegram.habjaeyang._build_text', return_value='카드'):
                with patch.object(tu, 'send_fresh_dashboard') as sf:
                    tu.refresh_teacher_urgent(MagicMock())
            self.assertEqual([c.args[0] for c in enq.call_args_list], ['sendMessage'])  # 카드만, 목록은 새 메시지로
            self.assertIn('https://t.me/c/3763878670/88', sf.call_args[0][3])
            cfg['lastTeacherUrgentMsgDate'] = '2000-01-01'  # 자정 뒤 전날 목록도 바로 고침
            enq.reset_mock()
            tu.refresh_teacher_urgent(MagicMock())
            self.assertEqual(enq.call_args[0][0], 'editMessageText')

    def test_list_send_omits_null_markup(self):
        from unittest.mock import MagicMock, patch
        from api.telegram import dashboard_send as ds
        with patch.object(ds.tel_router_client, 'enqueue', return_value={'ok': True, 'result': {'message_id': 5}}) as enq, \
                patch.object(ds, 'patch_team_config'):
            ds.send_fresh_dashboard(MagicMock(), '수지역', '-100', '목록', None, {}, 'a', 'b', 't', no_link_preview=True)
        self.assertNotIn('reply_markup', enq.call_args[0][1])


class HabjaeyangTextParseTests(SimpleTestCase):
    SAMPLE = """/h
[청년회 합재양 통합양식 Ver.]

- 인도자/티엠자 : 홍길동/김철수
- 섭외유형(도구) : 도구노방(누아)
- 매칭 일시/장소 : 11.30(월)16:00/강남

▪️ 인적사항
• 이름(성별/나이) : 테스트(남/22)
• 연락처 : 010-0000-0000
• 거주지 :  미사역
(과천까지 0분, 환승 0번)
(센터까지 1시간 5분, 환승 2번)
• MBTI : estj

▪️ 환경
• 학교(전공)/직장 : 세종대(반도체공학과)
• 일정(학원, 동아리, 학생회, 알바 등) : 
화목 -13시이후 일정 없음
금-하루종일 괜찮음

• 1년 환경 구체적으로(군입대, 여행, 수술, 본가이동 등) : X

▪️ 합자 체크
• 센터 환경 : ⭕️
• 약물복용 : ❌
• 정신질환 : ❌
• 중복섭외 :❌
"""

    def test_parse_sample(self):
        import datetime
        from api.telegram.habjaeyang_text import parse
        hj = parse(self.SAMPLE, today=datetime.date(2026, 11, 30))
        self.assertEqual((hj['guide'], hj['tmName'], hj['path'], hj['tool']), ('홍길동', '김철수', '도구노방', '누아'))
        self.assertEqual((hj['mtDate'], hj['mtTime'], hj['mtPlace']), ('2026-11-30', '16:00', '강남'))
        self.assertEqual((hj['subName'], hj['gender'], hj['age'], hj['contact']), ('테스트', '남', '22', '010-0000-0000'))
        self.assertEqual((hj['nearSt'], hj['mbti']), ('미사역', 'ESTJ'))
        self.assertEqual((hj['gwacheonMin'], hj['centerMin'], hj['centerTransfer']), ('', '65분', '2회'))
        self.assertEqual(hj['sch'], '화목 -13시이후 일정 없음\n금-하루종일 괜찮음')
        self.assertEqual((hj['plan'], hj['centerEnv'], hj['drug'], hj['mental']), ('X', 'O', 'X', 'X'))
        for v in ('김철민(남/22)', '김철민 (남/22살)', '김철민(남, 22)', '김철민 / 남 / 22', '김철민(22/남)', '김철민 남자 22'):
            p = parse('/h\n• 이름(성별/나이) : ' + v)
            self.assertEqual((p['subName'], p['gender'], p['age']), ('김철민', '남', '22'), v)
        p = parse('/h\n• 이름(성별/나이) : 김여남')
        self.assertEqual((p['subName'], p['gender'], p['age']), ('김여남', '', ''))
        # 12월에 1월 매칭을 적으면 내년
        self.assertEqual(parse(self.SAMPLE.replace('11.30', '1.5'), today=datetime.date(2026, 12, 20))['mtDate'], '2027-01-05')

    def test_manual_rows_merge_and_link(self):
        import datetime
        from api.telegram import teacher_urgent as tu
        today = datetime.date(2026, 11, 30)
        cfg = {'teacherUrgentManual': {
            '77': {'region': '6', 'revolution': 1, 'gender': '남', 'age': '22', 'mbti': 'ESTJ', 'mt_date': '2026-11-30',
                   'mt_time': '16:00', 'match_location': '강남', 'chat_id': '-100'},
            '78': {'region': '6', 'revolution': 0, 'gender': '여', 'age': '', 'mbti': '', 'mt_date': '2026-11-29',
                   'mt_time': '10:00', 'match_location': '', 'chat_id': '-100'},  # 지난 건
        }}
        db = [{'sarang_id': 'A', 'mt_date': '2026-11-30', 'mt_time': '18:00'}]
        with patch.object(tu.timezone, 'localdate', return_value=today):
            rows, manual = tu._with_manual(cfg, '-100', db)
        self.assertEqual([r['sarang_id'] for r in rows], ['h77', 'A'])
        self.assertEqual(manual, {'h77': 77})
        with patch('api.views.erp._norm_place', side_effect=lambda p: p):
            text = tu.build_text(rows[:1], {'h77': tu._msg_link('-100123', 77)})
        self.assertIn('🔫6지역 남 22살 16시 강남 ESTJ', text)
        self.assertIn('https://t.me/c/123/77', text)

    def test_handle_add_and_remove(self):
        from api.telegram import habjaeyang_text as ht
        client = MagicMock()
        client.query_one.return_value = {'region': '6', 'revolution': '1'}
        cfg = {'teacherUrgentChatId': '-100', 'teacherUrgentManual': {}}
        with patch.object(ht, 'load_team_config', return_value=cfg), \
             patch('api.telegram.team_config.patch_team_config') as pt, \
             patch('api.telegram.teacher_urgent.send_teacher_urgent'), \
             patch.object(ht, 'parse', return_value={**ht.parse(self.SAMPLE), 'mtDate': '2999-01-01'}):
            msg = ht.handle(client, self.SAMPLE, -100, 55)
            self.assertIn('명단에 올렸어', msg)
            saved = pt.call_args[0][2]['teacherUrgentManual']['55']
            self.assertEqual((saved['region'], saved['mt_time'], saved['match_location']), ('6', '16:00', '강남'))
            self.assertNotIn('contact', saved)
            self.assertIn('교사 급구 방에서만', ht.handle(client, self.SAMPLE, -999, 56))
            cfg['teacherUrgentManual'] = {'55': {**saved}}
            self.assertIn('뺐어', ht.handle(client, '/h', -100, 57, reply_to_id=55))
            self.assertIsNone(pt.call_args[0][2]['teacherUrgentManual']['55'])


class ErpFirstMeetTests(SimpleTestCase):
    def test_first_at_only_when_met(self):
        from api.views.erp import _match_summary
        m = lambda a, at, res: {'match_degree': '1', 'attempt_count': str(a), 'matched_at': at, 'result': res, 'result_label': res, 'sub_reason_label': None}
        self.assertIsNone(_match_summary([m(1, '2026-11-20T15:00', 'CANCEL')], '2026-11-20T15:00')['first_at'])
        self.assertIsNone(_match_summary([m(1, '2026-11-20T15:00', 'DELAY'), m(2, '2026-11-25T15:00', None)], '2026-11-20T15:00')['first_at'])  # 결과 전 → 비움
        self.assertEqual(_match_summary([m(1, '2026-11-20T15:00', 'UNFIT')], '2026-11-20T15:00')['first_at'], '2026-11-20T15:00')
        self.assertIsNone(_match_summary([], '2026-11-30T15:00')['first_at'])
        # 예정: 1차 마지막 시도 날짜(결과가 나도 남김), 이력 없으면 합재양 예정일
        self.assertEqual(_match_summary([m(1, '2026-11-20T15:00', 'DELAY'), m(2, '2026-11-25T15:00', None)], None)['first_plan_at'], '2026-11-25T15:00')
        self.assertEqual(_match_summary([], '2026-11-30T15:00')['first_plan_at'], '2026-11-30T15:00')
        self.assertEqual(_match_summary([m(1, '2026-11-20T15:00', 'UNFIT')], None)['first_plan_at'], '2026-11-20T15:00')

    def test_meet_icon(self):
        from api.views.erp import _match_summary
        m = lambda a, at, res: {'match_degree': '1', 'attempt_count': str(a), 'matched_at': at, 'result': res, 'result_label': res, 'sub_reason_label': None}
        meets = _match_summary([m(1, '2026-11-20T15:00', 'CANCEL'), m(2, '2026-11-25T15:00', 'UNFIT'), m(3, '2026-11-26T15:00', None)], None)['meets']
        self.assertEqual([x['icon'] for x in meets], ['❌', '⭕️', ''])


class FinalReportReminderTests(SimpleTestCase):
    LEADERS = [{'region': '1', 'name': '황성빈', 'telegram_id': '11'}, {'region': '2', 'name': '유은솔', 'telegram_id': '22'}]

    def _run(self, hhmm, done):
        import datetime
        from api.telegram import final_report as fr
        client = MagicMock()
        client.query.return_value = self.LEADERS
        now = timezone.make_aware(datetime.datetime(2026, 12, 3, *map(int, hhmm.split(':'))))
        cfg = {'finalReportChatId': '-100', 'finalReport': {'date': '2026-12-03', 'msgId': 1, 'done': done}}
        with patch.object(fr, 'load_team_config', return_value=cfg), \
                patch.object(fr.tel_router_client, 'enqueue', return_value={'ok': True}) as enq:
            res = fr.send_final_report_reminder(client, now)
        return res, enq

    def test_tags_undone_and_urgent_at_2220(self):
        res, enq = self._run('21:50', {'1': '황성빈'})
        text = enq.call_args[0][1]['text']
        self.assertTrue(text.startswith('⏰'))
        self.assertIn('1/⭕️', text)
        self.assertIn('tg://user?id=22', text)
        _, enq = self._run('22:20', {})
        self.assertTrue(enq.call_args[0][1]['text'].startswith('🚨🚨곧 수정 불가로 마감됩니다'))

    def test_skips_when_all_regions_done(self):
        res, enq = self._run('22:00', {r: 'x' for r in '123456'})
        self.assertEqual(res['reason'], 'all_done')
        enq.assert_not_called()


class FinalReportGateTests(SimpleTestCase):
    def _cfg(self, done):
        return {'finalReportChatId': '-100', 'finalReport': {'date': timezone.localdate().isoformat(), 'done': done}}

    def _view(self, done, body, after_close=False):
        from django.test import RequestFactory
        from api.telegram import final_report_gate as g
        calls = []

        @g.gated(lambda b: '매칭 결과 입력' if b.get('type') == 'status' else None)
        def fake_view(request):
            calls.append(json.loads(request.body))
            return JsonResponse({'success': True})

        req = RequestFactory().post('/x', data=json.dumps(body), content_type='application/json')
        req.user = {'sabun': 'M1'}
        client = MagicMock()
        client.query_one.return_value = {'name': '김재민', 'region': '3'}
        with patch('api.clients.data_router.DataRouterClient', return_value=client), \
                patch.object(g, 'load_team_config', return_value=self._cfg(done)), \
                patch('api.telegram.matching_dashboard.team_for_sarang', return_value='3'), \
                patch.object(g, '_after_close', return_value=after_close), \
                patch.object(g.tel_router_client, 'enqueue') as enq:
            resp = fake_view(req)
        return json.loads(resp.content), calls, client, enq

    def test_locked_region_holds_instead_of_saving(self):
        data, calls, client, enq = self._view({'3': '조하영'}, {'type': 'status', 'rowIndex': 'S1'})
        self.assertTrue(data['pending'])
        self.assertEqual(calls, [])
        self.assertIn('INSERT INTO FINAL_REPORT_REQUESTS', client.exec.call_args[0][0])
        self.assertIn('3지역 김재민님이', enq.call_args[0][1]['text'])
        self.assertIn('매칭 결과 입력을 요청하셨습니다', enq.call_args[0][1]['text'])

    def test_other_region_or_non_target_runs_normally(self):
        _, calls, _, enq = self._view({'1': '황성빈'}, {'type': 'status', 'rowIndex': 'S1'})
        self.assertEqual(len(calls), 1)
        _, calls, _, enq = self._view({'3': '조하영'}, {'type': 'ttagi', 'rowIndex': 'S1'})
        self.assertEqual(len(calls), 1)
        enq.assert_not_called()

    def test_after_23_saves_directly_even_for_done_region(self):
        data, calls, _, enq = self._view({'3': '조하영'}, {'type': 'status', 'rowIndex': 'S1'}, after_close=True)
        self.assertEqual(len(calls), 1)
        enq.assert_not_called()

    def test_approve_replays_and_reject_discards(self):
        from api.telegram import final_report_gate as g
        calls = []

        def raw(request):
            calls.append((json.loads(request.body), request.user))
            return JsonResponse({'success': True})

        def run(code):
            client = MagicMock()
            req = {'req_id': 'R1', 'status': 'pending', 'kind': 'web', 'region_code': '3', 'requester': '김재민', 'label': '매칭 결과 입력',
                   'payload': json.dumps({'view': 'raw_view', 'body': {'type': 'status'}, 'user': {'sabun': 'M1'}, 'sarangId': None})}
            client.query_one.side_effect = lambda sql, args=None: req if 'FINAL_REPORT_REQUESTS' in sql else {'name': '황성빈'}
            client.exec.return_value = 1
            with patch.dict(g.WEB_VIEWS, {'raw_view': raw}), patch.object(g.tel_router_client, 'enqueue') as enq:
                res = g.handle_callback(client, f'R1.{code}', -100, 9, '11')
            return res, client, enq

        res, client, enq = run('a')
        self.assertEqual(calls, [({'type': 'status'}, {'sabun': 'M1'})])
        self.assertIn('반영 완료', enq.call_args[0][1]['text'])
        self.assertEqual(client.exec.call_args[0][1][0], 'approved')
        res, client, enq = run('r')
        self.assertEqual(len(calls), 1)
        self.assertEqual(client.exec.call_args[0][1][0], 'rejected')
        res, client, enq = run('d')
        self.assertEqual(len(calls), 1)
        self.assertEqual(client.exec.call_args[0][1][0], 'deferred')
        self.assertNotIn('reply_markup', enq.call_args[0][1])

    def test_deferred_resent_with_approve_only(self):
        from api.telegram import final_report_gate as g
        client = MagicMock()
        client.query.return_value = [{'req_id': r, 'region_code': '3', 'requester': '이바다', 'label': '합재양 제출', 'payload': '{}'}
                                     for r in ('R1', 'R2')]
        with patch.object(g, 'load_team_config', return_value=self._cfg({})), \
                patch.object(g.tel_router_client, 'enqueue', side_effect=[{'ok': False}, {'ok': True}]) as enq:
            self.assertEqual(g.resend_deferred(client), {'sent': 1})
        self.assertEqual([b['text'] for b in enq.call_args[0][1]['reply_markup']['inline_keyboard'][0]], ['✅ 재가'])
        self.assertEqual([c.args[1] for c in client.exec.call_args_list], [['R2']])  # 실패한 R1은 다음 자정에 다시

    def test_new_habjaeyang_request_shows_form_name(self):
        from api.telegram import final_report_gate as g
        client = MagicMock()
        client.query_one.return_value = None
        payload = {'view': 'submit_habjaeyang_new', 'body': {'data': {'habjaeyang': {'subName': '민승연'}}}, 'sarangId': None}
        self.assertEqual(g._sarang_name(client, payload), '민승연')
        self.assertIsNone(g._sarang_name(client, {'fn': 'x', 'sarangId': None}))

    def test_same_open_request_not_posted_twice(self):
        from api.telegram import final_report_gate as g
        client = MagicMock()
        client.query.return_value = [{'payload': json.dumps({'view': 'v', 'sarangId': None})}]
        with patch.object(g, '_locked_chat', return_value='-100'), patch.object(g.tel_router_client, 'enqueue') as enq:
            with self.assertRaises(g.ApprovalPending):
                g.hold(client, '3', '이바다', None, '합재양 제출', 'web', {'view': 'v'})
        enq.assert_not_called()
        client.exec.assert_not_called()

    def test_telegram_result_button_holds(self):
        from api.telegram import final_report_gate as g, match_result_input as mri
        client = MagicMock()
        with patch.object(mri, '_find_open', return_value={'sarang_id': 'S1', 'name': 'x'}), patch.object(mri, '_head', return_value='h'), \
                patch.object(g, 'load_team_config', return_value=self._cfg({'3': 'x'})), \
                patch('api.telegram.matching_dashboard.team_for_sarang', return_value='3'), \
                patch.object(g.tel_router_client, 'enqueue'), patch.object(mri, '_edit') as edit, \
                patch('api.views.assets.record_match_result') as rec:
            res = mri.handle_callback(client, 'ABC.W', -100, 5, lambda c, s: 'M1', '11')
        rec.assert_not_called()
        self.assertIn('재가 요청', res['toast'])
        self.assertIn('재가 요청을 올렸어요', edit.call_args[0][2])
