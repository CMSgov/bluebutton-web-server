from datetime import datetime, timezone

from dateutil.relativedelta import relativedelta
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import models
from django.db.models import Count, Min, Q
from django.utils import timezone as django_timezone
from oauth2_provider.models import get_access_token_model
from oauth2_provider.settings import oauth2_settings

from apps.constants import USER_TYPE_BENEFICIARY


class DataAccessGrant(models.Model):
    beneficiary = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, editable=False)
    application = models.ForeignKey(oauth2_settings.APPLICATION_MODEL, on_delete=models.CASCADE, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    expiration_date = models.DateTimeField(null=True, blank=True, verbose_name='Expiration Date')
    proxy = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, editable=False, null=True, related_name='proxy'
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['beneficiary', 'application', 'proxy'],
                name='beneficiary_application_proxy_unique',
                nulls_distinct=False,
            )
        ]
        indexes = [
            models.Index(fields=['beneficiary', 'application']),
            models.Index(fields=['beneficiary']),
            models.Index(fields=['application']),
            models.Index(fields=['proxy']),
        ]

    @property
    def user(self):
        return self.beneficiary

    def update_expiration_date(self):
        # For THIRTEEN_MONTH type update expiration_date
        if self.application and self.application.data_access_type == 'THIRTEEN_MONTH':
            self.expiration_date = datetime.now(timezone.utc) + relativedelta(months=+13)
            self.save()

    def update_expiration_date_one_hour(self) -> None:
        self.expiration_date = datetime.now(timezone.utc) + relativedelta(hours=+1)
        self.save()

    def update_90_day_rolling_window(self) -> None:
        """Update the expiration_date to a new 90-day rolling window."""
        self.expiration_date = datetime.now(timezone.utc) + relativedelta(days=+90)
        self.save()

    def cap_expiration_date(self, limit: datetime | None) -> None:
        """Ensure the grant does not outlast limit (e.g. a SMART Permission Ticket's continuation.refresh_until).
        A limit of None leaves the expiration_date unchanged."""
        if limit is not None and (self.expiration_date is None or self.expiration_date > limit):
            self.expiration_date = limit
            self.save()

    def has_expired(self):
        if self.application.data_access_type == 'THIRTEEN_MONTH':
            if self.expiration_date:
                if self.expiration_date < datetime.now(timezone.utc):
                    return True

        return False


class ArchivedDataAccessGrant(models.Model):
    beneficiary = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        db_constraint=False,
        editable=False,
        null=True,
    )
    application = models.ForeignKey(
        oauth2_settings.APPLICATION_MODEL,
        on_delete=models.CASCADE,
        db_constraint=False,
        editable=False,
        null=True,
    )
    created_at = models.DateTimeField()
    archived_at = models.DateTimeField(auto_now_add=True)
    expiration_date = models.DateTimeField(null=True, blank=True, verbose_name='Expiration Date')

    proxy = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        editable=False,
        db_constraint=False,
        null=True,
        related_name='archived_proxy',
    )

    class Meta:
        indexes = [
            models.Index(fields=['beneficiary']),
            models.Index(fields=['application']),
            models.Index(fields=['proxy']),
        ]

    @property
    def user(self):
        return self.beneficiary


def update_grants(*args, **kwargs):
    AccessToken = get_access_token_model()
    # inefficient version
    tokens = AccessToken.objects.all()
    for token in tokens:
        if token.is_valid():
            DataAccessGrant.objects.get_or_create(
                beneficiary=token.user,
                application=token.application,
            )


def create_or_update_data_access_grant_client_credential_flow(user, application) -> DataAccessGrant:
    """Create or update a data access grant specifically for the client_credential auth flow (CMS Aligned Networks project)

    Return the data_access_grant for use in post function of TokenView
    """
    data_access_grant, _ = DataAccessGrant.objects.get_or_create(
        beneficiary=user,
        application=application,
    )
    data_access_grant.update_90_day_rolling_window()
    return data_access_grant


def create_or_update_data_access_grant_smart_ticket_flow(
    user, application, refresh_until: datetime | None
) -> DataAccessGrant:
    """Create or update a data access grant for the SMART Permission Ticket (token exchange) flow.

    Uses the same 90-day rolling window as the client_credentials flow, capped at the ticket's
    continuation.refresh_until so the grant never outlasts the access the patient authorized.
    A refresh_until of None (no continuation end) leaves the 90-day window as the limit.
    """
    data_access_grant = create_or_update_data_access_grant_client_credential_flow(user, application)
    data_access_grant.cap_expiration_date(refresh_until)
    return data_access_grant


