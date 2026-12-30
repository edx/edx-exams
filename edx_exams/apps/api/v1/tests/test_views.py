"""
Tests for the exams API views
"""
import json
import uuid
from datetime import datetime, timedelta
from unittest.mock import patch

import ddt
import pytz
from django.urls import reverse
from django.utils import timezone
from freezegun import freeze_time
from token_utils.api import unpack_token_for

from edx_exams.apps.api.serializers import ExamSerializer, StudentAttemptSerializer
from edx_exams.apps.api.test_utils import ExamsAPITestCase
from edx_exams.apps.core.exam_types import get_exam_type
from edx_exams.apps.core.exceptions import (
    ExamAttemptOnPastDueExam,
    ExamEnrollmentUnavailable,
    ExamIllegalStatusTransition
)
from edx_exams.apps.core.models import (
    CourseExamConfiguration,
    CourseStaffRole,
    Exam,
    ExamAttempt,
    ProctoringProvider,
    StudentAllowance
)
from edx_exams.apps.core.statuses import ExamAttemptStatus
from edx_exams.apps.core.test_utils.factories import (
    AssessmentControlResultFactory,
    CourseExamConfigurationFactory,
    ExamAttemptFactory,
    ExamFactory,
    ProctoringProviderFactory,
    StudentAllowanceFactory,
    UserFactory
)


@ddt.ddt
class CourseExamsViewTests(ExamsAPITestCase):
    """
    Tests CourseExamsView
    """

    def setUp(self):
        super().setUp()

        self.course_id = 'course-v1:edx+test+f19'
        self.content_id = '11111111'

        self.course_exam_config = CourseExamConfiguration.objects.create(
            course_id=self.course_id,
            provider=self.test_provider,
            allow_opt_out=False
        )

        self.exam = Exam.objects.create(
            resource_id=str(uuid.uuid4()),
            course_id=self.course_id,
            provider=self.test_provider,
            content_id=self.content_id,
            exam_name='test_exam',
            exam_type='proctored',
            time_limit_mins=30,
            due_date='2021-07-01 00:00:00',
            hide_after_due=False,
            is_active=True
        )

        self.url = reverse('api:v1:exams-course_exams', kwargs={'course_id': self.course_id})

    def patch_api(self, user, data):
        """
        Helper function to make a patch request to the API
        """

        data = json.dumps(data)
        headers = self.build_jwt_headers(user)

        return self.client.patch(self.url, data, **headers, content_type='application/json')

    def get_api(self, user):
        """
        Helper function to make a get request to the API
        """
        headers = self.build_jwt_headers(user)
        return self.client.get(self.url, **headers)

    def get_response(self, user, data, expected_response):
        """
        Helper function to get API response
        """
        response = self.patch_api(user, data)
        self.assertEqual(response.status_code, expected_response)

        return response

    def test_auth_failures(self):
        """
        Verify the endpoint validates permissions
        """

        # Test unauthenticated
        response = self.client.patch(self.url)
        self.assertEqual(response.status_code, 401)

        # Test non-staff worker
        random_user = UserFactory()
        self.get_response(random_user, [], 403)

    def test_course_staff_access(self):
        """
        Verify course staff can access endpoint
        """
        course_staff_user = UserFactory()
        CourseStaffRole.objects.create(user=course_staff_user, course_id=self.course_id)
        self.get_response(course_staff_user, [], 200)

    def test_exam_empty_exam_list(self):
        """
        Test that exams not included in request are marked as inactive
        """
        course_exams = Exam.objects.filter(course_id=self.course_id)
        self.assertEqual(len(course_exams.filter(is_active=True)), 1)
        self.assertEqual(len(course_exams.filter(is_active=False)), 0)

        self.get_response(self.user, [], 200)

        course_exams = Exam.objects.filter(course_id=self.course_id)
        self.assertEqual(len(course_exams.filter(is_active=True)), 0)
        self.assertEqual(len(course_exams.filter(is_active=False)), 1)

    def test_invalid_data(self):
        """
        Assert that endpoint returns 400 if data does not pass serializer validation
        """
        data = [
            {
                'content_id': '22222222',
                'exam_name': 'Test Exam 2',
                'exam_type': 'timed',
                'time_limit_mins': 30,
                'due_date': '2025-07-01 00:00:00',
                'hide_after_due': 'xxxx',
                'is_active': 'yyyy',
            }
        ]
        response = self.get_response(self.user, data, 400)
        self.assertIn('hide_after_due', response.data['errors'][0])
        self.assertIn('is_active', response.data['errors'][0])

    def test_invalid_exam_type(self):
        """
        Test that endpoint returns 400 if exam type is invalid
        """
        data = [
            {
                'content_id': '22222222',
                'exam_name': 'Test Exam 2',
                'exam_type': 'something_bad',
                'time_limit_mins': 30,
                'due_date': '2025-07-01 00:00:00',
                'hide_after_due': False,
                'is_active': True,
            }
        ]
        response = self.get_response(self.user, data, 400)
        self.assertIn('exam_type', response.data['errors'][0])

    def test_existing_exam_update(self):
        """
        Test that an exam can be updated if it already exists
        """

        data = [
            {
                'content_id': self.exam.content_id,
                'exam_name': 'Something Different',
                'exam_type': self.exam.exam_type,  # exam type differs from existing exam
                'time_limit_mins': 45,
                'due_date': self.exam.due_date,
                'hide_after_due': self.exam.hide_after_due,
                'is_active': self.exam.is_active,
            }
        ]
        self.get_response(self.user, data, 200)

        exam = Exam.objects.get(course_id=self.course_id, content_id=self.content_id)
        self.assertEqual(exam.exam_name, 'Something Different')
        self.assertEqual(exam.provider, self.exam.provider)
        self.assertEqual(exam.time_limit_mins, 45)
        self.assertEqual(exam.due_date, pytz.utc.localize(datetime.fromisoformat(self.exam.due_date)))
        self.assertEqual(exam.hide_after_due, self.exam.hide_after_due)
        self.assertEqual(exam.is_active, self.exam.is_active)

    def test_exam_modified_type(self):
        """
        Test that when updating an exam to a different exam_type, the pre-existing exam
        is marked as inactive, and a new exam is created
        """
        data = [
            {
                'content_id': self.exam.content_id,
                'exam_name': self.exam.exam_name,
                'exam_type': 'timed',  # exam type differs from existing exam
                'time_limit_mins': 30,
                'due_date': self.exam.due_date,
                'hide_after_due': self.exam.hide_after_due,
                'is_active': True,
            }
        ]
        self.get_response(self.user, data, 200)

        # check that proctored exam has been marked as inactive
        proctored_exam = Exam.objects.get(course_id=self.course_id, content_id=self.content_id, exam_type='proctored')
        self.assertFalse(proctored_exam.is_active)

        # check that timed exam has been created
        timed_exam = Exam.objects.get(course_id=self.course_id, content_id=self.content_id, exam_type='timed')
        self.assertEqual(timed_exam.exam_name, self.exam.exam_name)
        self.assertEqual(timed_exam.provider, None)
        self.assertEqual(timed_exam.time_limit_mins, 30)
        self.assertEqual(timed_exam.due_date, pytz.utc.localize(datetime.fromisoformat(self.exam.due_date)))
        self.assertEqual(timed_exam.hide_after_due, self.exam.hide_after_due)
        self.assertEqual(timed_exam.is_active, True)

        # modify same exam back to proctored
        data = [
            {
                'content_id': self.exam.content_id,
                'exam_name': self.exam.exam_name,
                'exam_type': 'proctored',  # exam type differs from existing exam
                'time_limit_mins': 30,
                'due_date': self.exam.due_date,
                'hide_after_due': self.exam.hide_after_due,
                'is_active': True,
            }
        ]
        self.get_response(self.user, data, 200)

        # a new exam should have been created for proctored
        exams = Exam.objects.filter(course_id=self.course_id, content_id=self.content_id)
        self.assertEqual(len(exams), 3)

        # check that the old proctored and timed exams are marked inactive
        timed_exam.refresh_from_db()
        proctored_exam.refresh_from_db()
        self.assertFalse(timed_exam.is_active)
        self.assertFalse(proctored_exam.is_active)

        # check that the new active exam data is correct
        proctored_exam_new = Exam.objects.get(course_id=self.course_id, content_id=self.content_id, is_active=True)
        self.assertEqual(proctored_exam_new.exam_name, self.exam.exam_name)
        self.assertEqual(proctored_exam_new.provider, self.exam.provider)
        self.assertEqual(proctored_exam_new.time_limit_mins, 30)
        self.assertEqual(proctored_exam_new.due_date, pytz.utc.localize(datetime.fromisoformat(self.exam.due_date)))
        self.assertEqual(proctored_exam_new.hide_after_due, self.exam.hide_after_due)
        self.assertEqual(proctored_exam_new.is_active, True)

    @ddt.data(
        (False, 'proctored', False),  # test case for a proctored exam with a course config
        (False, 'timed', True),  # test case for a timed exam with a course config
    )
    @ddt.unpack
    def test_exams_config(self, other_course_id, exam_type, expect_none_provider):
        """
        Test that the correct provider is set for a new exam based on the course's exam config
        """
        course_id = 'courses-v1:edx+testing2+2022' if other_course_id else self.course_id
        provider = None if expect_none_provider else self.test_provider

        data = [
            {
                'content_id': '22222222',
                'exam_name': 'Test Exam 2',
                'exam_type': exam_type,
                'time_limit_mins': 30,
                'due_date': '2025-07-01 00:00:00',
                'hide_after_due': False,
                'is_active': True,
            }
        ]

        self.url = reverse('api:v1:exams-course_exams', kwargs={'course_id': course_id})
        self.get_response(self.user, data, 200)

        self.assertEqual(len(Exam.objects.filter(course_id=self.course_id)), 1 if other_course_id else 2)
        new_exam = Exam.objects.get(content_id='22222222')
        self.assertEqual(new_exam.exam_name, 'Test Exam 2')
        self.assertEqual(new_exam.exam_type, exam_type)
        self.assertEqual(new_exam.provider, provider)
        self.assertEqual(new_exam.time_limit_mins, 30)
        self.assertEqual(new_exam.due_date, pytz.utc.localize(datetime.fromisoformat('2025-07-01 00:00:00')))
        self.assertEqual(new_exam.hide_after_due, False)
        self.assertEqual(new_exam.is_active, True)

    def test_exams_for_course(self):
        """
        Test that given a valid course id, a list of exams for that course are returned
        """
        response = self.get_api(self.user)
        self.assertEqual(response.status_code, 200)

        exams_response = response.data
        self.assertEqual(len(exams_response), 1)

        self.assertEqual(exams_response[0]['exam_name'], self.exam.exam_name)

    def test_no_exams_for_course(self):
        """
        Test that an emtpy 200 response is returned for a course with no exams
        """
        # use course_id not associated with any exams
        course_id = 'courses-v1:edx+testing2+2022'
        CourseExamConfigurationFactory.create(course_id=course_id)
        self.url = reverse('api:v1:exams-course_exams', kwargs={'course_id': course_id})

        response = self.get_api(self.user)
        self.assertEqual(response.status_code, 200)

        exams_response = response.data
        self.assertEqual(len(exams_response), 0)


