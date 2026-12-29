""" Tests for the middleware that routes requests to edx-proctoring """
import ddt
from django.urls import reverse

from edx_exams.apps.api.test_utils import ExamsAPITestCase


@ddt.ddt
class UnsupportedMethodTest(ExamsAPITestCase):
    """ Tests for request methods that the edx-proctoring override views do not support """

    course_id = 'course-v1:edx+test+f19'

    @ddt.data(
        ('exams-course_exams', {}),
        ('student-course_exam_attempt', {'content_id': 'abcd1234'}),
        ('proctoring-settings', {'exam_id': 1}),
        ('student-onboarding', {}),
    )
    @ddt.unpack
    def test_unsupported_method(self, url_name, url_kwargs):
        """
        Anonymous users get a 401 and signed-in users get a 405
        """
        url = reverse(f'api:v1:{url_name}', kwargs={'course_id': self.course_id, **url_kwargs})

        self.assertEqual(self.client.delete(url).status_code, 401)
        self.assertEqual(self.client.delete(url, **self.build_jwt_headers(self.user)).status_code, 405)