def check_grants():
    AccessToken = get_access_token_model()
    token_count = (
        AccessToken.objects.filter(
            expires__gt=django_timezone.now(),
        )
        .values('user', 'application')
        .distinct()
        .count()
    )
    grant_count = DataAccessGrant.objects.all().count()
    return {
        'unique_tokens': token_count,
        'grants': grant_count,
    }


def get_grant_bene_counts(application=None):
    """
    Get the grant counts for real/synth benes

    If application != None, the counts are for a specific application.
    """
    # Init counts dict
    counts_returned = {}

    # Grant real/synth bene counts (includes granted to multiple apps)
    start_time = datetime.utcnow().timestamp()

    # Setup base queryset
    grant_queryset = DataAccessGrant.objects

    if application:
        grant_queryset = grant_queryset.filter(application=application)

    # Get total table count
    counts_returned['total'] = grant_queryset.count()

    # BB2-4166-TODO: add the OR for v3 / Also remove clause excluding "" fhir_ids
    real_grant_queryset = grant_queryset.filter(
        ~Q(beneficiary__crosswalk__fhir_id_v2__startswith='-')
        & ~Q(beneficiary__crosswalk__fhir_id_v2='')
        & Q(beneficiary__crosswalk__fhir_id_v2__isnull=False)
    ).values('beneficiary')

    # BB2-4166-TODO: add the OR for v3
    synthetic_grant_queryset = grant_queryset.filter(
        Q(beneficiary__crosswalk__fhir_id_v2__startswith='-')
        & ~Q(beneficiary__crosswalk__fhir_id_v2='')
        & Q(beneficiary__crosswalk__fhir_id_v2__isnull=False)
    ).values('beneficiary')

    counts_returned['real'] = real_grant_queryset.count()
    counts_returned['synthetic'] = synthetic_grant_queryset.count()
    counts_returned['elapsed'] = round(datetime.utcnow().timestamp() - start_time, 3)

    # Grant real/synth bene distinct counts (excludes granted to multiple apps)
    if application is None:
        start_time = datetime.utcnow().timestamp()

        counts_returned['real_deduped'] = real_grant_queryset.distinct().count()
        counts_returned['synthetic_deduped'] = synthetic_grant_queryset.distinct().count()
        counts_returned['deduped_elapsed'] = round(datetime.utcnow().timestamp() - start_time, 3)

    # Archived grant real/synth bene distinct counts (excludes granted to multiple apps and multiple archived records)
    start_time = datetime.utcnow().timestamp()

    # Setup base queryset
    archived_queryset = ArchivedDataAccessGrant.objects

    if application:
        archived_queryset = archived_queryset.filter(application=application)

    # Get total table count
    counts_returned['archived_total'] = archived_queryset.count()

    # BB2-4166-TODO: add the OR for v3
    real_archived_queryset = archived_queryset.filter(
        ~Q(beneficiary__crosswalk__fhir_id_v2__startswith='-')
        & ~Q(beneficiary__crosswalk__fhir_id_v2='')
        & Q(beneficiary__crosswalk__fhir_id_v2__isnull=False)
    ).values('beneficiary')

    # BB2-4166-TODO: add the OR for v3
    synthetic_archived_queryset = archived_queryset.filter(
        Q(beneficiary__crosswalk__fhir_id_v2__startswith='-')
        & ~Q(beneficiary__crosswalk__fhir_id_v2='')
        & Q(beneficiary__crosswalk__fhir_id_v2__isnull=False)
    ).values('beneficiary')

    counts_returned['archived_real_deduped'] = real_archived_queryset.distinct().count()
    counts_returned['archived_synthetic_deduped'] = synthetic_archived_queryset.distinct().count()
    counts_returned['archived_deduped_elapsed'] = round(datetime.utcnow().timestamp() - start_time, 3)

    # Both Grant and Archived grant (UNION) real/synth bene distinct counts
    start_time = datetime.utcnow().timestamp()

    real_union_queryset = real_grant_queryset.union(real_archived_queryset)
    synthetic_union_queryset = synthetic_grant_queryset.union(synthetic_archived_queryset)

    # Django 3.2.13 upgrade: seems need to re-write the query to work around?
    # django.db.utils.NotSupportedError: Calling QuerySet.distinct() after union() is not supported
    # and below is the quote from Django doc:
    #
    # union()
    # union(*other_qs, all=False)
    # Uses SQL UNION operator to combine the results of two or more QuerySets. For example:
    #
    # >>> qs1.union(qs2, qs3)
    # The UNION operator selects only distinct values by default. To allow duplicate values, use the all=True argument.

    # counts_returned[
    #     "grant_and_archived_real_deduped"
    # ] = real_union_queryset.distinct().count()
    counts_returned['grant_and_archived_real_deduped'] = real_union_queryset.count()
    counts_returned['grant_and_archived_synthetic_deduped'] = synthetic_union_queryset.count()
    counts_returned['grant_and_archived_deduped_elapsed'] = round(datetime.utcnow().timestamp() - start_time, 3)

    return counts_returned


