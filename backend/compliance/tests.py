from datetime import datetime, time

from django.test import TestCase
from django.utils import timezone

from attendance.models import AttendanceSchedule, AttendanceShift
from compliance.models import ComplianceResult
from compliance.services import ComplianceService
from mt5.models import MT5Account, MT5Deal, Trade
from mt5.repositories import MT5Repository
from mt5.signal_matcher import _trade_time_matches_signal_shift
from signals.models import Signal
from users.models import TraderProfile, User


class ComplianceSyncTests(TestCase):
    def test_syncing_mt5_deal_creates_compliance_record(self):
        user = User.objects.create_user(email='trader@example.com', username='trader', password='secret', role='trader')
        TraderProfile.objects.create(user=user, allowed_timeframe='15')
        shift = AttendanceShift.objects.create(
            name='Session 1',
            start_time='09:00:00',
            end_time='11:00:00',
        )
        AttendanceSchedule.objects.create(
            user=user,
            shift=shift,
            start_date='2026-01-01',
            end_date='2026-01-01',
        )
        signal = Signal.objects.create(
            symbol='OANDA:XAUUSD',
            pair='XAUUSD',
            direction='BUY',
            timeframe='15',
            fib_entry=0.5,
            take_profit=2400,
            stop_loss=2390,
            issued_at='10:00:00',
            session_date='2026-01-01',
            max_entry_time='10:10:00',
            expires_at=timezone.make_aware(
                datetime(2026, 1, 1, 10, 30),
                timezone.get_current_timezone(),
            ),
            status='Pending',
        )
        account = MT5Account.objects.create(
            user=user,
            login=1001,
            password_encrypted='x',
            server='test',
            account_number='1001',
        )

        deal = MT5Deal.objects.create(
            account=account,
            ticket=9001,
            symbol='XAUUSD',
            type='BUY',
            volume=0.1,
            price=0.5,
            time='2026-01-01T03:05:00Z',
        )

        MT5Repository()._sync_trade_from_deal(account, deal)

        self.assertTrue(ComplianceResult.objects.filter(user=user, signal=signal).exists())


class ComplianceAssignmentScopeTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email='assigned-trader@example.com',
            username='assigned-trader',
            password='secret',
            role='trader',
        )
        TraderProfile.objects.create(user=self.user, allowed_timeframe='15')
        self.session_date = timezone.localdate()
        shift = AttendanceShift.objects.create(
            name='Session 1',
            start_time='09:00:00',
            end_time='10:00:00',
        )
        AttendanceSchedule.objects.create(
            user=self.user,
            shift=shift,
            start_date=self.session_date,
            end_date=self.session_date,
        )

    def _create_signal(self, timeframe, issued_at):
        signal = Signal.objects.create(
            symbol='OANDA:XAUUSD',
            pair='XAUUSD',
            direction='BUY',
            timeframe=timeframe,
            fib_entry=0.5,
            take_profit=2400,
            stop_loss=2390,
            issued_at=issued_at,
            session_date=self.session_date,
            max_entry_time='10:00:00',
            expires_at=timezone.now(),
            status='Pending',
        )
        signal.refresh_from_db()
        return signal

    def test_expired_signal_only_creates_missed_result_for_assigned_session_and_timeframe(self):
        wrong_timeframe = self._create_signal('5', '09:30:00')
        wrong_session = self._create_signal('15', '11:30:00')
        assigned_signal = self._create_signal('15', '09:30:00')
        service = ComplianceService()

        self.assertEqual(service.process_expired_signal(wrong_timeframe), 0)
        self.assertEqual(service.process_expired_signal(wrong_session), 0)
        self.assertEqual(service.process_expired_signal(assigned_signal), 1)

        self.assertFalse(
            ComplianceResult.objects.filter(
                user=self.user,
                signal__in=[wrong_timeframe, wrong_session],
            ).exists()
        )
        result = ComplianceResult.objects.get(user=self.user, signal=assigned_signal)
        self.assertEqual(result.status, 'Missed')

    def test_score_recalculation_ignores_results_outside_assignment(self):
        assigned_signal = self._create_signal('15', '09:30:00')
        other_timeframe_signal = self._create_signal('5', '09:30:00')
        ComplianceResult.objects.create(
            user=self.user,
            signal=assigned_signal,
            status='Compliant',
            score=80,
        )
        ComplianceResult.objects.create(
            user=self.user,
            signal=other_timeframe_signal,
            status='Compliant',
            score=10,
        )

        ComplianceService()._recalculate_user_scores(self.user)
        self.user.refresh_from_db()

        self.assertEqual(self.user.complianceScore, 80)

    def test_trade_from_another_shift_is_not_evaluated_against_assigned_signal(self):
        signal = self._create_signal('15', '09:30:00')
        opened_at = timezone.make_aware(
            datetime.combine(self.session_date, time(11, 30)),
            timezone.get_current_timezone(),
        )
        trade = Trade(
            user=self.user,
            signal=signal,
            ticket=9876,
            symbol='XAUUSD',
            direction='BUY',
            open_time=opened_at,
        )

        self.assertIsNone(ComplianceService().sync_trade_to_compliance(trade))

    def test_mt5_matching_requires_trade_and_signal_in_the_same_shift(self):
        signal = self._create_signal('15', '09:30:00')
        within_shift = timezone.make_aware(
            datetime.combine(self.session_date, time(9, 45)),
            timezone.get_current_timezone(),
        )
        outside_shift = timezone.make_aware(
            datetime.combine(self.session_date, time(11, 30)),
            timezone.get_current_timezone(),
        )

        self.assertTrue(_trade_time_matches_signal_shift(within_shift, signal, self.user))
        self.assertFalse(_trade_time_matches_signal_shift(outside_shift, signal, self.user))
