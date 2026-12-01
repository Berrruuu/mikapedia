from rest_framework import viewsets, permissions, status
from rest_framework.decorators import action
from django.db.models import Q
from django.utils import timezone
from .models import ComplianceRecord, SOPWarning
from .serializers import ComplianceRecordSerializer, SOPWarningSerializer
from common.api import StandardizedReadOnlyModelViewSet
from common.response import success_response, error_response
from .services import compliance_result_matches_assignment


class ComplianceViewSet(StandardizedReadOnlyModelViewSet):
    serializer_class = ComplianceRecordSerializer
    permission_classes = [permissions.IsAuthenticated]
    filterset_fields = ['status', 'signal', 'user']
    search_fields = ['status', 'user__email', 'signal__pair']
    ordering_fields = ['created_at', 'status']

    def get_queryset(self):
        user = self.request.user
        if user.role in ['owner', 'admin']:
            return ComplianceRecord.objects.select_related('user', 'signal').all()
        profile = getattr(user, 'trader_profile', None)
        if profile is None:
            return ComplianceRecord.objects.none()

        candidates = ComplianceRecord.objects.filter(
            user=user,
            signal__timeframe=profile.allowed_timeframe,
        ).select_related('signal', 'trade')
        visible_ids = [
            result.pk for result in candidates
            if compliance_result_matches_assignment(result, user)
        ]
        return ComplianceRecord.objects.filter(
            pk__in=visible_ids,
        ).select_related('user', 'signal', 'trade')


class SOPWarningViewSet(viewsets.ModelViewSet):
    serializer_class = SOPWarningSerializer
    permission_classes = [permissions.IsAuthenticated]
    http_method_names = ['get', 'patch', 'head', 'options']
    filterset_fields  = ['severity', 'acknowledged', 'violation_type']
    ordering_fields   = ['created_at', 'severity']
    pagination_class = None  # Disable pagination for warnings list

    def get_queryset(self):
        user = self.request.user
        if user.role in ['owner', 'admin']:
            return SOPWarning.objects.select_related('user', 'compliance_result').all()
        warnings = SOPWarning.objects.filter(user=user)
        profile = getattr(user, 'trader_profile', None)
        if profile is None:
            return warnings.filter(compliance_result__isnull=True)

        candidates = warnings.filter(
            compliance_result__signal__timeframe=profile.allowed_timeframe,
        ).select_related('compliance_result__signal', 'compliance_result__trade')
        visible_ids = [
            warning.pk for warning in candidates
            if warning.compliance_result_id
            and compliance_result_matches_assignment(warning.compliance_result, user)
        ]
        return warnings.filter(
            Q(compliance_result__isnull=True) | Q(pk__in=visible_ids),
        ).select_related('user', 'compliance_result', 'compliance_result__signal')

    def partial_update(self, request, *args, **kwargs):
        warning = self.get_object()
        # Only allow acknowledging own warnings (or owner/admin)
        if request.user.role not in ['owner', 'admin'] and warning.user != request.user:
            return error_response('Forbidden', status=status.HTTP_403_FORBIDDEN, code='forbidden')

        if request.data.get('acknowledged'):
            warning.acknowledged = True
            warning.acknowledged_at = timezone.now()
            warning.save(update_fields=['acknowledged', 'acknowledged_at'])

        return success_response(SOPWarningSerializer(warning).data)