@ddt.ddt
class CourseExamConfigurationsViewTests(ExamsAPITestCase):
    """
    Test CourseExamConfigurationsView
    """

    def setUp(self):
        super().setUp()

        self.course_id = 'course-v1:edx+test+f19'

        self.url = reverse('api:v1:course-exam-config', kwargs={'course_id': self.course_id})

    def patch_api(self, user, data):
        """
        Helper function to make patch request to the API
        """

        data = json.dumps(data)
        headers = self.build_jwt_headers(user)

        return self.client.patch(self.url, data, **headers, content_type='application/json')

    def test_patch_auth_failures(self):
        """
        Verify the endpoint validates permissions
        """
        # Test unauthenticated
        response = self.client.patch(self.url)
        self.assertEqual(response.status_code, 401)

        # Test non-staff user
        random_user = UserFactory()
        response = self.patch_api(random_user, {})
        self.assertEqual(403, response.status_code)

    def test_course_staff_write_access(self):
        """
        Verify course staff have write access
        """
        course_staff_user = UserFactory()
        CourseStaffRole.objects.create(user=course_staff_user, course_id=self.course_id, role='staff')
        CourseStaffRole.objects.create(user=course_staff_user, course_id=self.course_id, role='instructor')
        response = self.patch_api(course_staff_user, {
            'provider': None,
            'escalation_email': None,
        })
        self.assertEqual(204, response.status_code)

    @ddt.data(
        {},
        {'escalation_email': 'test@example.com'},
        {'provider': 'test-provider'}
    )
    def test_patch_invalid_data_missing_data(self, data):
        """
        Assert that endpoint returns 400 if any required parameter is missing
        """
        response = self.patch_api(self.user, data)
        self.assertEqual(400, response.status_code)

    def test_patch_invalid_data_escalation_email(self):
        """
        Assert that endpoint returns 400 if provider is None but escalation_email is not
        """
        data = {'provider': None, 'escalation_email': 'test@example.com'}

        response = self.patch_api(self.user, data)
        self.assertEqual(400, response.status_code)

    def test_patch_invalid_data_invalid_escalation_email(self):
        """
        Assert that endpoint returns 400 if the escalation email is not a valid email.
        """
        data = {'provider': 'test_provider', 'escalation_email': 'test'}

        response = self.patch_api(self.user, data)
        self.assertEqual(400, response.status_code)

    @ddt.data('nonexistent_provider', '')
    def test_patch_invalid_provider(self, provider_name):
        """
        Assert endpoint returns 400 if provider is invalid
        """
        data = {'provider': provider_name}

        response = self.patch_api(self.user, data)
        self.assertEqual(400, response.status_code)

    def test_patch_config_update(self):
        """
        Test that config is updated
        """
        CourseExamConfiguration.objects.create(
            course_id=self.course_id,
            provider=self.test_provider,
        )
        provider = ProctoringProvider.objects.create(
            name='test_provider_2',
            verbose_name='testing_provider_2',
            lti_configuration_id='223456789'
        )
        escalation_email = 'test@example.com'

        data = {'provider': provider.name, 'escalation_email': escalation_email}

        response = self.patch_api(self.user, data)
        self.assertEqual(204, response.status_code)
        self.assertEqual(len(CourseExamConfiguration.objects.all()), 1)

        config = CourseExamConfiguration.get_configuration_for_course(self.course_id)
        self.assertEqual(config.provider, provider)
        self.assertEqual(config.escalation_email, escalation_email)

    def test_patch_config_update_exams(self):
        """
        Test that config is updated
        """
        CourseExamConfiguration.objects.create(
            course_id=self.course_id,
            provider=self.test_provider,
        )
        provider = ProctoringProvider.objects.create(
            name='test_provider_2',
            verbose_name='testing_provider_2',
            lti_configuration_id='223456789'
        )
        Exam.objects.create(
            resource_id=str(uuid.uuid4()),
            course_id=self.course_id,
            provider=self.test_provider,
            content_id='11111',
            exam_name='test_exam1',
            exam_type='proctored',
            time_limit_mins=30,
            due_date='2021-07-01 00:00:00',
            hide_after_due=False,
            is_active=True
        )
        Exam.objects.create(
            resource_id=str(uuid.uuid4()),
            course_id=self.course_id,
            provider=self.test_provider,
            content_id='22222',
            exam_name='test_exam2',
            exam_type='proctored',
            time_limit_mins=30,
            due_date='2021-07-01 00:00:00',
            hide_after_due=False,
            is_active=True
        )
        exams = Exam.objects.filter(course_id=self.course_id, is_active=True)
        self.assertEqual(2, len(exams))

        escalation_email = 'test@example.com'

        data = {'provider': provider.name, 'escalation_email': escalation_email}
        response = self.patch_api(self.user, data)
        self.assertEqual(204, response.status_code)
        self.assertEqual(len(CourseExamConfiguration.objects.all()), 1)
        config = CourseExamConfiguration.get_configuration_for_course(self.course_id)
        self.assertEqual(config.provider, provider)
        self.assertEqual(config.escalation_email, escalation_email)

        exams = Exam.objects.filter(course_id=self.course_id, is_active=True)
        self.assertEqual(2, len(exams))
        for exam in exams:
            self.assertEqual(provider, exam.provider)

        inactive_exams = Exam.objects.filter(course_id=self.course_id, is_active=False)
        self.assertEqual(2, len(inactive_exams))
        for exam in inactive_exams:
            self.assertEqual(self.test_provider, exam.provider)

        # updating to the same provider is a do nothing, no new exams
        data = {'provider': provider.name, 'escalation_email': escalation_email}
        response = self.patch_api(self.user, data)
        self.assertEqual(204, response.status_code)
        self.assertEqual(len(CourseExamConfiguration.objects.all()), 1)
        config = CourseExamConfiguration.get_configuration_for_course(self.course_id)
        self.assertEqual(config.provider, provider)
        self.assertEqual(config.escalation_email, escalation_email)

        exams = Exam.objects.filter(course_id=self.course_id, is_active=True)
        self.assertEqual(2, len(exams))
        for exam in exams:
            self.assertEqual(provider, exam.provider)

        inactive_exams = Exam.objects.filter(course_id=self.course_id, is_active=False)
        self.assertEqual(2, len(inactive_exams))
        for exam in inactive_exams:
            self.assertEqual(self.test_provider, exam.provider)

        # updating back to the original provider creates two new active exams, now 4 inactive
        data = {'provider': self.test_provider.name, 'escalation_email': 'test@example.com'}
        response = self.patch_api(self.user, data)
        self.assertEqual(204, response.status_code)
        self.assertEqual(len(CourseExamConfiguration.objects.all()), 1)
        config = CourseExamConfiguration.get_configuration_for_course(self.course_id)
        self.assertEqual(config.provider, self.test_provider)
        self.assertEqual(config.escalation_email, escalation_email)

        exams = Exam.objects.filter(course_id=self.course_id, is_active=True)
        self.assertEqual(2, len(exams))
        for exam in exams:
            self.assertEqual(self.test_provider, exam.provider)

        inactive_exams = Exam.objects.filter(course_id=self.course_id, is_active=False)
        self.assertEqual(4, len(inactive_exams))

    def test_patch_config_create(self):
        """
        Test that config is created
        """
        escalation_email = 'test@example.com'
        data = {'provider': 'test_provider', 'escalation_email': escalation_email}

        response = self.patch_api(self.user, data)
        self.assertEqual(204, response.status_code)
        self.assertEqual(len(CourseExamConfiguration.objects.all()), 1)

        config = CourseExamConfiguration.get_configuration_for_course(self.course_id)
        self.assertEqual(config.provider, self.test_provider)
        self.assertEqual(config.escalation_email, escalation_email)

    def test_patch_null_provider(self):
        """
        Assert provider can be explicitly set to null
        """
        data = {'provider': None, 'escalation_email': None}

        response = self.patch_api(self.user, data)
        self.assertEqual(204, response.status_code)
        self.assertEqual(len(CourseExamConfiguration.objects.all()), 1)

        config = CourseExamConfiguration.get_configuration_for_course(self.course_id)
        self.assertEqual(config.provider, None)
        self.assertEqual(config.escalation_email, None)

    def test_get_config(self):
        """
        Non-staff users can get course configuration
        """
        CourseExamConfiguration.objects.create(
            course_id=self.course_id,
            provider=self.test_provider
        )
        nonstaff_user = UserFactory()
        headers = self.build_jwt_headers(nonstaff_user)
        response = self.client.get(self.url, **headers)
        self.assertEqual(200, response.status_code)
        self.assertEqual('test_provider', response.data.get('provider'))

    def test_get_missing_config(self):
        """
        Returns null values if no configuration exists
        """
        nonstaff_user = UserFactory()
        headers = self.build_jwt_headers(nonstaff_user)
        response = self.client.get(self.url, **headers)
        self.assertEqual(200, response.status_code)
        self.assertIsNone(response.data.get('provider'))


