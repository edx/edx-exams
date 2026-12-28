"""Tests for the course enrollment checks."""
from unittest.mock import patch

import ddt
import responses
from django.conf import settings
from django.test import TestCase
from requests.exceptions import ConnectTimeout

from edx_exams.apps.core.enrollment import check_exam_enrollment, get_active_enrollment_mode
from edx_exams.apps.core.exceptions import ExamEnrollmentRequired, ExamEnrollmentUnavailable
from edx_exams.apps.core.test_utils.factories import CourseStaffRoleFactory, ExamFactory, UserFactory


class GetActiveEnrollmentModeTests(TestCase):
    """Tests of the LMS enrollment request."""

    def setUp(self):
        super().setUp()
        responses.start()
        self.addCleanup(responses.reset)
        self.addCleanup(responses.stop)
        responses.add(
            responses.POST,
            f'{settings.LMS_ROOT_URL}/oauth2/access_token',
            json={'access_token': 'abcd', 'expires_in': 60},
        )
        self.url = f'{settings.LMS_ROOT_URL}/api/enrollment/v1/enrollment/learner%2Ccourse-v1%3AedX%2BTest%2B2026'

    def get_mode(self):
        """Request the enrollment mode of the test learner."""
        return get_active_enrollment_mode('learner', 'course-v1:edX+Test+2026')

    def test_active(self):
        responses.add(responses.GET, self.url, json={'is_active': True, 'mode': 'verified'})
        self.assertEqual(self.get_mode(), 'verified')

    def test_inactive(self):
        responses.add(responses.GET, self.url, json={'is_active': False, 'mode': 'verified'})
        self.assertIsNone(self.get_mode())

    def test_never_enrolled(self):
        """The LMS returns an empty body if there is no enrollment."""
        responses.add(responses.GET, self.url, body='')
        self.assertIsNone(self.get_mode())

    def test_no_answer(self):
        """An error is never read as "not enrolled"."""
        error_responses = (
            {'status': 404},
            {'status': 429},
            {'status': 500},
            {'body': 'not json'},
            {'json': {'unexpected': 'data'}},
            {'body': ConnectTimeout()},
        )
        for error_response in error_responses:
            with self.subTest(error_response):
                responses.upsert(responses.GET, self.url, **error_response)
                with self.assertRaises(ExamEnrollmentUnavailable):
                    self.get_mode()


@ddt.ddt
class CheckExamEnrollmentTests(TestCase):
    """Tests of the enrollment rules."""

    def setUp(self):
        super().setUp()
        self.user = UserFactory()
        patcher = patch('edx_exams.apps.core.enrollment.get_active_enrollment_mode')
        self.mock_get_mode = patcher.start()
        self.addCleanup(patcher.stop)

    @ddt.data(
        ('proctored', 'verified', True),
        ('proctored', 'masters', True),
        ('proctored', 'professional', True),
        ('proctored', 'executive-education', True),
        ('proctored', 'audit', False),
        ('proctored', 'honor', False),
        ('proctored', None, False),
        ('practice', 'verified', True),
        ('practice', 'audit', False),
        ('onboarding', 'audit', False),
        ('timed', 'verified', True),
        ('timed', 'audit', True),
        ('timed', None, False),
    )
    @ddt.unpack
    def test_modes(self, exam_type, mode, is_allowed):
        self.mock_get_mode.return_value = mode
        exam = ExamFactory(exam_type=exam_type)
        if is_allowed:
            check_exam_enrollment(self.user, exam)
        else:
            with self.assertRaises(ExamEnrollmentRequired):
                check_exam_enrollment(self.user, exam)

    def test_without_mode_check(self):
        """Any active enrollment is enough if the mode is not checked."""
        exam = ExamFactory(exam_type='proctored')
        self.mock_get_mode.return_value = 'audit'
        check_exam_enrollment(self.user, exam, check_mode=False)

        self.mock_get_mode.return_value = None
        with self.assertRaises(ExamEnrollmentRequired):
            check_exam_enrollment(self.user, exam, check_mode=False)

    def test_staff_do_not_need_enrollment(self):
        exam = ExamFactory()
        course_staff = UserFactory()
        CourseStaffRoleFactory(user=course_staff, course_id=exam.course_id)

        check_exam_enrollment(course_staff, exam)
        check_exam_enrollment(UserFactory(is_staff=True), exam)
        self.mock_get_mode.assert_not_called()
