from django.urls import path

from apps.testclient.views import (
    authorize_link_v3,
    callback,
    restart,
    test_coverage_v3,
    test_digital_insurance_card_v3,
    test_eob_v3,
    test_links,
    test_metadata_v3,
    test_openid_config_v3,
    test_patient_v3,
    test_userinfo_v3,
)

urlpatterns_unversioned = [
    path('callback', callback, name='testclient-callback'),
    path('restart', restart, name='testclient-restart'),
    path('', test_links, name='test_links'),
]

urlpatterns_v3 = [
    path('authorize-link-v3', authorize_link_v3, name='authorize_link_v3'),
    path('CoverageV3', test_coverage_v3, name='test_coverage_v3'),
    path('ExplanationOfBenefitV3', test_eob_v3, name='test_eob_v3'),
    path('metadataV3', test_metadata_v3, name='test_metadata_v3'),
    path('openidConfigV3', test_openid_config_v3, name='test_openid_config_v3'),
    path('PatientV3', test_patient_v3, name='test_patient_v3'),
    path('userinfoV3', test_userinfo_v3, name='test_userinfo_v3'),
    path('GenerateInsuranceCardV3', test_digital_insurance_card_v3, name='test_digital_insurance_card_v3'),
]

urlpatterns = urlpatterns_unversioned + urlpatterns_v3
