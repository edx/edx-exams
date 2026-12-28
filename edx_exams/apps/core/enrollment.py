"""
Checks that a user is enrolled in the course of an exam. The LMS owns the enrollment data.
"""
import logging
from posixpath import join as urljoin
from urllib.parse import quote

from django.conf import settings
from requests.exceptions import RequestException

from edx_exams.apps.core.exam_types import get_exam_type
from edx_exams.apps.core.exceptions import ExamEnrollmentRequired, ExamEnrollmentUnavailable
from edx_exams.apps.core.rest_utils import get_client, make_request

log = logging.getLogger(__name__)

LMS_ENROLLMENT_API_TPL = 'api/enrollment/v1/enrollment/{}'

# (connect, read) timeout in seconds. A learner is waiting for the response.
LMS_ENROLLMENT_TIMEOUT = (3.05, 5)

# Enrollment modes that can take proctored exams, including practice and onboarding exams.
# Keep in sync with is_enrollment_valid_for_proctoring in the LMS.
PROCTORING_ELIGIBLE_MODES = frozenset({
    'verified',
    'masters',
    'professional',
    'executive-education',
})


def get_active_enrollment_mode(username, course_id):
    """
    Return the mode of the user's active enrollment in a course, or None if there is no active enrollment.

    Raises ExamEnrollmentUnavailable if the LMS does not give an answer.
    """
    path = LMS_ENROLLMENT_API_TPL.format(quote(f'{username},{course_id}', safe=''))
    try:
        client = get_client(settings.LMS_ROOT_URL)
        response = make_request('GET', urljoin(settings.LMS_ROOT_URL, path), client, timeout=LMS_ENROLLMENT_TIMEOUT)
        # the LMS returns a 200 with an empty body if the user has never been enrolled in the course
        enrollment = response.json() if response.content else None
        if not enrollment or not enrollment['is_active']:
            return None
        return enrollment['mode']
    except (RequestException, KeyError, TypeError, ValueError) as exc:
        log.exception('Failed to get enrollment from the LMS for course_id=%s', course_id)
        raise ExamEnrollmentUnavailable('Unable to verify course enrollment. Please try again.') from exc


def check_exam_enrollment(user, exam, check_mode=True):
    """
    Raise ExamEnrollmentRequired if the user's enrollment does not allow access to the exam.

    Course staff do not need an enrollment. Learners need an active enrollment in the course and, for
    proctored exams, an enrollment mode that is eligible for proctoring.

    Parameters:
        * user: the user requesting access
        * exam: the Exam object
        * check_mode: if False, any active enrollment is enough
    """
    if user.has_course_staff_permission(exam.course_id):
        return

    mode = get_active_enrollment_mode(user.username, exam.course_id)
    if mode is None:
        raise ExamEnrollmentRequired(
            f'user_id={user.id} does not have an active enrollment in course_id={exam.course_id}.'
        )

    exam_type = get_exam_type(exam.exam_type)
    if check_mode and exam_type.is_proctored and mode not in PROCTORING_ELIGIBLE_MODES:
        raise ExamEnrollmentRequired(
            f'user_id={user.id} is not enrolled in a mode that is eligible for proctored exams '
            f'in course_id={exam.course_id}.'
        )
