from __future__ import annotations

import secrets
from collections.abc import Mapping

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.base_user import AbstractBaseUser
from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.db import transaction
from django.http import JsonResponse
from rest_framework import status, views
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.views import TokenRefreshView

from apps.audit.models import AuditAction, AuditResourceType, AuditStatus
from apps.audit.services import record_audit_event

from .models import PasswordResetToken
from .serializers import CurrentUserSerializer, LoginSerializer, RegisterSerializer


# --- THROTTLED REFRESH VIEW ---
class ThrottledTokenRefreshView(TokenRefreshView):
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "anon_token_refresh"


class RegisterView(APIView):
    queryset = get_user_model().objects.all()
    permission_classes = [AllowAny]
    serializer_class = RegisterSerializer
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "anon_register"

    def post(self, request):
        serializer = self.serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)
        with transaction.atomic():
            saved = serializer.save()
            if not isinstance(saved, User):
                raise TypeError("Registration did not create a user.")
            user = saved
            record_audit_event(
                actor=user,
                action=AuditAction.REGISTRATION,
                resource_type=AuditResourceType.USER,
                resource_id=user.pk,
                status=AuditStatus.SUCCESS,
                request=request,
                metadata={"username": user.username},
            )
        return JsonResponse(
            {
                "success": True,
                "message": "Account created",
                "data": {
                    "username": user.username,
                    "email": user.email,
                },
            },
            status=status.HTTP_201_CREATED,
        )


class LoginView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "anon_login"

    def post(self, request):
        serializer = LoginSerializer(data=request.data)
        try:
            serializer.is_valid(raise_exception=True)
        except DRFValidationError:
            record_audit_event(
                actor=None,
                action=AuditAction.LOGIN_FAILED,
                resource_type=AuditResourceType.USER,
                status=AuditStatus.FAILURE,
                request=request,
                metadata={"reason": "authentication_failed"},
            )
            raise
        validated_data = serializer.validated_data
        candidate = validated_data.get("user") if isinstance(validated_data, Mapping) else None
        if not isinstance(candidate, AbstractBaseUser):
            raise DRFValidationError("Invalid username/email or password configuration.")
        user = candidate

        refresh = RefreshToken.for_user(user)
        record_audit_event(
            actor=user,
            action=AuditAction.LOGIN_SUCCESS,
            resource_type=AuditResourceType.USER,
            resource_id=user.pk,
            status=AuditStatus.SUCCESS,
            request=request,
            metadata={"username": user.get_username()},
        )
        return JsonResponse(
            {
                "success": True,
                "message": "Login successful",
                "data": {
                    "access": str(refresh.access_token),
                    "refresh": str(refresh),
                },
                "errors": None,
            },
            status=status.HTTP_200_OK,
        )