class ProctoringProvidersViewTest(ExamsAPITestCase):
    """
    Tests ProctoringProvidersView
    """

    def get_response(self, org=None):
        """
        Helper function to make a get request
        """
        url = reverse('api:v1:proctoring-providers-list')
        if org:
            url += f'?org={org}'
        response = self.client.get(url, **self.build_jwt_headers(self.user))
        return response

    def test_requires_authentication(self):
        """
        Anonymous users cannot list the proctoring providers
        """
        self.client.logout()
        response = self.client.get(reverse('api:v1:proctoring-providers-list'))
        self.assertEqual(response.status_code, 401)

    def test_proctoring_providers_list(self):
        test_provider2 = ProctoringProviderFactory()
        response = self.get_response()
        response_data_list = []

        for item in response.data:
            response_data_list.append(item['name'])

        response_data_list.sort()

        self.assertEqual(response.status_code, 200)
        self.assertIn(response_data_list[0], self.test_provider.name)
        self.assertIn(response_data_list[1], test_provider2.name)

    def test_proctoring_providers_by_org(self):
        org_provider = ProctoringProviderFactory.create(
            org_key='edx'
        )
        other_org_provider = ProctoringProviderFactory.create(
            org_key='other'
        )
        response = self.get_response(org='edx')

        returned_providers = [item['name'] for item in response.data]

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 2)
        self.assertIn(org_provider.name, returned_providers)
        self.assertIn(self.test_provider.name, returned_providers)
        self.assertNotIn(other_org_provider.name, returned_providers)

    def test_proctoring_providers_list_empty(self):

        self.test_provider.delete()

        response = self.get_response()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 0)


@ddt.ddt
class ExamAccessTokensViewsTests(ExamsAPITestCase):
    """
    Tests for Exam Access Token Views.
    """

    def setUp(self):
        super().setUp()

        enrollment_patcher = patch(
            'edx_exams.apps.core.enrollment.get_active_enrollment_mode', return_value='verified'
        )
        self.mock_get_enrollment_mode = enrollment_patcher.start()
        self.addCleanup(enrollment_patcher.stop)

        self.course_id = 'course-v1:edx+test+f19'

        self.user.is_staff = False

        self.due_date = timezone.now() + timedelta(minutes=5)
        self.exam = Exam.objects.create(
            resource_id=str(uuid.uuid4()),
            course_id=self.course_id,
            provider=self.test_provider,
            content_id='abcd1234',
            exam_name='test_exam',
            exam_type='proctored',
            time_limit_mins=30,
            due_date=self.due_date,
            hide_after_due=False,
            is_active=True
        )
        self.exam_id = self.exam.id
        self.url = reverse('api:v1:exam-access-tokens',
                           kwargs={'exam_id': self.exam_id})

        self.past_due_date = timezone.now() - timedelta(minutes=5)
        self.past_due_exam = Exam.objects.create(
            resource_id=str(uuid.uuid4()),
            course_id=self.course_id,
            provider=self.test_provider,
            content_id='past1234',
            exam_name='test_exam',
            exam_type='proctored',
            time_limit_mins=30,
            due_date=self.past_due_date,
            hide_after_due=False,
            is_active=True
        )

        self.past_due_exam_id = self.past_due_exam.id
        self.past_due_url = reverse('api:v1:exam-access-tokens', kwargs={'exam_id': self.past_due_exam_id})

    def get_exam_access(self, user, url):
        """
        Helper function to make a get request
        """
        headers = self.build_jwt_headers(user)
        return self.client.get(url, **headers)

    def assert_valid_exam_access_token(self, response, user, exam):
        token = response.data.get('exam_access_token')
        self.assertEqual(unpack_token_for(token, user.lms_user_id).get('course_id'), exam.course_id)
        self.assertEqual(unpack_token_for(token, user.lms_user_id).get('content_id'), exam.content_id)

    def test_auth_failures(self):
        """
        Verify the endpoint validates permissions
        """
        # Test unauthenticated
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 401)

    def test_exam_not_found(self):
        """
        Verify the endpoint returns 404 if exam is not found
        """
        url = reverse('api:v1:exam-access-tokens', kwargs={'exam_id': 86})

        headers = self.build_jwt_headers(self.user)
        response = self.client.get(url, **headers)
        self.assertEqual(response.status_code, 404)

    def test_access_not_granted(self):
        """
        Verify the endpoint doesn't grant access for an exam
        without an existing exam attempt or past due date
        while user is not course staff.
        """
        self.user.is_staff = False
        response = self.get_exam_access(self.user, self.url)
        self.assertEqual(403, response.status_code)

    @ddt.data(
        (False, 'started', 200),
        (False, 'created', 403),
        (True, 'verified', 200),
        (True, 'created', 403),
    )
    @ddt.unpack
    def test_access_granted_started_exam_attempt(self, exam_past_due, attempt_status, response_status):
        """
        Verify the endpoint grants/doesn't grant access for an exam
        based on the status of the exam attempt.
        """
        exam = self.past_due_exam if exam_past_due else self.exam
        due_date = self.past_due_date if exam_past_due else self.due_date

        allowed_time_limit_mins = exam.time_limit_mins
        start_time = due_date - timedelta(minutes=allowed_time_limit_mins/2)
        ExamAttempt.objects.create(
            user=self.user,
            exam=exam,
            attempt_number=1,
            status=attempt_status,
            start_time=start_time,
            allowed_time_limit_mins=allowed_time_limit_mins
        )

        url = reverse('api:v1:exam-access-tokens', kwargs={'exam_id': exam.id})
        response = self.get_exam_access(self.user, url)
        self.assertEqual(response_status, response.status_code)
        if response_status == 200:
            self.assert_valid_exam_access_token(response, self.user, exam)

    @ddt.data(
        ('started', None, None, 403),  # not enrolled
        ('started', 'audit', None, 200),  # any active enrollment
        ('started', None, ExamEnrollmentUnavailable, 200),  # do not interrupt a started exam
        (None, None, None, 403),
        (None, None, ExamEnrollmentUnavailable, 503),
    )
    @ddt.unpack
    def test_enrollment(self, attempt_status, mode, error, response_status):
        """
        Verify that access requires an active enrollment, with or without an exam attempt
        """
        self.mock_get_enrollment_mode.return_value = mode
        self.mock_get_enrollment_mode.side_effect = error
        url = self.past_due_url
        if attempt_status:
            url = self.url
            ExamAttemptFactory(
                user=self.user, exam=self.exam, status=attempt_status, start_time=timezone.now(),
            )

        response = self.get_exam_access(self.user, url)
        self.assertEqual(response.status_code, response_status)
        self.assertEqual('exam_access_token' in response.data, response_status == 200)

    def test_access_not_granted_started_exam_attempt_missing_start_time(self):
        """
        Verify the endpoint does not grant access for an exam
        with an existing, started exam attempt that is missing start_time.
        """
        allowed_time_limit_mins = self.exam.time_limit_mins
        ExamAttempt.objects.create(
            user=self.user,
            exam=self.exam,
            attempt_number=1,
            status='started',
            allowed_time_limit_mins=allowed_time_limit_mins
        )

        response = self.get_exam_access(self.user, self.url)
        self.assertEqual(403, response.status_code)

    @ddt.data(
        ('started', 200),
        ('created', 403),
    )
    @ddt.unpack
    def test_access_no_due_date(self, attempt_status, response_status):
        """
        Verify the endpoint grants access for an exam
        with no due date, if started exam attempt.
        """
        no_due_date_exam = Exam.objects.create(
            resource_id=str(uuid.uuid4()),
            course_id=self.course_id,
            provider=self.test_provider,
            content_id='noduedate234',
            exam_name='test_exam',
            exam_type='proctored',
            time_limit_mins=30,
            hide_after_due=False,
            is_active=True
        )

        no_due_date_url = reverse('api:v1:exam-access-tokens', kwargs={'exam_id': no_due_date_exam.id})

        allowed_time_limit_mins = no_due_date_exam.time_limit_mins
        start_time = timezone.now() - timedelta(minutes=allowed_time_limit_mins/2)
        ExamAttempt.objects.create(
            user=self.user,
            exam=no_due_date_exam,
            attempt_number=1,
            status=attempt_status,
            start_time=start_time,
            allowed_time_limit_mins=allowed_time_limit_mins
        )

        response = self.get_exam_access(self.user, no_due_date_url)
        self.assertEqual(response_status, response.status_code)
        if response_status == 200:
            self.assert_valid_exam_access_token(response, self.user, no_due_date_exam)

    @ddt.data(
        (True, 200),
        (False, 403),
    )
    @ddt.unpack
    def test_access_user_is_course_staff(self, is_course_staff, response_status):
        """
        Verify the endpoint immediately grants access
        for anyone who is course staff.
        """
        self.user.is_staff = is_course_staff

        response = self.get_exam_access(self.user, self.url)
        self.assertEqual(response_status, response.status_code)
        if response_status == 200:
            self.assert_valid_exam_access_token(response, self.user, self.exam)

    def test_access_not_granted_if_hide_after_due(self):
        """
        Verify the endpoint does not grant access for past-due exam
        when the exam is set to hide after due.
        """
        past_due_exam_hide = Exam.objects.create(
            resource_id=str(uuid.uuid4()),
            course_id=self.course_id,
            provider=self.test_provider,
            content_id='hideafterdue1234',
            exam_name='test_exam',
            exam_type='proctored',
            time_limit_mins=30,
            due_date=self.past_due_date,
            hide_after_due=True,
            is_active=True
        )

        past_due_url = reverse('api:v1:exam-access-tokens', kwargs={'exam_id': past_due_exam_hide.id})

        start_time = self.past_due_date - timedelta(minutes=60)
        allowed_time_limit_mins = past_due_exam_hide.time_limit_mins
        ExamAttempt.objects.create(
            user=self.user,
            exam=past_due_exam_hide,
            attempt_number=1,
            status='verified',
            start_time=start_time,
            allowed_time_limit_mins=allowed_time_limit_mins
        )

        response = self.get_exam_access(self.user, past_due_url)
        self.assertEqual(403, response.status_code)

    def test_access_not_granted_no_status_exam_attempt(self):
        """
        Verify the endpoint does not grant access for an exam
        with an existing exam attempt that is not started.
        """
        start_time = self.due_date - timedelta(minutes=60)
        allowed_time_limit_mins = self.exam.time_limit_mins
        ExamAttempt.objects.create(
            user=self.user,
            exam=self.exam,
            attempt_number=1,
            start_time=start_time,
            allowed_time_limit_mins=allowed_time_limit_mins
        )

        response = self.get_exam_access(self.user, self.url)
        self.assertEqual(403, response.status_code)

    @ddt.data(
        (timedelta(minutes=35), timedelta(minutes=0), 403),  # exam attempt with zero time remaining
        (timedelta(minutes=10), timedelta(minutes=10), 403),  # exam attempt that is past due date
        (timedelta(minutes=20), timedelta(minutes=0), 200),  # exam attempt time remaining less than due date
    )
    @ddt.unpack
    def test_access_granted_started_exam_attempt_various_times(self, start_delta, current_time_delta, response_status):
        """
        Verify the endpoint grants access for an exam
        with an existing exam attempt.
        """

        # freeze time adding the delta to the due_date, this way we can manipulate if the due date has actually passed
        with freeze_time(timezone.now() + current_time_delta):
            start_time = self.due_date - start_delta
            allowed_time_limit_mins = self.exam.time_limit_mins
            ExamAttempt.objects.create(
                user=self.user,
                exam=self.exam,
                attempt_number=1,
                status='started',
                start_time=start_time,
                allowed_time_limit_mins=allowed_time_limit_mins
            )

            response = self.get_exam_access(self.user, self.url)
        self.assertEqual(response_status, response.status_code)
        if response_status == 200:
            self.assert_valid_exam_access_token(response, self.user, self.exam)

    def test_access_granted_past_due_exam_no_attempt(self):
        """
        Verify the endpoint grants access for an exam
        with no existing attempt that is past due.
        """
        response = self.get_exam_access(self.user, self.past_due_url)
        self.assertEqual(200, response.status_code)
        self.assert_valid_exam_access_token(response, self.user, self.past_due_exam)

    @ddt.data(
        (timedelta(minutes=20), timedelta(minutes=0), 200, True),  # exam attempt time remaining more than default exp
        (timedelta(minutes=34.5), timedelta(minutes=0), 200, False),  # exam attempt time remaining less than default
    )
    @ddt.unpack
    def test_expiration_started_exam_attempt_various_times(self, start_delta, current_time_delta,
                                                           response_status, is_default):
        """
        Verify the endpoint grants access for an exam
        with an existing exam attempt and that the exp
        window is correct.
        """

        # freeze time adding the delta to the due_date, this way we can manipulate if the due date has actually passed
        with freeze_time(timezone.now() + current_time_delta):
            start_time = self.due_date - start_delta
            allowed_time_limit_mins = self.exam.time_limit_mins
            ExamAttempt.objects.create(
                user=self.user,
                exam=self.exam,
                attempt_number=1,
                status='started',
                start_time=start_time,
                allowed_time_limit_mins=allowed_time_limit_mins
            )

            response = self.get_exam_access(self.user, self.url)
        self.assertEqual(response_status, response.status_code)

        self.assert_valid_exam_access_token(response, self.user, self.exam)
        expiration = response.data.get('exam_access_token_expiration')
        default_secs = 60
        if is_default:
            self.assertEqual(expiration, default_secs)
        else:
            self.assertNotEqual(expiration, default_secs)


