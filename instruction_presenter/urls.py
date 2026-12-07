from django.urls import path, register_converter

from instruction_presenter import views


class SignedIntConverter:
    """Integers including a leading minus, so a negative subject id can be rejected."""

    regex = r'-?\d+'

    def to_python(self, value):
        return int(value)

    def to_url(self, value):
        return str(value)


register_converter(SignedIntConverter, 'signed_int')

app_name = 'instruction_presenter'

urlpatterns = [
    path(
        'instructions/staff/',
        views.staff_index,
        name='staff_index',
    ),
    path(
        'demo/staff/',
        views.demo_staff,
        name='demo_staff',
    ),
    path(
        'demo/subject/',
        views.demo_subject,
        name='demo_subject',
    ),
    path(
        'demo/dutch-sealed-first/staff/',
        views.demo_dutch_sealed_first_staff,
        name='demo_dutch_sealed_staff',
    ),
    path(
        'demo/dutch-sealed-first/subject/',
        views.demo_dutch_sealed_first_subject,
        name='demo_dutch_sealed_subject',
    ),
    path(
        'instructions/<uuid:session_id>/staff/status/',
        views.staff_status,
        name='staff_status',
    ),
    path(
        'instructions/<uuid:session_id>/staff/',
        views.staff_home,
        name='staff_home',
    ),
    path(
        'instructions/<uuid:session_id>/subject/',
        views.subject_join,
        name='subject_join',
    ),
    path(
        'instructions/<uuid:session_id>/subject/id/<signed_int:subject_id>/',
        views.subject_by_id,
        name='subject_by_id_path',
    ),
    path(
        'instructions/<uuid:session_id>/subject/<signed_int:subject_id>/',
        views.subject_by_id,
        name='subject_by_id',
    ),
    path(
        'instructions/<uuid:session_id>/subject/<uuid:player_key>/',
        views.subject_home,
        name='subject_home',
    ),
]