class LogoutView(views.APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        try:
            refresh_token = request.data.get("refresh")
            token = RefreshToken(refresh_token)
            token.blacklist()  # Explicit blacklisting requirement
        except Exception:
            record_audit_event(
                actor=request.user,
                action=AuditAction.LOGOUT,
                resource_type=AuditResourceType.USER,
                resource_id=request.user.pk,
                status=AuditStatus.FAILURE,
                request=request,
                metadata={"reason": "invalid_or_blacklisted_token"},
            )
            return JsonResponse(
                {"detail": "Invalid or already blacklisted token."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        record_audit_event(
            actor=request.user,
            action=AuditAction.LOGOUT,
            resource_type=AuditResourceType.USER,
            resource_id=request.user.pk,
            status=AuditStatus.SUCCESS,
            request=request,
        )
        return JsonResponse(
            {"detail": "Successfully logged out."}, status=status.HTTP_205_RESET_CONTENT
        )


class CurrentUserView(views.APIView):
    queryset = get_user_model().objects.all()
    permission_classes = [IsAuthenticated]
    serializer_class = CurrentUserSerializer
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "user_profile"

    def get(self, request):
        serializer = self.serializer_class(request.user)
        return JsonResponse(
            {
                "success": True,
                "message": "Current user profile",
                "data": serializer.data,
                "errors": None,
            },
            status=status.HTTP_200_OK,
        )


class PasswordResetRequestView(views.APIView):
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "anon_password_reset"

    def post(self, request):
        email = request.data.get("email", "").strip()
        user = get_user_model().objects.filter(email__iexact=email).first()

        # Always execute code flow securely to prevent execution timing attacks
        raw_token = secrets.token_urlsafe(32)
        token_hash = PasswordResetToken.hash_token(raw_token)

        if user:
            # Revoke existing unused reset tokens for safety
            PasswordResetToken.objects.filter(user=user, is_used=False).update(is_used=True)

            # Store only the token hash
            PasswordResetToken.objects.create(user=user, token_hash=token_hash)

            # Fire email pipeline asynchronously or via standard SMTP
            reset_link = f"{settings.FRONTEND_RESET_URL}?token={raw_token}"
            try:
                send_mail(
                    subject="Password Reset Request",
                    message=f"Click the link below to securely reset your credentials:\n{reset_link}",
                    from_email=settings.DEFAULT_FROM_EMAIL,
                    recipient_list=[email],
                    fail_silently=False,
                )
            except Exception:
                record_audit_event(
                    actor=user,
                    action=AuditAction.PASSWORD_RESET_REQUESTED,
                    resource_type=AuditResourceType.USER,
                    resource_id=user.pk,
                    status=AuditStatus.FAILURE,
                    request=request,
                    metadata={"reason": "email_delivery_failed"},
                )
                raise
            record_audit_event(
                actor=user,
                action=AuditAction.PASSWORD_RESET_REQUESTED,
                resource_type=AuditResourceType.USER,
                resource_id=user.pk,
                status=AuditStatus.SUCCESS,
                request=request,
            )
        else:
            record_audit_event(
                actor=None,
                action=AuditAction.PASSWORD_RESET_REQUESTED,
                resource_type=AuditResourceType.USER,
                status=AuditStatus.SUCCESS,
                request=request,
                metadata={"account_matched": False},
            )

        # Generic JsonResponse prevents Account Enumeration
        return JsonResponse(
            {
                "success": True,
                "message": "If the email profile matches our records, a secure recovery tracking link has been issued.",
                "data": None,
                "errors": None,
            },
            status=status.HTTP_200_OK,
        )


def _password_reset_rejection(
    token: object,
    new_password: object,
    password_confirm: object,
) -> JsonResponse | None:
    if not token or not new_password:
        return JsonResponse(
            {"success": False, "message": "Missing execution payload data parameters."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if new_password != password_confirm:
        return JsonResponse(
            {"success": False, "message": "Password confirmations do not match."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    return None


def _password_policy_rejection(new_password: object) -> JsonResponse | None:
    if not isinstance(new_password, str):
        return JsonResponse(
            {"success": False, "message": "Missing execution payload data parameters."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    try:
        validate_password(new_password)
    except ValidationError as exc:
        return JsonResponse(
            {"success": False, "message": list(exc.messages)},
            status=status.HTTP_400_BAD_REQUEST,
        )
    return None


def _password_reset_record_rejection(
    reset_record: PasswordResetToken | None,
    new_password: object,
) -> JsonResponse | None:
    if reset_record is None or reset_record.is_expired:
        return JsonResponse(
            {
                "success": False,
                "message": "Invalid, consumed, or expired signature token mapping.",
            },
            status=status.HTTP_400_BAD_REQUEST,
        )
    return _password_policy_rejection(new_password)


class PasswordResetConfirmView(views.APIView):
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "anon_password_reset_confirm"

    def post(self, request):
        token = request.data.get("token")
        new_password = request.data.get("password")
        password_confirm = request.data.get("password_confirm")
        rejected = _password_reset_rejection(token, new_password, password_confirm)
        if rejected is not None:
            return rejected

        target_hash = PasswordResetToken.hash_token(token)
        reset_record = PasswordResetToken.objects.filter(
            token_hash=target_hash, is_used=False
        ).first()

        rejected = _password_reset_record_rejection(reset_record, new_password)
        if reset_record is None or rejected is not None:
            return (
                rejected
                if rejected is not None
                else JsonResponse(
                    {
                        "success": False,
                        "message": "Invalid, consumed, or expired signature token mapping.",
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
            )

        # Execute updates safely
        with transaction.atomic():
            user = reset_record.user
            user.set_password(new_password)
            user.save()

            reset_record.is_used = True
            reset_record.save()

            # INVALIDATION POLICY: Force terminate all active outstanding sessions / JWT instances for user
            tokens = OutstandingToken.objects.filter(user=user)
            revoked_count = 0
            for t in tokens:
                _, created = BlacklistedToken.objects.get_or_create(token=t)
                revoked_count += int(created)

            record_audit_event(
                actor=user,
                action=AuditAction.PASSWORD_RESET_COMPLETED,
                resource_type=AuditResourceType.USER,
                resource_id=user.pk,
                status=AuditStatus.SUCCESS,
                request=request,
                metadata={"revoked_token_count": revoked_count},
            )

        return JsonResponse(
            {
                "success": True,
                "message": "Credentials updated successfully. Active tokens invalidated.",
            },
            status=status.HTTP_200_OK,
        )