class LatestExamAttemptViewTest(ExamsAPITestCase):
    """
    Tests LatestExamAttemptView
    """

    def setUp(self):
        super().setUp()

        self.course_id = 'course-v1:edx+test+f19'
        self.content_id = 'block-v1:edX+test+2023+type@sequential+block@1111111111'

        self.course_exam_config = CourseExamConfiguration.objects.create(
            course_id=self.course_id,
            provider=self.test_provider,
            allow_opt_out=False
        )

        self.exam = Exam.objects.create(
            resource_id=str(uuid.uuid4()),
            course_id=self.course_id,
            provider=self.test_provider,
            content_id=self.content_id,
            exam_name='test_exam',
            exam_type='proctored',
            time_limit_mins=30,
            due_date='2040-07-01 00:00:00',
            hide_after_due=False,
            is_active=True
        )

        self.other_user = UserFactory()
        self.now = timezone.now()

    def get_api(self, user, content_id=None):
        """
        Helper function to make get request to the API
        """

        headers = self.build_jwt_headers(user)
        url = reverse('api:v1:exams-attempt-latest')
        if content_id:
            url += f'?content_id={content_id}'
        return self.client.get(url, **headers, content_type='application/json')

    def create_mock_attempt(self, user, status, start_time, allowed_time_limit_mins):
        """
        Helper function to create exam attempt objects
        """
        return ExamAttempt.objects.create(
            user=user,
            exam=self.exam,
            attempt_number=1,
            status=status,
            start_time=start_time,
            allowed_time_limit_mins=allowed_time_limit_mins
        )

    @patch('edx_exams.apps.api.v1.views.check_if_exam_timed_out')
    @patch('edx_exams.apps.api.v1.views.get_active_attempt_for_user')
    def test_get_without_content_id(self, mock_get_active_attempt_for_user, mock_check_if_exam_timed_out):
        """
        Test that the GET function in the ExamAttempt view returns
        the expected exam attempt for a user with status 200
        """

        mock_attempt = self.create_mock_attempt(self.user, ExamAttemptStatus.started, self.now, 60)

        mock_get_active_attempt_for_user.return_value = mock_attempt
        mock_check_if_exam_timed_out.return_value = mock_attempt

        response = self.get_api(self.user)

        self.assertEqual(response.status_code, 200)

        # Assert attempt id's are the same, as time_remaining_seconds will differ
        self.assertEqual(response.data.get('attempt_id'), mock_attempt.id)
        mock_get_active_attempt_for_user.assert_called_once_with(mock_attempt.user.id)
        mock_check_if_exam_timed_out.assert_called_once_with(mock_attempt)

    @patch('edx_exams.apps.api.v1.views.check_if_exam_timed_out')
    @patch('edx_exams.apps.api.v1.views.get_exam_by_content_id')
    @patch('edx_exams.apps.api.v1.views.get_active_attempt_for_user')
    @patch('edx_exams.apps.api.v1.views.get_current_exam_attempt')
    def test_get_with_content_id(self, mock_get_current_exam_attempt, mock_get_active_attempt_for_user,
                                 mock_get_exam_by_content_id, mock_check_if_exam_timed_out):
        """
        GET with a content_id query parameter should return the latest attempt for that exam
        """
        mock_attempt = self.create_mock_attempt(self.user, ExamAttemptStatus.started, self.now, 60)
        mock_get_current_exam_attempt.return_value = mock_attempt
        mock_check_if_exam_timed_out.return_value = mock_attempt
        mock_get_exam_by_content_id.return_value = self.exam

        response = self.get_api(self.user, mock_attempt.exam.content_id)

        self.assertEqual(response.status_code, 200)

        # Assert attempt id's are the same, as time_remaining_seconds will differ
        self.assertEqual(response.data.get('attempt_id'), mock_attempt.id)
        mock_get_current_exam_attempt.assert_called_once_with(self.user.id, self.exam.id)
        mock_get_active_attempt_for_user.assert_not_called()
        mock_check_if_exam_timed_out.assert_called_once_with(mock_attempt)

    @patch('edx_exams.apps.api.v1.views.check_if_exam_timed_out')
    @patch('edx_exams.apps.api.v1.views.get_active_attempt_for_user')
    def test_cannot_get_attempts_for_other_user(self, mock_get_active_attempt_for_user, mock_check_if_exam_timed_out):
        """
        Test that a user cannot view the exam attempts of another user
        """

        current_users_attempt = self.create_mock_attempt(self.user, ExamAttemptStatus.started, self.now, 60)
        other_users_attempt = self.create_mock_attempt(self.other_user, ExamAttemptStatus.submitted, self.now, 60)

        mock_get_active_attempt_for_user.return_value = current_users_attempt
        mock_check_if_exam_timed_out.return_value = current_users_attempt
        response = self.get_api(self.user)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data.get('attempt_id'), current_users_attempt.id)
        self.assertNotEqual(response.data.get('attempt_id'), other_users_attempt.id)
        mock_get_active_attempt_for_user.assert_called_once_with(self.user.id)

    @patch('edx_exams.apps.api.v1.views.get_active_exam_attempt')
    def test_no_attempts_for_user(self, mock_get_legacy_active_exam_attempt):
        """
        Test that if the user has no exam attempts, that the endpoint returns None
        """

        mock_get_legacy_active_exam_attempt.return_value = {}, 200
        response = self.get_api(self.user)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {})

    @patch('edx_exams.apps.api.v1.views.check_if_exam_timed_out')
    @patch('edx_exams.apps.api.v1.views.get_active_attempt_for_user')
    def test_submit_on_timeout(self, mock_get_active_attempt_for_user, mock_check_if_exam_timed_out):
        """
        Test if the view returns an exam whose status is changed to be submitted
        """

        one_hour_ago = timezone.now() - timedelta(hours=1)
        three_days_ago = timezone.now() - timedelta(days=3)

        # Expected return value
        current_attempt = self.create_mock_attempt(self.user, ExamAttemptStatus.started, one_hour_ago, None)

        # Other value, which should not be returned
        self.create_mock_attempt(self.user, ExamAttemptStatus.started, three_days_ago, None)

        # Mock return of attempt data before it is updated
        mock_get_active_attempt_for_user.return_value = current_attempt
        # Update attempt to 'submitted'
        ExamAttempt.objects.update_or_create(start_time=one_hour_ago, defaults={'status': ExamAttemptStatus.submitted})
        # Mock return attempt data after it is updated
        mock_check_if_exam_timed_out.return_value = current_attempt

        response = self.get_api(self.user)

        self.assertEqual(response.data, StudentAttemptSerializer(current_attempt).data)
        mock_get_active_attempt_for_user.assert_called_once_with(self.user.id)
        mock_check_if_exam_timed_out.assert_called_once_with(current_attempt)

    @patch('edx_exams.apps.api.v1.views.check_if_exam_timed_out')
    @patch('edx_exams.apps.api.v1.views.get_active_attempt_for_user')
    @patch('edx_exams.apps.api.v1.views.get_active_exam_attempt')
    def test_active_legacy_service_attempt(self, mock_get_legacy_active_exam_attempt,
                                           mock_get_active_attempt_for_user, mock_check_if_exam_timed_out):
        """
        Test that if the user has an active edx-proctoring attempt, the endpoint returns it
        """

        mock_attempt = self.create_mock_attempt(self.user, ExamAttemptStatus.created, None, 60)
        mock_get_active_attempt_for_user.return_value = mock_attempt
        mock_check_if_exam_timed_out.return_value = mock_attempt

        mock_get_legacy_active_exam_attempt.return_value = ({'attempt_id': 123}, 200)

        response = self.get_api(self.user)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data.get('attempt_id'), 123)

    @patch('edx_exams.apps.api.v1.views.check_if_exam_timed_out')
    @patch('edx_exams.apps.api.v1.views.get_active_attempt_for_user')
    @patch('edx_exams.apps.api.v1.views.get_active_exam_attempt')
    def test_ignore_legacy_service_errors(self, mock_get_legacy_active_exam_attempt,
                                          mock_get_active_attempt_for_user, mock_check_if_exam_timed_out):
        """
        Test that if edx-proctoring returns an error we ignore the response and return latest attempt
        """

        mock_attempt = self.create_mock_attempt(self.user, ExamAttemptStatus.submitted, None, 60)
        mock_get_active_attempt_for_user.return_value = mock_attempt
        mock_check_if_exam_timed_out.return_value = mock_attempt

        mock_get_legacy_active_exam_attempt.return_value = ('bad things', 500)

        response = self.get_api(self.user)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data.get('attempt_id'), mock_attempt.id)