def get_beneficiary_counts():
    """
    Get AccessToken, DataAccessGrant
    and ArchivedDataAccessGrant counts for beneficiary type users.
    """
    User = get_user_model()

    # Init counts dict
    counts_returned = {}

    start_time = datetime.utcnow().timestamp()

    # BB2-4166-TODO: add and OR for fhir_id_v3
    queryset = (
        User.objects.select_related()
        .filter(userprofile__user_type=USER_TYPE_BENEFICIARY)
        .annotate(
            fhir_id_v2=Min('crosswalk__fhir_id_v2'),
            grant_count=Count('dataaccessgrant__application', distinct=True),
            grant_archived_count=Count('archiveddataaccessgrant__application', distinct=True),
        )
        .all()
    )

    # Count should be equal to Crosswalk
    counts_returned['total'] = queryset.count()

    # Setup base Real queryset
    # BB2-4166-TODO add the OR for v3
    real_queryset = queryset.filter(~Q(fhir_id_v2__startswith='-') & ~Q(fhir_id_v2=''))

    # Setup base synthetic queryset
    # BB2-4166-TODO: you know why you're here
    synthetic_queryset = queryset.filter(Q(fhir_id_v2__startswith='-') & ~Q(fhir_id_v2=''))

    # Real/synth counts. This should match counts using the Crosswalk table directly.
    counts_returned['real'] = real_queryset.count()
    counts_returned['synthetic'] = synthetic_queryset.count()

    """
    Grant related count section
    """
    # Count only if in grant
    counts_returned['total_grant'] = queryset.filter(Q(grant_count__gt=0)).count()
    counts_returned['real_grant'] = real_queryset.filter(Q(grant_count__gt=0)).count()
    counts_returned['synthetic_grant'] = synthetic_queryset.filter(Q(grant_count__gt=0)).count()

    # Count only if in grant archived
    counts_returned['total_grant_archived'] = queryset.filter(Q(grant_archived_count__gt=0)).count()
    counts_returned['real_grant_archived'] = real_queryset.filter(Q(grant_archived_count__gt=0)).count()
    counts_returned['synthetic_grant_archived'] = synthetic_queryset.filter(Q(grant_archived_count__gt=0)).count()

    # Count only if in grant OR archived
    counts_returned['total_grant_or_archived'] = queryset.filter(
        Q(grant_count__gt=0) | Q(grant_archived_count__gt=0)
    ).count()
    counts_returned['real_grant_or_archived'] = real_queryset.filter(
        Q(grant_count__gt=0) | Q(grant_archived_count__gt=0)
    ).count()
    counts_returned['synthetic_grant_or_archived'] = synthetic_queryset.filter(
        Q(grant_count__gt=0) | Q(grant_archived_count__gt=0)
    ).count()

    # Count only if in grant AND archived
    counts_returned['total_grant_and_archived'] = queryset.filter(
        Q(grant_count__gt=0) & Q(grant_archived_count__gt=0)
    ).count()
    counts_returned['real_grant_and_archived'] = real_queryset.filter(
        Q(grant_count__gt=0) & Q(grant_archived_count__gt=0)
    ).count()
    counts_returned['synthetic_grant_and_archived'] = synthetic_queryset.filter(
        Q(grant_count__gt=0) & Q(grant_archived_count__gt=0)
    ).count()

    # Count only if in grant NOT archived
    counts_returned['total_grant_not_archived'] = queryset.filter(
        Q(grant_count__gt=0) & ~Q(grant_archived_count__gt=0)
    ).count()
    counts_returned['real_grant_not_archived'] = real_queryset.filter(
        Q(grant_count__gt=0) & ~Q(grant_archived_count__gt=0)
    ).count()
    counts_returned['synthetic_grant_not_archived'] = synthetic_queryset.filter(
        Q(grant_count__gt=0) & ~Q(grant_archived_count__gt=0)
    ).count()

    # Count only if in archived NOT grant
    counts_returned['total_archived_not_grant'] = queryset.filter(
        ~Q(grant_count__gt=0) & Q(grant_archived_count__gt=0)
    ).count()
    counts_returned['real_archived_not_grant'] = real_queryset.filter(
        ~Q(grant_count__gt=0) & Q(grant_archived_count__gt=0)
    ).count()
    counts_returned['synthetic_archived_not_grant'] = synthetic_queryset.filter(
        ~Q(grant_count__gt=0) & Q(grant_archived_count__gt=0)
    ).count()

    """
    Bene grants to applications break down count section
    """
    counts_returned['real_grant_to_apps_eq_1'] = real_queryset.filter(Q(grant_count=1)).count()
    counts_returned['synthetic_grant_to_apps_eq_1'] = synthetic_queryset.filter(Q(grant_count=1)).count()

    counts_returned['real_grant_to_apps_eq_2'] = real_queryset.filter(Q(grant_count=2)).count()
    counts_returned['synthetic_grant_to_apps_eq_2'] = synthetic_queryset.filter(Q(grant_count=2)).count()

    counts_returned['real_grant_to_apps_eq_3'] = real_queryset.filter(Q(grant_count=3)).count()
    counts_returned['synthetic_grant_to_apps_eq_3'] = synthetic_queryset.filter(Q(grant_count=3)).count()

    counts_returned['real_grant_to_apps_eq_4thru5'] = real_queryset.filter(
        Q(grant_count__gte=4) & Q(grant_count__lte=5)
    ).count()
    counts_returned['synthetic_grant_to_apps_eq_4thru5'] = synthetic_queryset.filter(
        Q(grant_count__gte=4) & Q(grant_count__lte=5)
    ).count()

    counts_returned['real_grant_to_apps_eq_6thru8'] = real_queryset.filter(
        Q(grant_count__gte=6) & Q(grant_count__lte=8)
    ).count()
    counts_returned['synthetic_grant_to_apps_eq_6thru8'] = synthetic_queryset.filter(
        Q(grant_count__gte=6) & Q(grant_count__lte=8)
    ).count()

    counts_returned['real_grant_to_apps_eq_9thru13'] = real_queryset.filter(
        Q(grant_count__gte=9) & Q(grant_count__lte=13)
    ).count()
    counts_returned['synthetic_grant_to_apps_eq_9thru13'] = synthetic_queryset.filter(
        Q(grant_count__gte=9) & Q(grant_count__lte=13)
    ).count()

    counts_returned['real_grant_to_apps_gt_13'] = real_queryset.filter(Q(grant_count__gt=13)).count()
    counts_returned['synthetic_grant_to_apps_gt_13'] = synthetic_queryset.filter(Q(grant_count__gt=13)).count()

    """
    Bene archived grants to applications break down count section
    """
    counts_returned['real_grant_archived_to_apps_eq_1'] = real_queryset.filter(Q(grant_archived_count=1)).count()
    counts_returned['synthetic_grant_archived_to_apps_eq_1'] = synthetic_queryset.filter(
        Q(grant_archived_count=1)
    ).count()

    counts_returned['real_grant_archived_to_apps_eq_2'] = real_queryset.filter(Q(grant_archived_count=2)).count()
    counts_returned['synthetic_grant_archived_to_apps_eq_2'] = synthetic_queryset.filter(
        Q(grant_archived_count=2)
    ).count()

    counts_returned['real_grant_archived_to_apps_eq_3'] = real_queryset.filter(Q(grant_archived_count=3)).count()
    counts_returned['synthetic_grant_archived_to_apps_eq_3'] = synthetic_queryset.filter(
        Q(grant_archived_count=3)
    ).count()

    counts_returned['real_grant_archived_to_apps_eq_4thru5'] = real_queryset.filter(
        Q(grant_archived_count__gte=4) & Q(grant_archived_count__lte=5)
    ).count()
    counts_returned['synthetic_grant_archived_to_apps_eq_4thru5'] = synthetic_queryset.filter(
        Q(grant_archived_count__gte=4) & Q(grant_archived_count__lte=5)
    ).count()

    counts_returned['real_grant_archived_to_apps_eq_6thru8'] = real_queryset.filter(
        Q(grant_archived_count__gte=6) & Q(grant_archived_count__lte=8)
    ).count()
    counts_returned['synthetic_grant_archived_to_apps_eq_6thru8'] = synthetic_queryset.filter(
        Q(grant_archived_count__gte=6) & Q(grant_archived_count__lte=8)
    ).count()

    counts_returned['real_grant_archived_to_apps_eq_9thru13'] = real_queryset.filter(
        Q(grant_archived_count__gte=9) & Q(grant_archived_count__lte=13)
    ).count()
    counts_returned['synthetic_grant_archived_to_apps_eq_9thru13'] = synthetic_queryset.filter(
        Q(grant_archived_count__gte=9) & Q(grant_archived_count__lte=13)
    ).count()

    counts_returned['real_grant_archived_to_apps_gt_13'] = real_queryset.filter(Q(grant_archived_count__gt=13)).count()
    counts_returned['synthetic_grant_archived_to_apps_gt_13'] = synthetic_queryset.filter(
        Q(grant_archived_count__gt=13)
    ).count()

    counts_returned['elapsed'] = round(datetime.utcnow().timestamp() - start_time, 3)

    return counts_returned


