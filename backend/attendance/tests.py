from io import BytesIO
from datetime import date
from unittest.mock import patch

from PIL import Image
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.utils import timezone

from attendance.models import (
    AttendanceRecord,
    AttendanceSchedule,
    AttendanceScheduleEntry,
    AttendanceShift,
)
from attendance.services import AttendanceService
from users.models import User


class AttendanceCoverAssignmentTests(TestCase):
    def setUp(self):
        self.service = AttendanceService()
        self.today = timezone.localdate()

        self.shift_a = AttendanceShift.objects.create(
            name='Morning Shift',
            start_time='08:00',
            end_time='12:00',
            grace_minutes=15,
            is_active=True,
        )
        self.shift_b = AttendanceShift.objects.create(
            name='Afternoon Shift',
            start_time='13:00',
            end_time='17:00',
            grace_minutes=15,
            is_active=True,
        )

        self.cover_trader = User.objects.create_user(
            username='cover_trader',
            email='cover@example.com',
            password='pass1234',
            role='trader',
        )
        self.covered_trader = User.objects.create_user(
            username='covered_trader',
            email='covered@example.com',
            password='pass1234',
            role='trader',
        )
        self.regular_trader = User.objects.create_user(
            username='regular_trader',
            email='regular@example.com',
            password='pass1234',
            role='trader',
        )

    def test_cover_trader_can_have_two_shifts_today(self):
        AttendanceSchedule.objects.create(
            user=self.cover_trader,
            shift=self.shift_a,
            start_date=self.today,
            end_date=self.today,
            is_active=True,
        )
        AttendanceScheduleEntry.objects.create(
            user=self.cover_trader,
            date=self.today,
            shift=self.shift_b,
            assignment_type=AttendanceScheduleEntry.ASSIGNMENT_TYPE_COVER,
            cover_for=self.covered_trader,
        )

        shifts = self.service.get_schedule_shifts_for_user(self.cover_trader, self.today)
        self.assertEqual(len(shifts), 2)
        self.assertIn(self.shift_a, shifts)
        self.assertIn(self.shift_b, shifts)

        result = self.service.check_in(self.cover_trader, {'shift_id': self.shift_b.id})
        self.assertFalse(result['existing'])
        self.assertEqual(result['record'].shift, self.shift_b)
        self.assertEqual(AttendanceRecord.objects.filter(user=self.cover_trader, date=self.today).count(), 1)

    def test_non_cover_trader_cannot_use_two_shifts(self):
        AttendanceScheduleEntry.objects.create(
            user=self.regular_trader,
            date=self.today,
            shift=self.shift_a,
            assignment_type=AttendanceScheduleEntry.ASSIGNMENT_TYPE_REGULAR,
        )
        AttendanceScheduleEntry.objects.create(
            user=self.regular_trader,
            date=self.today,
            shift=self.shift_b,
            assignment_type=AttendanceScheduleEntry.ASSIGNMENT_TYPE_REGULAR,
        )

        shifts = self.service.get_schedule_shifts_for_user(self.regular_trader, self.today)
        self.assertEqual(len(shifts), 1)
        self.assertEqual(shifts[0], self.shift_a)

        with self.assertRaises(Exception):
            self.service.check_in(self.regular_trader, {'shift_id': self.shift_b.id})

    def test_selfie_upload_is_normalized_to_jpeg(self):
        buffer = BytesIO()
        Image.new('RGB', (64, 64), color='blue').save(buffer, format='PNG')
        buffer.seek(0)

        uploaded = SimpleUploadedFile(
            'selfie.jpg',
            buffer.read(),
            content_type='image/png',
        )

        record = self.service.check_in(
            self.regular_trader,
            {'shift_id': self.shift_a.id},
            {'selfie': uploaded},
        )['record']

        self.assertIsNotNone(record.selfie)
        self.assertTrue(record.selfie.name.endswith('.jpg'))

        with Image.open(record.selfie) as img:
            self.assertEqual(img.format, 'JPEG')
            self.assertEqual(img.size, (64, 64))


class AttendanceOffDayTests(TestCase):
    def setUp(self):
        self.service = AttendanceService()
        self.trader = User.objects.create_user(
            username='offday_trader',
            email='offday@example.com',
            password='pass1234',
            role='trader',
        )

    def test_off_day_limit_is_three_per_calendar_month(self):
        today = date(2026, 7, 10)
        for day in (date(2026, 7, 1), date(2026, 7, 3), date(2026, 7, 6)):
            AttendanceRecord.objects.create(
                user=self.trader,
                date=day,
                status=AttendanceRecord.STATUS_OFF_DAY,
            )

        with patch('attendance.services.timezone.localdate', return_value=today):
            with self.assertRaises(ValidationError):
                self.service.mark_off_day(self.trader)

            quota = self.service.get_off_day_quota(self.trader)
            self.assertEqual(quota, {'used': 3, 'limit': 3, 'remaining': 0})

        with patch('attendance.services.timezone.localdate', return_value=date(2026, 8, 1)):
            quota = self.service.get_off_day_quota(self.trader)
            self.assertEqual(quota, {'used': 0, 'limit': 3, 'remaining': 3})

    def test_marking_off_day_records_today_and_blocks_checkin(self):
        today = date(2026, 7, 10)
        with patch('attendance.services.timezone.localdate', return_value=today):
            result = self.service.mark_off_day(self.trader)

            self.assertEqual(result['record'].date, today)
            self.assertEqual(result['record'].status, AttendanceRecord.STATUS_OFF_DAY)
            self.assertIsNone(result['record'].check_in_time)
            self.assertFalse(result['record'].selfie)
            self.assertEqual(result['off_day_quota']['remaining'], 2)

            with self.assertRaises(ValidationError):
                self.service.check_in(self.trader, {})

    def test_weekends_are_regular_holidays_and_do_not_use_off_day_quota(self):
        AttendanceRecord.objects.create(
            user=self.trader,
            date=date(2026, 7, 11),
            status=AttendanceRecord.STATUS_OFF_DAY,
        )

        for day in (date(2026, 7, 11), date(2026, 7, 12)):
            with self.subTest(day=day), patch('attendance.services.timezone.localdate', return_value=day):
                summary = self.service.summary(day.isoformat())
                self.assertTrue(summary['isWeekend'])
                self.assertEqual(summary['weekendOff'], 1)
                self.assertEqual(summary['absent'], 0)

                with self.assertRaises(ValidationError):
                    self.service.check_in(self.trader, {})
                with self.assertRaises(ValidationError):
                    self.service.mark_off_day(self.trader)

        self.assertEqual(self.service.get_off_day_quota(self.trader)['remaining'], 3)

    def test_weekday_without_attendance_is_absent(self):
        summary = self.service.summary(date(2026, 7, 10).isoformat())
        self.assertFalse(summary['isWeekend'])
        self.assertEqual(summary['weekendOff'], 0)
        self.assertEqual(summary['absent'], 1)