@ddt.ddt
class ExamAttemptViewTest(ExamsAPITestCase):
    """
    Tests ExamAttemptView
    """

    def setUp(self):
        super().setUp()

        enrollment_patcher = patch(
            'edx_exams.apps.core.enrollment.get_active_enrollment_mode', return_value='verified'
        )
        self.mock_get_enrollment_mode = enrollment_patcher.start()
        self.addCleanup(enrollment_patcher.stop)

        self.exam = ExamFactory(
            provider=self.test_provider,
        )

        self.non_staff_user = UserFactory()
        self.course_staff_user = UserFactory()
        CourseStaffRole.objects.create(user=self.course_staff_user, course_id=self.exam.course_id)

    def delete_api(self, user, attempt_id):
        """
        Helper function to make delete request to the API
        """

        headers = self.build_jwt_headers(user)
        url = reverse('api:v1:exams-attempt', args=[attempt_id])

        return self.client.delete(url, **headers)

    def put_api(self, user, attempt_id, data):
        """
        Helper function to make patch request to the API
        """

        data = json.dumps(data)
        headers = self.build_jwt_headers(user)
        url = reverse('api:v1:exams-attempt', args=[attempt_id])

        return self.client.put(url, data, **headers, content_type='application/json')

    def post_api(self, user, data):
        """
        Helper function to make post request to the API
        """
        data = json.dumps(data)
        headers = self.build_jwt_headers(user)
        url = reverse('api:v1:exams-attempt')

        return self.client.post(url, data, **headers, content_type='application/json')

    def test_put_user_update_permissions(self):
        """
        Test that non-staff users cannot update the attempt of another user
        """
        # create non-staff user with attempt
        other_user = UserFactory()
        attempt = ExamAttemptFactory(
            user=other_user,
            exam=self.exam,
        )

        # try to update other user's attempt
        response = self.put_api(self.non_staff_user, attempt.id, {'action': 'start'})
        self.assertEqual(response.status_code, 403)

    def test_put_attempt_does_not_exist(self):
        """
        Test that updating an attempt that does not exist fails
        """
        response = self.put_api(self.non_staff_user, 111111111, {'action': 'start'})
        self.assertEqual(response.status_code, 400)

    @ddt.data(
        ('start', ExamAttemptStatus.started),
        ('stop', ExamAttemptStatus.ready_to_submit),
        ('submit', ExamAttemptStatus.submitted),
        ('click_download_software', ExamAttemptStatus.download_software_clicked),
        ('error', ExamAttemptStatus.error),
    )
    @ddt.unpack
    @patch('edx_exams.apps.api.v1.views.update_attempt_status')
    def test_put_learner_update_exam_attempt(self, action, expected_status, mock_update_attempt_status):
        """
        Test that an exam can be updated
        """
        # create exam attempt for user
        attempt = ExamAttemptFactory(
            user=self.non_staff_user,
            exam=self.exam,
        )

        mock_update_attempt_status.return_value = attempt.id

        response = self.put_api(self.non_staff_user, attempt.id, {'action': action})
        self.assertEqual(response.status_code, 200)
        mock_update_attempt_status.assert_called_once_with(attempt.id, expected_status)

    @ddt.data(
        ('verify', ExamAttemptStatus.verified),
        ('reject', ExamAttemptStatus.rejected),
    )
    @ddt.unpack
    @patch('edx_exams.apps.api.v1.views.update_attempt_status')
    def test_put_staff_update_exam_attempt(self, action, expected_status, mock_update_attempt_status):
        """
        Test staff/instructor updates
        """
        # create exam attempt for user
        attempt = ExamAttemptFactory(
            user=self.non_staff_user,
            exam=self.exam,
        )

        mock_update_attempt_status.return_value = attempt.id

        response = self.put_api(self.course_staff_user, attempt.id, {'action': action})
        self.assertEqual(response.status_code, 200)
        mock_update_attempt_status.assert_called_once_with(attempt.id, expected_status)

    def test_put_learner_verify(self):
        """
        Test that a learner account cannot verify an attempt
        but course staff can
        """
        # create exam attempt for user
        attempt = ExamAttemptFactory(
            user=self.non_staff_user,
            exam=self.exam,
        )

        response = self.put_api(self.non_staff_user, attempt.id, {'action': 'verify'})
        self.assertEqual(response.status_code, 400)

        response = self.put_api(self.course_staff_user, attempt.id, {'action': 'verify'})
        self.assertEqual(response.status_code, 200)

    @patch('edx_exams.apps.api.v1.views.update_attempt_status')
    def test_put_exception_raised(self, mock_update_attempt_status):
        """
        Test that if an exception is raised, endpoint returns 400 with error message
        """
        error_msg = 'Something bad happened'
        mock_update_attempt_status.side_effect = ExamIllegalStatusTransition(error_msg)

        attempt = ExamAttemptFactory(
            user=self.non_staff_user,
            exam=self.exam,
        )

        response = self.put_api(self.non_staff_user, attempt.id, {'action': 'start'})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(error_msg, response.data.get('detail'))

    def test_put_invalid_action(self):
        """
        Test that an unrecognized action fails
        """
        attempt = ExamAttemptFactory(
            user=self.non_staff_user,
            exam=self.exam,
            status=ExamAttemptStatus.started,
        )

        # try to update other user's attempt
        response = self.put_api(self.non_staff_user, attempt.id, {'action': 'junk'})
        self.assertEqual(response.status_code, 400)
        # check that error message is specific to starting an attempt
        self.assertIn('Unrecognized action', response.data['detail'])

    @ddt.data(
        (None, None, 403),
        ('audit', None, 403),
        (None, ExamEnrollmentUnavailable, 503),
        ('verified', None, 200),
    )
    @ddt.unpack
    def test_post_enrollment(self, mode, error, response_status):
        """
        Test that an attempt is only created for a learner with an eligible enrollment
        """
        self.mock_get_enrollment_mode.return_value = mode
        self.mock_get_enrollment_mode.side_effect = error

        response = self.post_api(self.non_staff_user, {'start_clock': 'false', 'exam_id': self.exam.id})
        self.assertEqual(response.status_code, response_status)
        self.assertEqual(ExamAttempt.objects.filter(user=self.non_staff_user).exists(), response_status == 200)

    def test_post_missing_exam(self):
        """
        Test that an exam that does not exist returns 400
        """
        response = self.post_api(self.non_staff_user, {'start_clock': 'false', 'exam_id': 9999999})
        self.assertEqual(response.status_code, 400)

    def test_start_requires_enrollment(self):
        """
        Test that a learner who is not enrolled can resume a started attempt but not start a new one
        """
        self.mock_get_enrollment_mode.return_value = None
        attempt = ExamAttemptFactory(
            user=self.non_staff_user, exam=self.exam, status=ExamAttemptStatus.ready_to_start,
        )
        response = self.put_api(self.non_staff_user, attempt.id, {'action': 'start'})
        self.assertEqual(response.status_code, 403)

        attempt.status = ExamAttemptStatus.ready_to_submit
        attempt.start_time = timezone.now()
        attempt.save()
        response = self.put_api(self.non_staff_user, attempt.id, {'action': 'start'})
        self.assertEqual(response.status_code, 200)

    @patch('edx_exams.apps.api.v1.views.create_exam_attempt')
    def test_post_exception_raised(self, mock_create_attempt):
        """
        Test that endpoint returns 400 if exception is raised
        """
        error_msg = 'Something bad happened'
        mock_create_attempt.side_effect = ExamAttemptOnPastDueExam(error_msg)

        data = {
            'start_clock': 'false',
            'exam_id': self.exam.id,
        }
        response = self.post_api(self.non_staff_user, data)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(error_msg, response.data['detail'])

    @ddt.data(
        True,
        False,
    )
    @patch('edx_exams.apps.api.v1.views.create_exam_attempt')
    @patch('edx_exams.apps.api.v1.views.update_attempt_status')
    def test_post_create_attempt(self, start_immediately, mock_update_attempt, mock_create_attempt):
        """
        Test that an exam attempt can be created
        """
        mock_attempt_id = 1111111
        mock_create_attempt.return_value = mock_attempt_id
        mock_update_attempt.return_value = mock_attempt_id

        data = {
            'start_clock': str(start_immediately).lower(),
            'exam_id': self.exam.id,
        }

        response = self.post_api(self.non_staff_user, data)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['exam_attempt_id'], mock_attempt_id)

        mock_create_attempt.assert_called_once_with(self.exam.id, self.non_staff_user.id)

        if start_immediately:
            mock_update_attempt.assert_called_once_with(mock_attempt_id, ExamAttemptStatus.started)

    @ddt.data(
        ('timed', 200, ExamAttemptStatus.started),
        ('proctored', 400, ExamAttemptStatus.created),
        ('practice', 400, ExamAttemptStatus.created),
    )
    @ddt.unpack
    def test_post_start_clock(self, exam_type, response_status, attempt_status):
        """
        Test that only an exam without proctoring can start as soon as the attempt is created
        """
        self.exam.exam_type = exam_type
        self.exam.save()

        response = self.post_api(self.non_staff_user, {'start_clock': 'true', 'exam_id': self.exam.id})
        self.assertEqual(response.status_code, response_status)

        attempt = ExamAttempt.objects.get(user=self.non_staff_user, exam=self.exam)
        self.assertEqual(attempt.status, attempt_status)

    @ddt.data(
        ExamAttemptStatus.created,
        ExamAttemptStatus.submitted,
        ExamAttemptStatus.verified,
        ExamAttemptStatus.rejected,
        ExamAttemptStatus.second_review_required,
    )
    def test_learner_cannot_delete_own_attempt(self, attempt_status):
        """
        Learners cannot delete their own exam attempts, whatever the status
        """
        attempt = ExamAttemptFactory(
            user=self.non_staff_user,
            exam=self.exam,
            status=attempt_status,
        )

        response = self.delete_api(self.non_staff_user, attempt.id)
        self.assertEqual(response.status_code, 403)
        self.assertTrue(ExamAttempt.objects.filter(id=attempt.id).exists())

    def test_learner_cannot_delete_attempt_of_other_user(self):
        """
        Learners cannot delete the exam attempts of other users
        """
        attempt = ExamAttemptFactory(
            user=UserFactory(),
            exam=self.exam,
        )

        response = self.delete_api(self.non_staff_user, attempt.id)
        self.assertEqual(response.status_code, 403)
        self.assertTrue(ExamAttempt.objects.filter(id=attempt.id).exists())

    def test_staff_delete_attempt(self):
        """
        Test that staff can delete any exam attempt
        """
        attempt = ExamAttemptFactory(
            user=self.non_staff_user,
            exam=self.exam,
        )

        response = self.delete_api(self.course_staff_user, attempt.id)
        self.assertEqual(response.status_code, 204)
        with self.assertRaises(ExamAttempt.DoesNotExist):
            attempt.refresh_from_db()

    def test_delete_attempt_with_bad_attempt_id(self):
        """
        Test that a bad attempt ID returns 400
        """
        response = self.delete_api(self.course_staff_user, 9999999)
        self.assertEqual(response.status_code, 400)