def get_beneficiary_grant_app_pair_counts():
    """
    Get DataAccessGrant and ArchivedDataAccessGrant counts
    for beneficiary<->application pairs.
    """

    # Init counts dict
    counts_returned = {}

    # Grant real/synth bene counts (includes granted to multiple apps)
    start_time = datetime.utcnow().timestamp()

    # Setup base queryset
    grant_queryset = DataAccessGrant.objects.values('beneficiary', 'application')

    # BB2-4166-TODO: currently only checking for v2
    real_grant_queryset = grant_queryset.filter(
        ~Q(beneficiary__crosswalk__fhir_id_v2__startswith='-')
        & ~Q(beneficiary__crosswalk__fhir_id_v2='')
        & Q(beneficiary__crosswalk__fhir_id_v2__isnull=False)
    ).values('beneficiary', 'application')

    # BB2-4166-TODO: currently only checking for v2
    synthetic_grant_queryset = grant_queryset.filter(
        Q(beneficiary__crosswalk__fhir_id_v2__startswith='-')
        & ~Q(beneficiary__crosswalk__fhir_id_v2='')
        & Q(beneficiary__crosswalk__fhir_id_v2__isnull=False)
    ).values('beneficiary', 'application')

    counts_returned['grant_total'] = grant_queryset.count()
    counts_returned['real_grant'] = real_grant_queryset.count()
    counts_returned['synthetic_grant'] = synthetic_grant_queryset.count()

    # Setup base queryset
    grant_archived_queryset = ArchivedDataAccessGrant.objects.values('beneficiary', 'application')

    # BB2-4166-TODO: this only checks v2! it should be |or| on v3 as well
    real_grant_archived_queryset = grant_archived_queryset.filter(
        ~Q(beneficiary__crosswalk__fhir_id_v2__startswith='-')
        & ~Q(beneficiary__crosswalk__fhir_id_v2='')
        & Q(beneficiary__crosswalk__fhir_id_v2__isnull=False)
    ).values('beneficiary', 'application')

    # BB2-4166-TODO: this only checks v2! it should be |or| on v3 as well
    synthetic_grant_archived_queryset = grant_archived_queryset.filter(
        Q(beneficiary__crosswalk__fhir_id_v2__startswith='-')
        & ~Q(beneficiary__crosswalk__fhir_id_v2='')
        & Q(beneficiary__crosswalk__fhir_id_v2__isnull=False)
    ).values('beneficiary', 'application')

    # Get total table count
    counts_returned['grant_archived_total'] = grant_archived_queryset.count()
    counts_returned['real_grant_archived'] = real_grant_archived_queryset.count()
    counts_returned['synthetic_grant_archived'] = synthetic_grant_archived_queryset.count()

    """
    Bene<->App pair differences
    """
    # Pairs in Grant but not in ArchivedGrant.
    counts_returned['grant_vs_archived_difference_total'] = grant_queryset.difference(grant_archived_queryset).count()
    counts_returned['real_grant_vs_archived_difference_total'] = real_grant_queryset.difference(
        real_grant_archived_queryset
    ).count()
    counts_returned['synthetic_grant_vs_archived_difference_total'] = synthetic_grant_queryset.difference(
        synthetic_grant_archived_queryset
    ).count()

    # Pairs in ArchivedGrant but not in Grant.
    counts_returned['archived_vs_grant_difference_total'] = grant_archived_queryset.difference(grant_queryset).count()
    counts_returned['real_archived_vs_grant_difference_total'] = real_grant_archived_queryset.difference(
        real_grant_queryset
    ).count()
    counts_returned['synthetic_archived_vs_grant_difference_total'] = synthetic_grant_archived_queryset.difference(
        synthetic_grant_queryset
    ).count()

    counts_returned['elapsed'] = round(datetime.utcnow().timestamp() - start_time, 3)

    return counts_returned
