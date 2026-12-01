"""
Compliance Service
==================
Full SOP evaluation, score recalculation, warning issuance,
and notification dispatch.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Optional

from django.db import transaction
from django.utils import timezone

from compliance.models import ComplianceResult, SOPWarning
from compliance.violations import evaluate_three_positions, ViolationReport
from mt5.models import Trade
from signals.models import Signal
from users.models import TraderProfile

logger = logging.getLogger('compliance.service')

# Warning thresholds (violations in last 30 days)
WARNING_THRESHOLD = 3   # → 'warning' level notification
DANGER_THRESHOLD  = 5   # → 'danger' level notification + consider suspension


def compliance_result_matches_assignment(result, user):
    from signals.repositories import (
        signal_visible_to_trader,
        trader_events_share_scheduled_shift,
        trader_has_scheduled_session,
    )

    if result.signal_id:
        signal = result.signal
        if not signal_visible_to_trader(signal, user):
            return False
        trade = result.trade
        if trade is None or trade.open_time is None:
            return True
        opened_at = _local_datetime(trade.open_time)
        if opened_at is None:
            return False
        return (
            opened_at.date() == signal.session_date
            and trader_events_share_scheduled_shift(
                user,
                signal.session_date,
                signal.issued_at,
                opened_at.time(),
            )
        )

    profile = getattr(user, 'trader_profile', None)
    trade = result.trade
    if profile is None or trade is None or trade.open_time is None:
        return False

    opened_at = _local_datetime(trade.open_time)
    if opened_at is None:
        return False
    return trader_has_scheduled_session(user, opened_at.date(), opened_at.time())


def _local_datetime(value):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace('Z', '+00:00'))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    if timezone.is_naive(value):
        value = timezone.make_aware(value, timezone.get_current_timezone())
    return timezone.localtime(value)


class ComplianceService:

    # ── Main entry: called by signal_matcher and Celery task ─────────────────

    def sync_trade_to_compliance(self, trade) -> Optional[ComplianceResult]:
        """Evaluate a trade (and all sibling trades for same signal) against its signal."""
        if not trade.signal_id or not trade.user_id:
            return None

        signal = Signal.objects.filter(pk=trade.signal_id).first()
        if not signal:
            return None
        if not compliance_result_matches_assignment(
            ComplianceResult(user=trade.user, signal=signal, trade=trade),
            trade.user,
        ):
            return None

        trader_profile = self._get_profile(trade)

        # Collect ALL trades for this user+signal (there should be up to 3)
        from mt5.models import Trade
        all_trades = [
            sibling for sibling in Trade.objects.filter(
                user=trade.user,
                signal=signal,
                status__in=['open', 'closed'],
            ).select_related('signal')
            if compliance_result_matches_assignment(
                ComplianceResult(user=trade.user, signal=signal, trade=sibling),
                trade.user,
            )
        ]

        report = evaluate_three_positions(all_trades, signal)

        with transaction.atomic():
            result, _ = ComplianceResult.objects.update_or_create(
                user=trade.user,
                signal=signal,
                defaults={
                    'trader_profile': trader_profile,
                    'trade': trade,
                    'status': report.status,
                    'score': report.final_score,
                    'actual_direction': trade.direction,
                    'actual_entry': float(trade.entry_price) if trade.entry_price else None,
                    'actual_entry_time': self._coerce_time(trade.open_time),
                    'coaching_note': report.coaching_note,
                    'violations': [v.code for v in report.violations],
                    'entry_count': report.entry_count,
                    'entry1_ticket': report.entry1_ticket,
                    'entry2_ticket': report.entry2_ticket,
                    'entry3_ticket': report.entry3_ticket,
                },
            )

        self._post_evaluate(result, report)
        return result

    def create_missed_compliance(self, user, signal) -> Optional[ComplianceResult]:
        """
        Mark a signal as Missed for a specific trader.
        Called only when trader did NOT place any orders at all.
        (If trader placed limit orders that weren't hit, that is NOT a violation.)
        """
        from mt5.models import Trade

        if not compliance_result_matches_assignment(
            ComplianceResult(user=user, signal=signal),
            user,
        ):
            return None

        # Check if trader placed any limit orders for this signal
        placed_orders = Trade.objects.filter(
            user=user,
            signal=signal,
            order_type__in=['buy_limit', 'sell_limit', 'buy_stop', 'sell_stop'],
        ).select_related('signal')
        has_assigned_order = any(
            compliance_result_matches_assignment(
                ComplianceResult(user=user, signal=signal, trade=order),
                user,
            )
            for order in placed_orders
        )

        if has_assigned_order:
            # Trader placed limit orders — not a violation even if not hit
            # Mark as "Pending" with score 100, no violations
            with transaction.atomic():
                result, _ = ComplianceResult.objects.update_or_create(
                    user=user,
                    signal=signal,
                    defaults={
                        'trader_profile': getattr(user, 'trader_profile', None),
                        'trade': None,
                        'status': 'Pending',  # orders placed, awaiting fill
                        'score': 100,
                        'coaching_note': 'Order limit sudah dipasang dengan benar. Harga tidak menyentuh level entry.',
                        'violations': [],
                        'entry_count': 0,
                        'entry1_ticket': None,
                        'entry2_ticket': None,
                        'entry3_ticket': None,
                    },
                )
            return result

        # No orders placed at all → genuine missed signal
        report = evaluate_three_positions([], signal)
        trader_profile = getattr(user, 'trader_profile', None)

        with transaction.atomic():
            result, _ = ComplianceResult.objects.update_or_create(
                user=user,
                signal=signal,
                defaults={
                    'trader_profile': trader_profile,
                    'trade': None,
                    'status': 'Missed',
                    'score': 0,
                    'coaching_note': 'Trader tidak memasang order apapun untuk signal ini.',
                    'violations': ['missed_signal'],
                    'entry_count': 0,
                    'entry1_ticket': None,
                    'entry2_ticket': None,
                    'entry3_ticket': None,
                },
            )

        self._post_evaluate(result, report)
        return result

    # ── Post-evaluation: warnings + score recalc + notifications ─────────────

    def _post_evaluate(self, result: ComplianceResult, report: ViolationReport):
        """After saving a ComplianceResult, update user scores and issue warnings."""
        user = result.user

        # 1. Recalculate rolling compliance score on User
        self._recalculate_user_scores(user)

        # 2. Issue SOP warning if violations are severe
        if report.is_sop_violation():
            self._issue_warnings(user, result, report)

        # 3. Send notification to trader
        self._notify_trader(user, result, report)

    def _recalculate_user_scores(self, user):
        """Recalculate complianceScore, executionRate, etc. from last 30 days.
        
        Note: 'Pending' status means trader placed limit orders that weren't hit.
        These are NOT violations — only count records where trade was executed or missed.
        """
        cutoff = timezone.now() - timedelta(days=30)

        all_results = list(
            ComplianceResult.objects.filter(
                user=user,
                created_at__gte=cutoff,
            ).select_related('signal', 'trade')
        )
        assigned_results = [
            result for result in all_results
            if compliance_result_matches_assignment(result, user)
        ]
        evaluated = [result for result in assigned_results if result.status != 'Pending']
        eval_count = len(evaluated)

        executed = sum(
            result.status in ['Compliant', 'Partial', 'Late Entry']
            for result in evaluated
        )
        late = sum(result.status == 'Late Entry' for result in evaluated)
        on_direction = sum(result.status != 'Wrong Direction' for result in evaluated)

        user.complianceScore = round(
            sum(result.score for result in evaluated) / eval_count,
            1,
        ) if eval_count else 0
        user.executionRate = round((executed / eval_count) * 100, 1) if eval_count else 0
        user.timingAccuracy = round(((executed - late) / eval_count) * 100, 1) if eval_count else 0
        user.entryAccuracy = round((on_direction / eval_count) * 100, 1) if eval_count else 0
        user.lateEntries      = late
        user.save(update_fields=[
            'complianceScore', 'executionRate', 'timingAccuracy',
            'entryAccuracy', 'lateEntries',
        ])
        logger.info('Updated scores for %s: compliance=%.1f execution=%.1f (evaluated %d/%d records)',
                    user.email, user.complianceScore, user.executionRate, eval_count, len(assigned_results))

    def _issue_warnings(self, user, result: ComplianceResult, report: ViolationReport):
        """Create SOPWarning record and escalate if threshold reached."""
        # Determine primary violation type
        if len(report.violations) == 1:
            vtype = report.violations[0].code
        else:
            vtype = 'multiple'

        # Count violations in last 30 days
        cutoff = timezone.now() - timedelta(days=30)
        recent_warnings = SOPWarning.objects.filter(
            user=user,
            created_at__gte=cutoff,
        ).select_related('compliance_result__signal', 'compliance_result__trade')
        recent_count = sum(
            compliance_result_matches_assignment(warning.compliance_result, user)
            for warning in recent_warnings
            if warning.compliance_result_id
        )
        severity = 'danger' if recent_count >= WARNING_THRESHOLD else 'warning'

        # Use get_or_create with unique key: (user, compliance_result, violation_type)
        warning, created = SOPWarning.objects.get_or_create(
            user=user,
            compliance_result=result,
            violation_type=vtype,
            defaults={
                'severity': severity,
                'message': report.coaching_note,
            }
        )

        if created:
            logger.warning('SOPWarning issued: user=%s type=%s severity=%s count=%d',
                           user.email, vtype, severity, recent_count + 1)

            # Escalate if danger threshold reached
            if recent_count + 1 >= DANGER_THRESHOLD:
                self._escalate_to_admin(user, recent_count + 1)
        else:
            # Warning already exists for this result, just update if needed
            if warning.severity != severity:
                warning.severity = severity
                warning.save(update_fields=['severity'])

    def _escalate_to_admin(self, user, violation_count: int):
        """Notify admin when a trader reaches the danger threshold."""
        try:
            from notifications.models import Notification
            Notification.objects.create(
                recipient=None,  # broadcast to all admins
                type='compliance',
                level='danger',
                title=f'⚠️ Pelanggaran Berulang: {user.get_full_name() or user.email}',
                body=(
                    f'{user.get_full_name() or user.email} telah melanggar SOP sebanyak '
                    f'{violation_count} kali dalam 30 hari terakhir. '
                    f'Compliance score saat ini: {user.complianceScore:.0f}/100.'
                ),
            )
        except Exception:
            logger.exception('Failed to escalate admin notification for %s', user.email)

    def _notify_trader(self, user, result: ComplianceResult, report: ViolationReport):
        """Send compliance notification directly to the trader."""
        try:
            from notifications.models import Notification

            if result.status == 'Compliant':
                Notification.objects.create(
                    recipient=user,
                    type='compliance',
                    level='success',
                    title=f'✅ Eksekusi Signal #{result.signal_id} Sesuai SOP',
                    body=f'Score: {result.score}/100. {report.coaching_note}',
                )
                return

            level = 'danger' if result.score < 40 else 'warning'
            violations_text = ', '.join(v.label for v in report.violations)

            Notification.objects.create(
                recipient=user,
                type='compliance',
                level=level,
                title=f'⚠️ Pelanggaran SOP — Signal #{result.signal_id} ({result.status})',
                body=(
                    f'Pelanggaran: {violations_text}. '
                    f'Score: {result.score}/100. '
                    f'{report.coaching_note}'
                ),
            )
        except Exception:
            logger.exception('Failed to notify trader %s for compliance result %s',
                             user.email, result.pk)

    # ── Helpers ───────────────────────────────────────────────────────────────

    def _get_profile(self, trade: Trade):
        try:
            return trade.user.trader_profile
        except Exception:
            return None

    def _coerce_time(self, value):
        if value is None:
            return None
        try:
            from datetime import datetime, time, timezone as dt_tz
            if isinstance(value, datetime):
                return value.astimezone(timezone.get_current_timezone()).time()
            if isinstance(value, str):
                dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
                return dt.astimezone(timezone.get_current_timezone()).time()
            if isinstance(value, time):
                return value
        except Exception:
            pass
        return None

    # ── Bulk: called by Celery after signal expires ───────────────────────────

    def process_expired_signal(self, signal: Signal):
        """
        Called when a signal's max_entry_time has passed.
        Find all active traders who have no matching compliance record → mark Missed.
        """
        from users.models import User

        traders = User.objects.filter(role='trader', status='active')
        processed = 0

        for user in traders:
            if not compliance_result_matches_assignment(
                ComplianceResult(user=user, signal=signal),
                user,
            ):
                continue

            existing = ComplianceResult.objects.filter(user=user, signal=signal).first()
            if existing and compliance_result_matches_assignment(existing, user):
                continue  # already evaluated

            # Check if they have a trade linked to this signal
            trades = Trade.objects.filter(
                user=user,
                signal=signal,
            ).select_related('signal')
            trade = next((
                candidate for candidate in trades
                if compliance_result_matches_assignment(
                    ComplianceResult(user=user, signal=signal, trade=candidate),
                    user,
                )
            ), None)
            if trade:
                self.sync_trade_to_compliance(trade)
            else:
                self.create_missed_compliance(user, signal)

            processed += 1

        logger.info('process_expired_signal: signal #%d → %d traders processed', signal.id, processed)
        return processed