class ExamAttemptListViewTests(ExamsAPITestCase):
    """
    Tests ExamAttemptListView
    """
    def setUp(self):
        super().setUp()

        config = CourseExamConfigurationFactory.create()
        self.course_id = config.course_id

        self.exam_1 = ExamFactory.create()
        self.exam_2 = ExamFactory.create()

    def get_api(self, exam_id, user=None, page_limit=20):
        """
        Helper function to make GET request to the API
        """
        user = user or self.user
        headers = self.build_jwt_headers(user)
        url = reverse(
            'api:v1:instructor-attempts-list',
            kwargs={'course_id': self.course_id}
        )

        return self.client.get(f'{url}?exam_id={exam_id}&limit={page_limit}', **headers)

    def test_requires_staff_user(self):
        """
        Users that are neither staff nor course staff access this endpoint
        """
        non_staff_user = UserFactory.create()
        response = self.get_api(self.exam_1.id, user=non_staff_user)
        self.assertEqual(response.status_code, 403)

    def test_course_staff_access(self):
        """
        Course staff can access this endpoint
        """
        course_staff_user = UserFactory.create()
        CourseStaffRole.objects.create(user=course_staff_user, course_id=self.course_id)
        response = self.get_api(self.exam_1.id, user=course_staff_user)
        self.assertEqual(response.status_code, 200)

    def test_exam_in_another_course(self):
        """
        Users cannot access exams that are not in their course
        """
        course_staff_user = UserFactory.create()
        CourseStaffRole.objects.create(user=course_staff_user, course_id=self.course_id)
        exam_in_another_course = ExamFactory.create(
            course_id='course-v1:edx+another+course',
        )
        response = self.get_api(exam_in_another_course.id)
        self.assertEqual(response.status_code, 404)

    def test_get_attempt_list_response_data(self):
        """
        Test that a list of attempts includes the expected fields
        """
        # attempts for a different exam should not return
        ExamAttemptFactory.create_batch(3, exam=self.exam_2)

        # 3 junk attempts, we'll test the 4th/5th explicitly
        # for one reviewed and one unreviewed attempt
        ExamAttemptFactory.create_batch(3, exam=self.exam_1)
        user = UserFactory.create(username='attempt_test_user')
        attempt = ExamAttemptFactory.create(
            user=user,
            exam=self.exam_1,
            status=ExamAttemptStatus.submitted,
            start_time=timezone.now() - timedelta(hours=2),
        )
        reviewed_attempt = ExamAttemptFactory.create(
            user=user,
            exam=self.exam_1,
            status=ExamAttemptStatus.verified,
            start_time=timezone.now() - timedelta(hours=4),
            end_time=timezone.now() - timedelta(hours=3),
        )
        AssessmentControlResultFactory.create(
            attempt=reviewed_attempt,
            severity=0.1,
            reason_code='1',
            incident_time=reviewed_attempt.end_time,
        )

        response = self.get_api(self.exam_1.id)
        results = response.data.get('results')
        self.maxDiff = None
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data.get('count'), 5)
        self.assertDictEqual(results[1], {
            'username': 'attempt_test_user',
            'attempt_id': attempt.id,
            'attempt_status': ExamAttemptStatus.submitted,
            'start_time': attempt.start_time,
            'end_time': attempt.end_time,
            'allowed_time_limit_mins': attempt.allowed_time_limit_mins,
            'exam_type': self.exam_1.exam_type,
            'exam_display_name': self.exam_1.exam_name,
            'proctored_review': None,
        })
        self.assertDictEqual(results[0], {
            'username': 'attempt_test_user',
            'attempt_id': reviewed_attempt.id,
            'attempt_status': ExamAttemptStatus.verified,
            'start_time': reviewed_attempt.start_time,
            'end_time': reviewed_attempt.end_time,
            'allowed_time_limit_mins': reviewed_attempt.allowed_time_limit_mins,
            'exam_type': self.exam_1.exam_type,
            'exam_display_name': self.exam_1.exam_name,
            'proctored_review': {
                'submission_time': reviewed_attempt.end_time,
                'severity': '0.10',
                'submission_reason': 'Submitted by user',
            },
        })

    def test_get_attempt_list_response_pagination(self):
        """
        Test that the response includes pagination data
        """
        ExamAttemptFactory.create_batch(12, exam=self.exam_1)
        ExamAttemptFactory.create_batch(5, exam=self.exam_2)

        response = self.get_api(self.exam_1.id, page_limit=5)
        next_url = response.data.get('next')
        self.assertEqual(
            next_url,
            f'http://testserver/api/v1/instructor_view/course_id/{self.course_id}/attempts?exam_id=1&limit=5&offset=5',
        )
        self.assertEqual(response.data.get('count'), 12)
        self.assertEqual(len(response.data.get('results')), 5)

        headers = self.build_jwt_headers(self.user)
        response = self.client.get(next_url, **headers)

        next_url = response.data.get('next')
        self.assertEqual(
            next_url,
            f'http://testserver/api/v1/instructor_view/course_id/{self.course_id}/attempts?exam_id=1&limit=5&offset=10',
        )
        self.assertEqual(
            response.data.get('previous'),
            f'http://testserver/api/v1/instructor_view/course_id/{self.course_id}/attempts?exam_id=1&limit=5',
        )
        self.assertEqual(response.data.get('count'), 12)
        self.assertEqual(len(response.data.get('results')), 5)

        response = self.client.get(next_url, **headers)
        self.assertEqual(len(response.data.get('results')), 2)


class CourseExamAttemptViewTest(ExamsAPITestCase):
    """
    Tests CourseExamAttemptView
    """

    def setUp(self):
        super().setUp()

        self.course_id = 'course-v1:edx+test+f19'
        self.content_id = 'block-v1:edX+test+2023+type@sequential+block@1111111111'

        self.course_exam_config = CourseExamConfiguration.objects.create(
            course_id=self.course_id,
            provider=self.test_provider,
            allow_opt_out=False
        )

        self.exam = Exam.objects.create(
            resource_id=str(uuid.uuid4()),
            course_id=self.course_id,
            provider=self.test_provider,
            content_id=self.content_id,
            exam_name='test_exam',
            exam_type='proctored',
            time_limit_mins=30,
            due_date=timezone.now() + timedelta(days=1),
            hide_after_due=False,
            is_active=True
        )

    def get_api(self, user, course_id, content_id):
        """
        Helper function to make patch request to the API
        """

        headers = self.build_jwt_headers(user)
        url = reverse(
            'api:v1:student-course_exam_attempt',
            kwargs={'course_id': course_id, 'content_id': content_id}
        )

        return self.client.get(url, **headers)

    def create_mock_attempt(self, user, status, start_time, allowed_time_limit_mins):
        """
        Helper function to create exam attempt objects
        """
        return ExamAttempt.objects.create(
            user=user,
            exam=self.exam,
            attempt_number=1,
            status=status,
            start_time=start_time,
            allowed_time_limit_mins=allowed_time_limit_mins
        )

    def test_no_exam(self):
        """
        Test endpoint for a content ID that doesn't exist
        """
        response = self.get_api(self.user, self.course_id, '1111111')
        self.assertEqual(response.data['exam'], {})

    def test_no_active_attempt(self):
        """
        Test endpoint for an existing exam, but no attempt for user
        """
        exam_type_class = get_exam_type(self.exam.exam_type)
        expected_data = ExamSerializer(self.exam).data
        expected_data['type'] = self.exam.exam_type
        expected_data['is_proctored'] = exam_type_class.is_proctored
        expected_data['is_practice_exam'] = exam_type_class.is_practice
        expected_data['total_time'] = self.exam.time_limit_mins
        expected_data['backend'] = self.exam.provider.verbose_name
        expected_data['passed_due_date'] = False
        expected_data['attempt'] = {}

        response = self.get_api(self.user, self.course_id, self.content_id)
        response_exam = response.data['exam']

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response_exam, expected_data)

    def test_user_has_allowance(self):
        """
        Test that if user has an allowance, the total time is calculated correctly
        """
        StudentAllowanceFactory.create(
            user=self.user,
            exam=self.exam,
            extra_time_mins=30
        )

        response = self.get_api(self.user, self.course_id, self.content_id)
        response_exam = response.data['exam']
        self.assertEqual(response_exam['total_time'], self.exam.time_limit_mins + 30)

    def test_active_attempt(self):
        """
        Test that if attempt exists, it is returned as part of the exam object
        """
        attempt = ExamAttempt.objects.create(
            user=self.user,
            exam=self.exam,
            attempt_number=1,
            status=ExamAttemptStatus.created,
        )
        serialized_attempt = StudentAttemptSerializer(attempt).data

        response = self.get_api(self.user, self.course_id, self.content_id)

        self.assertEqual(response.status_code, 200)
        response_exam = response.data.get('exam')

        self.assertEqual(response_exam['attempt'], serialized_attempt)

    @patch('edx_exams.apps.api.v1.views.check_if_exam_timed_out')
    def test_submit_on_timeout(self, mock_check_if_exam_timed_out):
        """
        Test if the view returns an exam whose status is changed to be submitted
        """

        one_hour_ago = timezone.now() - timedelta(hours=1)

        current_attempt = self.create_mock_attempt(self.user, ExamAttemptStatus.started, one_hour_ago, 60)

        # Mock attempt with status 'submitted' returned by API function `check_if_exam_timed_out`
        mock_return_attempt = current_attempt
        mock_return_attempt.status = ExamAttemptStatus.submitted
        mock_check_if_exam_timed_out.return_value = mock_return_attempt

        response = self.get_api(self.user, self.course_id, self.content_id)
        response_exam = response.data.get('exam')

        # Update current_attempt status to 'submitted'
        ExamAttempt.objects.update_or_create(start_time=one_hour_ago, defaults={'status': ExamAttemptStatus.submitted})

        self.assertEqual(response_exam['attempt'], StudentAttemptSerializer(current_attempt).data)
        mock_check_if_exam_timed_out.assert_called_once_with(current_attempt)

    def test_timed_exam(self):
        """
        Test that None is returned as the backend for a timed attempt
        """
        timed_content_id = 'block-v1:edX+test+2023+type@sequential+block@22222222'

        Exam.objects.create(
            resource_id=str(uuid.uuid4()),
            course_id=self.course_id,
            content_id=timed_content_id,
            exam_name='test_exam',
            exam_type='timed',
            time_limit_mins=30,
            due_date='2040-07-01T00:00:00Z',
            hide_after_due=False,
            is_active=True
        )

        response = self.get_api(self.user, self.course_id, timed_content_id)
        response_exam = response.data['exam']

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response_exam['backend'])


class ProctoringSettingsViewTest(ExamsAPITestCase):
    """
    Tests ProctoringSettingsView
    """

    def setUp(self):
        super().setUp()

        self.config = CourseExamConfigurationFactory()

        self.exam = ExamFactory(
            provider=self.test_provider
        )

    def get_api(self, user, course_id, exam_id):
        """
        Helper function to make patch request to the API
        """

        headers = self.build_jwt_headers(user)
        url = reverse(
            'api:v1:proctoring-settings',
            kwargs={'course_id': course_id, 'exam_id': exam_id}
        )

        return self.client.get(url, **headers)

    def test_no_exam(self):
        """
        Test that the endpoint returns for an invalid exam ID
        """
        response = self.get_api(self.user, self.exam.course_id, 12345)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {'proctoring_escalation_email': self.config.escalation_email})

    def test_exam_provider(self):
        """
        Test that the exam provider info is returned
        """
        response = self.get_api(self.user, self.exam.course_id, self.exam.id)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data,
            {
                'provider_tech_support_email': self.test_provider.tech_support_email,
                'provider_tech_support_phone': self.test_provider.tech_support_phone,
                'provider_tech_support_url': self.test_provider.tech_support_url,
                'provider_name': self.test_provider.verbose_name,
                'proctoring_escalation_email': self.config.escalation_email,
            }
        )


class AllowanceViewTests(ExamsAPITestCase):
    """
    Tests AllowanceView
    """

    def setUp(self):
        super().setUp()

        self.course_id = 'course-v1:edx+test+f19'
        self.exam = ExamFactory(
            course_id=self.course_id,
        )

    # pylint: disable=too-many-positional-arguments
    def request_api(self, method, user, course_id, data=None, allowance_id=None):
        """
        Helper function to make API request
        """
        assert method in ['get', 'post', 'delete']
        headers = self.build_jwt_headers(user)
        url = reverse(
            'api:v1:course-allowances',
            kwargs={'course_id': course_id}
        )
        if allowance_id:
            url = f'{url}/{allowance_id}'

        if data:
            return getattr(self.client, method)(url, json.dumps(data), **headers, content_type='application/json')
        else:
            return getattr(self.client, method)(url, **headers)

    def test_auth_required(self):
        """
        Test endpoint requires authentication and a staff user
        """

        # no auth
        response = self.client.get(
            reverse('api:v1:course-allowances', kwargs={'course_id': self.course_id}),
        )
        self.assertEqual(response.status_code, 401)

        # no permissions
        user = UserFactory.create(is_staff=False)
        response = self.request_api('get', user, self.course_id)
        self.assertEqual(response.status_code, 403)

        # course staff has access
        course_staff_user = UserFactory.create()
        CourseStaffRole.objects.create(user=course_staff_user, course_id=self.course_id)
        response = self.request_api('get', course_staff_user, self.course_id)
        self.assertEqual(response.status_code, 200)

    def test_get_allowances(self):
        """
        Test that the endpoint returns allowances for the requested course
        and only the requested course
        """
        other_exam_in_course = ExamFactory.create(course_id=self.exam.course_id)
        StudentAllowanceFactory.create(
            exam=self.exam,
            user=self.user,
        )
        StudentAllowanceFactory.create(
            exam=other_exam_in_course,
            user=self.user,
        )
        StudentAllowanceFactory.create(
            exam=ExamFactory.create(course_id='course-v1:edx+another+course'),
            user=self.user,
        )

        response = self.request_api('get', self.user, self.exam.course_id)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 2)

        response.data.sort(key=lambda x: x['id'])
        self.assertDictEqual(response.data[0], {
            'id': 1,
            'exam_id': self.exam.id,
            'user_id': self.user.id,
            'exam_name': self.exam.exam_name,
            'username': self.user.username,
            'email': self.user.email,
            'extra_time_mins': 30,
        })
        self.assertDictEqual(response.data[1], {
            'id': 2,
            'exam_id': other_exam_in_course.id,
            'user_id': self.user.id,
            'exam_name': other_exam_in_course.exam_name,
            'username': self.user.username,
            'email': self.user.email,
            'extra_time_mins': 30,
        })

    def test_get_empty_response(self):
        """
        Test that the endpoint returns an empty list if no allowances exist
        """
        response = self.request_api('get', self.user, 'course-v1:edx+no+allowances')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, [])

    def test_delete(self):
        """
        Test that the endpoint deletes an allowance
        """
        allowance = StudentAllowanceFactory.create(
            exam=self.exam,
            user=self.user,
        )

        response = self.request_api('delete', self.user, self.exam.course_id, allowance_id=allowance.id)
        self.assertEqual(response.status_code, 204)
        self.assertFalse(StudentAllowance.objects.filter(id=allowance.id).exists())

    def test_delete_not_found(self):
        """
        Test that 404 is returned if allowance does not exist
        """
        response = self.request_api('delete', self.user, self.exam.course_id, allowance_id=19)
        self.assertEqual(response.status_code, 404)

    def test_delete_not_allowed(self):
        """
        Test that 404 is returned if the allowance is not for the authorized course
        """
        other_course_id = 'course-v1:edx+another+course'
        allowance = StudentAllowanceFactory.create(
            exam=ExamFactory.create(course_id=other_course_id),
            user=self.user,
        )
        response = self.request_api('delete', self.user, self.exam.course_id, allowance_id=allowance.id)
        self.assertEqual(response.status_code, 404)

    def test_post_allowances(self):
        """
        Test that the endpoint creates allowances for the given request data
        """
        other_exam_in_course = ExamFactory.create(course_id=self.exam.course_id)
        other_user = UserFactory()
        StudentAllowanceFactory.create(
            exam=self.exam,
            user=self.user,
            extra_time_mins=30,
        )
        StudentAllowanceFactory.create(
            exam=other_exam_in_course,
            user=self.user,
            extra_time_mins=30,
        )

        request_data = [
            {'exam_id': self.exam.id, 'username': self.user.username, 'extra_time_mins': 45},
            {'exam_id': other_exam_in_course.id, 'username': self.user.username, 'extra_time_mins': 45},
            {'exam_id': other_exam_in_course.id, 'email': other_user.email, 'extra_time_mins': 45},
        ]

        response = self.request_api('post', self.user, self.exam.course_id, data=request_data)
        self.assertEqual(response.status_code, 200)

        course_allowances = StudentAllowance.objects.all()
        self.assertEqual(len(course_allowances), 3)

        self.assertEqual(len(StudentAllowance.objects.filter(user_id=self.user.id)), 2)
        self.assertEqual(len(StudentAllowance.objects.filter(extra_time_mins=45)), 3)

    def test_post_allowances_empty(self):
        """
        Test that 400 response is returned for empty list
        """
        response = self.request_api('post', self.user, self.exam.course_id, data=[])
        self.assertEqual(response.status_code, 400)

    def test_post_invalid_field_value(self):
        """
        Test that 400 response is returned if serializer is invalid due to incorrect field type
        """
        request_data = [
            {'exam_id': self.exam.id, 'username': self.user.username, 'extra_time_mins': 'yyyy'},
        ]
        response = self.request_api('post', self.user, self.exam.course_id, data=request_data)
        self.assertEqual(response.status_code, 400)

    def test_post_missing_user(self):
        """
        Test that 400 response is returned if serializer is invalid due to missing required field
        """
        request_data = [
            {'exam_id': self.exam.id, 'extra_time_mins': 45},
        ]
        response = self.request_api('post', self.user, self.exam.course_id, data=request_data)
        self.assertEqual(response.status_code, 400)

    def test_post_invalid_user(self):
        """
        Test that 400 response is returned if a username/email does not exist
        """
        request_data = [
            {'exam_id': self.exam.id, 'username': 'junk', 'extra_time_mins': 45},
        ]
        response = self.request_api('post', self.user, self.exam.course_id, data=request_data)
        self.assertEqual(response.status_code, 400)

    def test_post_unauthorized_course(self):
        """
        Test that an error is returned when atttempting to create an allowance for
        an exam in a different course.
        """
        other_course_id = 'course-v1:edx+another+course'
        other_course_exam = ExamFactory.create(course_id=other_course_id)

        request_data = [
            {'exam_id': self.exam.id, 'username': self.user.username, 'extra_time_mins': 45},
            {'exam_id': other_course_exam.id, 'username': self.user.username, 'extra_time_mins': 45},
        ]
        response = self.request_api('post', self.user, self.exam.course_id, data=request_data)
        self.assertEqual(response.status_code, 400)


class UserOnboardingViewTest(ExamsAPITestCase):
    """
    Tests UserOnboardingView
    """
    def setUp(self):
        super().setUp()

        self.course_id = 'course-v1:edx+test+f19'
        CourseExamConfigurationFactory.create(course_id=self.course_id)

    def get_api(self):
        """
        Helper function to make patch request to the API
        """

        headers = self.build_jwt_headers(self.user)
        url = reverse(
            'api:v1:student-onboarding',
            kwargs={'course_id': self.course_id}
        )

        return self.client.get(url, **headers)

    def test_auth_required(self):
        """
        Test endpoint requires authentication
        """

        # no auth
        response = self.client.get(
            reverse('api:v1:student-onboarding', kwargs={'course_id': self.course_id}),
        )
        self.assertEqual(response.status_code, 401)

    def test_404_response(self):
        """
        Test that endpoint returns 404 response
        """

        response = self.get_api()
        self.assertEqual(response.status_code, 404)


class CertificateProctoringStatusViewTests(ExamsAPITestCase):
    """
    Tests CertificateProctoringStatusView
    """

    def setUp(self):
        super().setUp()

        self.course_id = 'course-v1:edx+test+f19'
        self.learner = UserFactory.create(lms_user_id=4242)
        self.exam = ExamFactory.create(course_id=self.course_id, provider=self.test_provider)

    def get_api(self, user=None, course_id=None, lms_user_id='4242'):
        """
        Helper function to make GET request to the API
        """
        user = user or self.user
        headers = self.build_jwt_headers(user)
        url = reverse(
            'api:v1:certificate-proctoring-status',
            kwargs={'course_id': course_id or self.course_id},
        )
        if lms_user_id is not None:
            url = f'{url}?lms_user_id={lms_user_id}'
        return self.client.get(url, **headers)

    def test_learner_is_forbidden(self):
        """
        A learner cannot read proctoring statuses, not even their own
        """
        response = self.get_api(user=self.learner)
        self.assertEqual(response.status_code, 403)

    def test_course_staff_is_forbidden(self):
        """
        Course staff are not service accounts and cannot call this endpoint
        """
        course_staff_user = UserFactory.create()
        CourseStaffRole.objects.create(user=course_staff_user, course_id=self.course_id)
        response = self.get_api(user=course_staff_user)
        self.assertEqual(response.status_code, 403)

    def test_requires_lms_user_id(self):
        """
        A missing or malformed lms_user_id is a bad request
        """
        self.assertEqual(self.get_api(lms_user_id=None).status_code, 400)
        self.assertEqual(self.get_api(lms_user_id='abc').status_code, 400)

    def test_no_attempt(self):
        """
        An exam with no attempt is returned with null attempt fields
        """
        response = self.get_api()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['course_id'], self.course_id)
        self.assertEqual(response.data['lms_user_id'], 4242)
        self.assertEqual(len(response.data['exams']), 1)
        exam_data = response.data['exams'][0]
        self.assertEqual(exam_data['exam_id'], self.exam.id)
        self.assertEqual(exam_data['content_id'], self.exam.content_id)
        self.assertIsNone(exam_data['attempt_id'])
        self.assertIsNone(exam_data['status'])

    def test_unknown_learner(self):
        """
        A learner that edx-exams has never seen gets exams with no attempts
        """
        response = self.get_api(lms_user_id='999999')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data['exams']), 1)
        self.assertIsNone(response.data['exams'][0]['status'])

    def test_latest_attempt_is_returned(self):
        """
        The newest attempt wins when a learner has more than one
        """
        ExamAttemptFactory.create(
            user=self.learner, exam=self.exam, status=ExamAttemptStatus.rejected, attempt_number=1,
        )
        newest = ExamAttemptFactory.create(
            user=self.learner, exam=self.exam, status=ExamAttemptStatus.submitted, attempt_number=2,
        )

        response = self.get_api()

        exam_data = response.data['exams'][0]
        self.assertEqual(exam_data['attempt_id'], newest.id)
        self.assertEqual(exam_data['status'], ExamAttemptStatus.submitted)

    def test_latest_attempt_is_by_created_not_attempt_number_or_modified(self):
        """
        The newest attempt by creation time wins, even if an older attempt has a higher attempt
        number or was modified more recently (for example a late proctoring review callback).
        """
        older = ExamAttemptFactory.create(
            user=self.learner, exam=self.exam, status=ExamAttemptStatus.verified, attempt_number=2,
        )
        newer = ExamAttemptFactory.create(
            user=self.learner, exam=self.exam, status=ExamAttemptStatus.submitted, attempt_number=1,
        )
        now = datetime.now(pytz.UTC)
        ExamAttempt.objects.filter(id=older.id).update(created=now - timedelta(days=2))
        ExamAttempt.objects.filter(id=newer.id).update(created=now - timedelta(days=1))
        # Touch the older attempt last so its ``modified`` is the most recent.
        older.refresh_from_db()
        older.status = ExamAttemptStatus.verified
        older.save()

        response = self.get_api()

        exam_data = response.data['exams'][0]
        self.assertEqual(exam_data['attempt_id'], newer.id)
        self.assertEqual(exam_data['status'], ExamAttemptStatus.submitted)

    def test_attempts_created_at_the_same_time_fall_back_to_highest_id(self):
        """
        Attempts with identical creation times resolve deterministically to the highest id
        """
        first = ExamAttemptFactory.create(user=self.learner, exam=self.exam, status=ExamAttemptStatus.rejected)
        second = ExamAttemptFactory.create(user=self.learner, exam=self.exam, status=ExamAttemptStatus.verified)
        same_time = datetime.now(pytz.UTC)
        ExamAttempt.objects.filter(id__in=[first.id, second.id]).update(created=same_time)

        response = self.get_api()

        self.assertEqual(response.data['exams'][0]['attempt_id'], second.id)

    def test_multiple_exams(self):
        """
        Every proctored exam in the course is reported, each with its own status
        """
        second_exam = ExamFactory.create(course_id=self.course_id, provider=self.test_provider)
        ExamAttemptFactory.create(user=self.learner, exam=self.exam, status=ExamAttemptStatus.verified)
        ExamAttemptFactory.create(
            user=self.learner, exam=second_exam, status=ExamAttemptStatus.second_review_required,
        )

        response = self.get_api()

        statuses = {item['exam_id']: item['status'] for item in response.data['exams']}
        self.assertEqual(statuses, {
            self.exam.id: ExamAttemptStatus.verified,
            second_exam.id: ExamAttemptStatus.second_review_required,
        })

    def test_only_active_non_practice_proctored_exams(self):
        """
        Timed, practice, onboarding and inactive exams are not part of certificate decisions
        """
        for exam_type in ('timed', 'practice', 'onboarding'):
            other = ExamFactory.create(course_id=self.course_id, provider=self.test_provider, exam_type=exam_type)
            ExamAttemptFactory.create(user=self.learner, exam=other, status=ExamAttemptStatus.submitted)
        inactive = ExamFactory.create(course_id=self.course_id, provider=self.test_provider, is_active=False)
        ExamAttemptFactory.create(user=self.learner, exam=inactive, status=ExamAttemptStatus.submitted)

        response = self.get_api()

        self.assertEqual([item['exam_id'] for item in response.data['exams']], [self.exam.id])

    def test_other_course_and_other_learner_are_excluded(self):
        """
        Attempts for another course or another learner never leak into the response
        """
        other_course_exam = ExamFactory.create(course_id='course-v1:edx+other+f19', provider=self.test_provider)
        ExamAttemptFactory.create(user=self.learner, exam=other_course_exam, status=ExamAttemptStatus.submitted)
        other_learner = UserFactory.create(lms_user_id=777)
        ExamAttemptFactory.create(user=other_learner, exam=self.exam, status=ExamAttemptStatus.submitted)

        response = self.get_api()

        self.assertEqual([item['exam_id'] for item in response.data['exams']], [self.exam.id])
        self.assertIsNone(response.data['exams'][0]['status'])

    def test_course_without_exams(self):
        """
        A course with no proctored exams returns an empty list
        """
        response = self.get_api(course_id='course-v1:edx+empty+f19')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['exams'], [])

    def test_timed_out_attempt_is_reported_as_submitted_but_not_saved(self):
        """
        An in-progress attempt whose time has run out is reported as submitted, without
        changing what is stored
        """
        attempt = ExamAttemptFactory.create(
            user=self.learner,
            exam=self.exam,
            status=ExamAttemptStatus.started,
            start_time=timezone.now() - timedelta(days=2),
            allowed_time_limit_mins=30,
        )

        with patch('edx_exams.apps.api.v1.views.check_if_exam_timed_out') as mock_timeout_check:
            response = self.get_api()

        mock_timeout_check.assert_not_called()
        self.assertEqual(response.data['exams'][0]['status'], ExamAttemptStatus.submitted)
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, ExamAttemptStatus.started)

    def test_ready_to_submit_timed_out_attempt_is_reported_as_submitted(self):
        """
        ready_to_submit is also an in-progress status
        """
        ExamAttemptFactory.create(
            user=self.learner,
            exam=self.exam,
            status=ExamAttemptStatus.ready_to_submit,
            start_time=timezone.now() - timedelta(days=2),
            allowed_time_limit_mins=30,
        )

        response = self.get_api()

        self.assertEqual(response.data['exams'][0]['status'], ExamAttemptStatus.submitted)

    def test_attempt_with_time_remaining_is_reported_as_stored(self):
        """
        An in-progress attempt that still has time left keeps its stored status
        """
        ExamAttemptFactory.create(
            user=self.learner,
            exam=self.exam,
            status=ExamAttemptStatus.started,
            start_time=timezone.now() - timedelta(minutes=5),
            allowed_time_limit_mins=30,
        )

        response = self.get_api()

        self.assertEqual(response.data['exams'][0]['status'], ExamAttemptStatus.started)

    def test_non_in_progress_attempt_is_never_rewritten(self):
        """
        A finished attempt is reported as stored even when its time window has passed
        """
        ExamAttemptFactory.create(
            user=self.learner,
            exam=self.exam,
            status=ExamAttemptStatus.verified,
            start_time=timezone.now() - timedelta(days=2),
            allowed_time_limit_mins=30,
        )

        response = self.get_api()

        self.assertEqual(response.data['exams'][0]['status'], ExamAttemptStatus.verified)
