# Copyright 2025 Genesis Corporation
#
# All Rights Reserved.
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

import base64
import datetime
import enum
import hashlib
import logging
import re
import secrets
import typing as tp
import urllib.parse
import uuid as sys_uuid

from gcl_iam import algorithms
from gcl_iam import enforcers
from gcl_iam import exceptions as iam_e
from gcl_iam import tokens
from gcl_sdk.agents.universal.dm import models as ua_models
from gcl_sdk.events import clients as event_clients
import jwt
import pyotp
from restalchemy.common import contexts
from restalchemy.dm import filters as ra_filters
from restalchemy.dm import models
from restalchemy.dm import properties
from restalchemy.dm import relationships
from restalchemy.dm import types as ra_types
from restalchemy.dm import types_dynamic as ra_types_dynamic
from restalchemy.storage.sql import orm

from exordos_core.common import audit as audit_models
from exordos_core.common import constants as c
from exordos_core.common import utils as u
from exordos_core.events import payloads as event_payloads
from exordos_core.secret.dm import models as secret_models
from exordos_core.user_api.iam import constants as iam_c
from exordos_core.user_api.iam import exceptions as iam_exceptions
from exordos_core.user_api.iam.clients import keycloak
from exordos_core.user_api.iam.dm import types

LOG = logging.getLogger(__name__)


class KindModelSelectorType(ra_types_dynamic.KindModelSelectorType):
    def get_kind_types(self):
        return [self._kind_type_map[k] for k in self._kind_type_map]


class ModelWithSecret(models.Model, models.CustomPropertiesMixin):
    __custom_properties__ = {
        "secret": ra_types.String(min_length=5, max_length=128),
    }

    salt = properties.property(
        ra_types.String(min_length=24, max_length=24),
        required=False,
    )

    secret_hash = properties.property(
        ra_types.String(min_length=128, max_length=128),
        required=True,
    )

    def __init__(self, secret, salt=None, **kwargs):
        salt = salt or self._generate_salt()

        # Check if this is a service account and set password to empty
        user_type = kwargs.get("type", iam_c.UserType.USER.value)
        if user_type == iam_c.UserType.SERVICE.value:
            secret = ""

        super().__init__(
            secret_hash=self._generate_hash(
                secret=secret,
                secret_salt=salt,
                global_salt=self._global_salt,
            ),
            salt=salt,
            **kwargs,
        )

    def _generate_salt(self, length=18):
        return base64.b64encode(secrets.token_bytes(length)).decode("utf-8")

    @property
    def _global_salt(self):
        ctx = contexts.get_context()
        storage = ctx.context_storage
        return storage.get(iam_c.STORAGE_KEY_IAM_GLOBAL_SALT)

    @classmethod
    def _generate_hash(cls, secret, secret_salt, global_salt):

        raw_secret_salt = base64.b64decode(secret_salt)
        raw_global_salt = base64.b64decode(global_salt)

        hashed = hashlib.pbkdf2_hmac(
            "sha512",
            secret.encode("utf-8"),
            raw_secret_salt + raw_global_salt,
            251685,  # count of iterations
        )

        return hashed.hex()

    def check_secret(self, secret):
        return self.secret_hash == self._generate_hash(
            secret=secret,
            secret_salt=self.salt,
            global_salt=self._global_salt,
        )

    def validate_secret(self, secret):
        if not self.check_secret(secret):
            raise iam_e.CredentialsAreInvalidError()

    @property
    def secret(self):
        return "*******"

    @secret.setter
    def secret(self, value):
        # Prohibit password setting for service accounts.
        # Only User has a ``type`` field; IamClient and other
        # subclasses of ModelWithSecret do not.
        if getattr(self, "type", None) == iam_c.UserType.SERVICE.value:
            raise iam_exceptions.ServiceAccountPasswordChangeError()

        self.salt = self._generate_salt()
        self.secret_hash = self._generate_hash(
            secret=value,
            secret_salt=self.salt,
            global_salt=self._global_salt,
        )

    def change_secret_safe(self, old_secret, new_secret):
        self.validate_secret(old_secret)
        self.secret = new_secret
        self.save()


class ModelWithStatus(models.Model):
    STATUS = iam_c.Status

    status = properties.property(
        ra_types.Enum([s.value for s in iam_c.Status]),
        default=STATUS.NEW.value,
    )


class ModelWithAlwaysActiveStatus(models.Model):
    STATUS = iam_c.AlwaysActiveStatus

    status = properties.property(
        ra_types.Enum([s.value for s in iam_c.AlwaysActiveStatus]),
        default=STATUS.ACTIVE.value,
    )


class RolesInfo:
    def __init__(self, role_bindings):
        super().__init__()
        self._role_bindings = role_bindings

    def get_response_body(self):
        result = []
        for role_binding in self._role_bindings:
            role = role_binding.role.get_storable_snapshot()
            # "project_id" is the scope of the role itself, while "project"
            # is the project the role is granted in by this binding.
            role["project"] = (
                str(role_binding.project.uuid) if role_binding.project else None
            )
            result.append(role)
        return result


class PermissionsInfo:
    def __init__(self, permissions):
        super().__init__()
        self._permissions = permissions

    def get_response_body(self):
        return [permission.get_storable_snapshot() for permission in self._permissions]


class IdpResponseType(str, enum.Enum):
    CODE = "code"

    @classmethod
    def list_response_types(cls):
        return [cls.CODE.value]


class IdpCallbackBase(ra_types_dynamic.AbstractKindModel, models.SimpleViewMixin):
    def check(self, redirect_uri: str) -> bool:
        raise NotImplementedError()


class IdpCallbackUriKind(IdpCallbackBase):
    KIND = "callback_uri"

    callback = properties.property(
        ra_types.String(max_length=256),
        required=True,
    )

    def check(self, redirect_uri: str) -> bool:
        return self.callback == redirect_uri


class IdpCallbackUriListKind(IdpCallbackBase):
    KIND = "callback_uri_list"

    callbacks = properties.property(
        ra_types.TypedList(ra_types.String(max_length=256)),
        required=True,
        default=list,
    )

    def check(self, redirect_uri: str) -> bool:
        return redirect_uri in self.callbacks


class IdpCallbackRegexpKind(IdpCallbackBase):
    KIND = "callback_regexp"

    pattern = properties.property(
        ra_types.String(max_length=256),
        required=True,
    )

    def check(self, redirect_uri: str) -> bool:
        return re.fullmatch(self.pattern, redirect_uri) is not None


class AbstractUserSource(ra_types_dynamic.AbstractKindModel):
    def process_secret(self, user, secret):
        raise NotImplementedError()


class IamUserSource(AbstractUserSource):
    KIND = "IAM"

    def process_secret(self, user, secret):
        if not user.check_secret(secret):
            raise iam_e.CredentialsAreInvalidError()


class KeycloakUserSource(AbstractUserSource):
    KIND = "KEYCLOAK"

    endpoint = properties.property(
        ra_types.Url(),
        required=True,
    )
    realm = properties.property(
        ra_types.String(max_length=256),
        required=True,
    )
    client_id = properties.property(
        ra_types.String(max_length=256),
        required=True,
    )
    client_secret = properties.property(
        ra_types.String(max_length=512),
        required=True,
    )
    timeout = properties.property(
        ra_types.Integer(min_value=1, max_value=120),
        default=5,
    )

    def process_secret(self, user, secret):
        if user.check_secret(secret):
            return

        client = keycloak.KeycloakClient(
            endpoint=self.endpoint,
            timeout=self.timeout,
        )

        if not client.check_password(
            realm=self.realm,
            client_id=self.client_id,
            client_secret=self.client_secret,
            login=user.email,
            password=secret,
        ):
            raise iam_e.CredentialsAreInvalidError()

        user.secret = secret
        user.update()


class IamUserCustomProps(ra_types_dynamic.AbstractKindModel):
    KIND = "basic"

    role = properties.property(
        ra_types.String(min_length=0, max_length=255),
        default=None,
    )
    legal_entity = properties.property(
        ra_types.String(min_length=0, max_length=255),
        default=None,
    )
    employment_format = properties.property(
        ra_types.String(min_length=0, max_length=255),
        default=None,
    )
    hire_date = properties.property(
        ra_types.AllowNone(ra_types.UTCDateTimeZ()),
        default=None,
    )
    layoff_date = properties.property(
        ra_types.AllowNone(ra_types.UTCDateTimeZ()),
        default=None,
    )
    birth_date = properties.property(
        ra_types.AllowNone(ra_types.UTCDateTimeZ()),
        default=None,
    )
    other = properties.property(
        ra_types.Dict(),
        default=dict,
    )


class User(
    models.ModelWithUUID,
    models.ModelWithRequiredNameDesc,
    models.ModelWithTimestamp,
    ModelWithSecret,
    ModelWithAlwaysActiveStatus,
    ua_models.TargetResourceMixin,
    audit_models.AuditLogSQLStorableMixin,
):
    __tablename__ = "iam_users"

    __audit_excluded_fields__ = (
        audit_models.AuditLogSQLStorableMixin.__audit_excluded_fields__
        | {"pending_email", "email_change_code_hash", "email_change_requested_at"}
    )

    pending_email = properties.property(
        ra_types.AllowNone(types.Email(max_length=128)),
        default=None,
    )
    email_change_code_hash = properties.property(
        ra_types.AllowNone(ra_types.String(max_length=64)),
        default=None,
    )
    email_change_requested_at = properties.property(
        ra_types.AllowNone(ra_types.UTCDateTimeZ()),
        default=None,
    )

    name = properties.property(
        types.Username(min_length=1, max_length=128),
        required=True,
    )

    user_source = properties.property(
        KindModelSelectorType(
            ra_types_dynamic.KindModelType(IamUserSource),
            ra_types_dynamic.KindModelType(KeycloakUserSource),
        ),
        default=IamUserSource,
    )

    type = properties.property(
        ra_types.Enum([t.value for t in iam_c.UserType]),
        default=iam_c.UserType.USER.value,
    )

    first_name = properties.property(
        ra_types.AllowNone(types.Name(min_length=0, max_length=128)),
        default=None,
    )
    last_name = properties.property(
        ra_types.AllowNone(types.Name(min_length=0, max_length=128)),
        default=None,
    )
    surname = properties.property(
        types.Name(min_length=0, max_length=128),
        default="",
    )

    phone = properties.property(
        ra_types.String(min_length=0, max_length=15),
        default=None,
    )
    email = properties.property(
        types.Email(max_length=128),
        required=True,
    )
    email_verified = properties.property(
        ra_types.Boolean(),
        default=False,
    )
    # IamClient the user registered through; drives auto-provisioning
    # of the personal workspace on email confirmation.
    registration_client = properties.property(
        ra_types.AllowNone(ra_types.UUID()),
        default=None,
    )
    confirmation_code = properties.property(
        ra_types.AllowNone(ra_types.UUID()),
        default=None,
    )
    confirmation_code_made_at = properties.property(
        ra_types.AllowNone(ra_types.UTCDateTimeZ()),
        default=None,
    )
    otp_secret = properties.property(
        ra_types.String(max_length=128),
        default="",
    )

    otp_enabled = properties.property(
        ra_types.Boolean(),
        default=False,
    )

    custom_props = properties.property(
        ra_types.AllowNone(
            KindModelSelectorType(
                ra_types_dynamic.KindModelType(IamUserCustomProps),
            )
        ),
        default=None,
    )

    def get_response_body(self):
        return {
            "uuid": str(self.uuid),
            "name": self.name,  # deprecated, use "username"
            "username": self.name,
            "first_name": self.first_name,
            "last_name": self.last_name,
            "email": self.email,
            "type": self.type,
        }

    @classmethod
    def me(cls, token_info=None):
        token_info = token_info or contexts.get_context().iam_context.token_info
        if token_info.token_type == "anon":
            user_info = contexts.get_context().iam_context.introspection_info()[
                "user_info"
            ]
            return User(
                uuid=sys_uuid.UUID(user_info["uuid"]),
                type="anon",
                name=user_info["name"],
                first_name=user_info["first_name"],
                last_name=user_info["last_name"],
                email=user_info["email"],
                secret="",
            )
        return User.objects.get_one(
            filters={"uuid": ra_filters.EQ(token_info.user_uuid)}
        )

    def make_newcomer(self):
        role_newcomer = Role.objects.get_one(
            filters={"uuid": ra_filters.EQ(c.NEWCOMER_ROLE_UUID)}
        )
        role_binding = RoleBinding(
            user=self,
            role=role_newcomer,
        )
        role_binding.save()
        return role_binding

    def provision_personal_workspace(self):
        org = Organization(name=self.name, description="Personal workspace")
        org.insert()
        OrganizationMember(
            organization=org,
            user=self,
            role=iam_c.OrganizationRole.OWNER.value,
        ).insert()
        project = Project(
            name=f"{self.name}'s project",
            description="Default project",
            organization=org,
        )
        project.insert()
        project.add_owner(self)

    @classmethod
    def find_by_email(cls, email):
        # Match the existing lower(email) unique index, including legacy casing.
        return cls.objects.query(
            where_conditions="LOWER(email) = LOWER(%s)",
            where_values=(email,),
            limit=1,
        )

    def _validate_email_change_account(self):
        if not isinstance(self.user_source, IamUserSource) or self.type != "user":
            raise iam_exceptions.EmailChangeNotAllowed()
        # Initial registration must finish through its own onboarding flow.
        if not self.email_verified:
            raise iam_exceptions.EmailChangeNotAllowed()

    def _validate_email_change(self, new_email):
        if not isinstance(new_email, str) or not types.Email(max_length=128).validate(
            new_email
        ):
            raise iam_exceptions.InvalidEmailChange()
        new_email = new_email.lower()
        if new_email == self.email.lower():
            raise iam_exceptions.InvalidEmailChange()
        users = User.find_by_email(new_email)
        if any(user.uuid != self.uuid for user in users):
            raise iam_exceptions.EmailAlreadyUsed()
        return new_email

    def _email_change_event(self, recipient, code=None):
        ctx = contexts.get_context()
        client = ctx.context_storage.get(iam_c.STORAGE_KEY_EVENTS_CLIENT)
        if client is None or isinstance(client, event_clients.DummyEventClient):
            raise iam_exceptions.EmailDeliveryUnavailable()
        payload = event_payloads.EmailChangeEventPayload(
            recipient=recipient,
            code=code or "",
        )
        client.send_event(
            client.build_user_event(context=ctx, user=self, payload=payload)
        )

    def request_email_change(self, new_email, password, otp_code=None):
        self._validate_email_change_account()
        if not isinstance(password, str) or not password:
            raise iam_exceptions.InvalidEmailChange()
        self.process_secret(password)
        if self.otp_enabled and (
            not isinstance(otp_code, str) or not self.validate_otp(otp_code)
        ):
            raise iam_e.OTPInvalidCodeError()
        new_email = self._validate_email_change(new_email)
        now = datetime.datetime.now(datetime.timezone.utc)
        if (
            self.email_change_requested_at is not None
            and now - self.email_change_requested_at
            < iam_c.EMAIL_CHANGE_RESEND_INTERVAL
        ):
            raise iam_exceptions.EmailChangeRateLimited()
        code = self._prepare_email_change_code(new_email, now)
        self.save()
        self._email_change_event(new_email, code=code)

    def _prepare_email_change_code(self, new_email, now):
        code = secrets.token_urlsafe(32)
        self.pending_email = new_email
        self.email_change_code_hash = hashlib.sha256(code.encode()).hexdigest()
        self.email_change_requested_at = now
        return code

    def _clear_email_change(self):
        self.pending_email = None
        self.email_change_code_hash = None
        self.confirmation_code = None
        self.confirmation_code_made_at = None

    def confirm_email_change(self, code):
        now = datetime.datetime.now(datetime.timezone.utc)
        if (
            not isinstance(code, str)
            or len(code) > 128
            or not self.pending_email
            or not self.email_change_code_hash
            or self.email_change_requested_at is None
            or now - self.email_change_requested_at >= iam_c.EMAIL_CHANGE_CODE_TTL
            or not secrets.compare_digest(
                self.email_change_code_hash, hashlib.sha256(code.encode()).hexdigest()
            )
        ):
            raise iam_exceptions.InvalidEmailChange()
        self._validate_email_change_account()
        new_email = self._validate_email_change(self.pending_email)
        old_email = self.email
        self.email = new_email
        self.email_verified = True
        self._clear_email_change()
        self.save()
        if old_email != new_email:
            self._email_change_event(old_email)

    def admin_change_email(self, new_email):
        self._validate_email_change_account()
        new_email = self._validate_email_change(new_email)
        self.email = new_email
        self.email_verified = True
        self._clear_email_change()
        self.save()

    def get_my_roles(self):
        return RolesInfo(
            RoleBinding.objects.get_all(filters={"user": ra_filters.EQ(self)})
        )

    def _verify_totp(self, code: tp.Union[str, int]) -> tp.Optional[int]:
        """Verify a code, returning the time step it belongs to or None.

        The current time is read once and used both to verify and to derive
        the step: reading it twice could straddle a step boundary and burn a
        counter the code was never checked against.
        """
        totp = pyotp.TOTP(self.otp_secret)
        now = datetime.datetime.now(datetime.timezone.utc)
        if not totp.verify(str(code), for_time=now):
            return None
        return totp.timecode(now)

    def last_otp_counter(self, session: tp.Any = None) -> tp.Optional[int]:
        """The last TOTP time step this user spent, or None if none yet."""
        counter = UserOtpCounter.objects.get_one_or_none(
            filters={"uuid": ra_filters.EQ(self.uuid)},
            session=session,
        )
        return counter.last_counter if counter is not None else None

    def _burn_otp_counter(self, counter: int) -> bool:
        """Consume a TOTP time step, refusing one already used.

        This is a single conditional statement rather than a
        read-compare-write because replay is by nature concurrent: two
        requests carrying the same code must not both observe the old
        counter and both pass. Whoever arrives first writes the row; the
        loser's ON CONFLICT clause finds the step already spent, updates
        nothing, and reports no rows touched.

        It deliberately runs in a session of its own instead of the
        caller's. A spent code has to stay spent even when the request that
        spent it does not: sharing the request's transaction would put the
        burn back on any later rollback, and on a read-only context -- one
        that rolls back by design -- it would be thrown away every time,
        leaving the code replayable for the rest of its window.
        """
        session = self._get_engine().get_session()
        try:
            cursor = session.execute(
                f"INSERT INTO {UserOtpCounter.__tablename__} "
                "(uuid, last_counter) VALUES (%s, %s) "
                "ON CONFLICT (uuid) DO UPDATE "
                "SET last_counter = EXCLUDED.last_counter "
                f"WHERE {UserOtpCounter.__tablename__}.last_counter "
                "< EXCLUDED.last_counter;",
                (self.uuid, counter),
            )
            burned = cursor.rowcount == 1
            session.commit()
            return burned
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def validate_otp(self, code):
        if not self.otp_enabled:
            raise iam_e.OTPNotEnabledError()
        if not code:
            return False
        counter = self._verify_totp(code)
        if counter is None:
            return False
        return self._burn_otp_counter(counter)

    def enable_otp(self, password):
        if self.otp_enabled:
            raise iam_e.OTPAlreadyEnabledError()

        self.process_secret(password)
        self.otp_secret = pyotp.random_base32()
        self.save()

    def activate_otp(self, code):
        if self.otp_enabled:
            raise iam_e.OTPAlreadyEnabledError()

        if not self.otp_secret:
            raise iam_e.OTPNotEnabledError()

        counter = self._verify_totp(code)

        if counter is None:
            raise iam_e.OTPInvalidCodeError()

        # Burn the activation code too, so it cannot be replayed as the
        # first login.
        self._burn_otp_counter(counter)

        self.otp_enabled = True
        self.save()

    def disable_otp(self, password):
        self.process_secret(password)
        self.otp_secret = ""
        self.otp_enabled = False
        self.save()
        # The counter row stays: time steps are derived from the clock, not
        # from the secret, so keeping it means a code minted before the
        # switch-off cannot be replayed against a freshly enabled secret.

    def delete(self, session=None, **kwargs):
        u.remove_nested_dm(OrganizationMember, "user", self, session=session)
        u.remove_nested_dm(RoleBinding, "user", self, session=session)
        # Keyed by this user's own uuid; the foreign key would take it
        # anyway, but a user's rows should not outlive the user by accident
        # if that key is ever relaxed.
        u.remove_all_dm(
            UserOtpCounter,
            filters={"uuid": ra_filters.EQ(self.uuid)},
            session=session,
        )
        return super().delete(session=session, **kwargs)

    def send_registration_event(self, app_endpoint="http://localhost/"):
        ctx = contexts.get_context()
        event_client = ctx.context_storage.get(iam_c.STORAGE_KEY_EVENTS_CLIENT)

        registration_event_payload = event_payloads.RegistrationEventPayload(
            site_endpoint=app_endpoint,
            confirmation_code=self.confirmation_code,
        )

        event_client.send_event(
            event=event_client.build_user_event(
                context=ctx,
                user=self,
                payload=registration_event_payload,
            ),
        )

    def send_reset_password_event(self, app_endpoint="http://localhost/"):
        ctx = contexts.get_context()
        event_client = ctx.context_storage.get(iam_c.STORAGE_KEY_EVENTS_CLIENT)

        self.create_confirmation_code()

        registration_event_payload = event_payloads.ResetPasswordEventPayload(
            site_endpoint=app_endpoint,
            reset_code=self.confirmation_code,
        )

        event_client.send_event(
            event=event_client.build_user_event(
                context=ctx,
                user=self,
                payload=registration_event_payload,
            ),
        )

    def resend_confirmation_event(self, app_endpoint="http://localhost/"):
        self.create_confirmation_code()
        self.save()
        self.send_registration_event(app_endpoint=app_endpoint)

    def confirm_email(self):
        self.email_verified = True
        self.clear_confirmation_code()
        self.make_newcomer()
        self.save()
        return self

    def confirm_email_by_code(self, code):
        if self.check_confirmation_code(code):
            return self.confirm_email()
        raise iam_exceptions.CanNotConfirmUser(code=code)

    def create_confirmation_code(self):
        # Janitor service will call .clear_confirmation_code()
        # to set confirmation_code and confirmation_code_made_at to nulls,
        # hourly, for all expired codes.
        self.confirmation_code = self.confirmation_code or sys_uuid.uuid4()
        self.confirmation_code_made_at = datetime.datetime.now(datetime.timezone.utc)
        self.save()

    def check_confirmation_code(self, code):
        if not (code and self.confirmation_code and self.confirmation_code_made_at):
            return False

        now = datetime.datetime.now(datetime.timezone.utc)
        code_age = now - self.confirmation_code_made_at
        if code_age > iam_c.USER_CONFIRMATION_CODE_TTL:
            return False

        return str(self.confirmation_code) == str(code)

    def clear_confirmation_code(self):
        self.confirmation_code = None
        self.confirmation_code_made_at = None
        self.save()

    def reset_secret(self, new_secret):
        self.secret = new_secret
        self.clear_confirmation_code()
        self.save()

    def reset_secret_by_code(self, new_secret, code):
        if self.check_confirmation_code(code):
            return self.reset_secret(new_secret)
        raise iam_exceptions.CanNotConfirmUser(code=code)

    def process_secret(self, secret):
        self.user_source.process_secret(user=self, secret=secret)


class UserOtpCounter(models.ModelWithRequiredUUID, orm.SQLStorableMixin):
    """The last TOTP time step a user has spent.

    It lives in its own table rather than as a column on iam_users because
    it changes on every single login. Writing it through the user row would
    keep moving that row's updated_at, which is meant to say when the
    account was last changed, not when its owner last signed in.

    The uuid is the user's own: a user has exactly one counter, so reusing
    the key both expresses that and gives the burn statement something to
    conflict on. Having no row means no code has been spent yet, which is
    where every user starts.

    Hence ModelWithRequiredUUID rather than ModelWithUUID: the plain one
    hands out a fresh random uuid, and here a generated uuid names nobody
    and the foreign key would reject it. Better to refuse to build the
    object at all than to write a row keyed to no one.
    """

    __tablename__ = "iam_user_otp_counters"

    last_counter = properties.property(
        ra_types.Integer(min_value=0),
        required=True,
    )


class Role(
    models.ModelWithUUID,
    models.ModelWithRequiredNameDesc,
    models.ModelWithTimestamp,
    ModelWithAlwaysActiveStatus,
    ua_models.TargetResourceMixin,
    audit_models.AuditLogSQLStorableMixin,
):
    __tablename__ = "iam_roles"

    project_id = properties.property(
        ra_types.AllowNone(ra_types.UUID()),
        default=None,
        read_only=True,
    )

    def get_permissions(self):
        # Nothing stops the same permission from being bound to the role
        # twice, and the role grants it once either way.
        permissions = {}
        for binding in PermissionBinding.objects.get_all(
            filters={"role": ra_filters.EQ(self)}
        ):
            permissions.setdefault(binding.permission.uuid, binding.permission)
        return PermissionsInfo(list(permissions.values()))


class Permission(
    models.ModelWithUUID,
    models.ModelWithRequiredNameDesc,
    models.ModelWithTimestamp,
    models.ModelWithTags,
    ModelWithAlwaysActiveStatus,
    ua_models.TargetResourceMixin,
    audit_models.AuditLogSQLStorableMixin,
):
    __tablename__ = "iam_permissions"


class PermissionBinding(
    models.ModelWithUUID,
    models.ModelWithTimestamp,
    ua_models.TargetResourceMixin,
    audit_models.AuditLogSQLStorableMixin,
):
    __tablename__ = "iam_binding_permissions"

    project_id = properties.property(
        ra_types.AllowNone(ra_types.UUID()),
        default=None,
        read_only=True,
    )
    role = relationships.relationship(
        Role,
        required=True,
    )

    permission = relationships.relationship(
        Permission,
        required=True,
    )


class Organization(
    models.ModelWithUUID,
    models.ModelWithRequiredNameDesc,
    models.ModelWithTimestamp,
    ModelWithAlwaysActiveStatus,
    ua_models.TargetResourceMixin,
    audit_models.AuditLogSQLStorableMixin,
    orm.SQLStorableWithJSONFieldsMixin,
):
    __tablename__ = "iam_organizations"
    __jsonfields__ = ["info"]

    info = properties.property(ra_types.Dict(), default=dict)

    @classmethod
    def list_my(cls):
        user = User.me()

        member_bindings = OrganizationMember.objects.get_all(
            filters={
                "user": ra_filters.EQ(user),
            }
        )

        return [m.organization for m in member_bindings]

    @classmethod
    def get_default(cls, user=None):
        for member in OrganizationMember.objects.get_all(
            filters={
                "role": ra_filters.EQ(iam_c.OrganizationRole.OWNER.value),
                "user": ra_filters.EQ(user or User.me()),
            },
            limit=1,
            order_by={"created_at": "asc"},
        ):
            return member.organization
        return None

    def are_i_owner(self):
        user = User.me()
        for member in OrganizationMember.objects.get_all(
            filters={
                "organization": ra_filters.EQ(self),
                "user": ra_filters.EQ(user),
                "role": ra_filters.EQ(iam_c.OrganizationRole.OWNER.value),
            },
            limit=1,
        ):
            return True

        return False

    def are_i_member(self):
        user = User.me()
        for member in OrganizationMember.objects.get_all(
            filters={
                "organization": ra_filters.EQ(self),
                "user": ra_filters.EQ(user),
            },
            limit=1,
        ):
            return True

        return False


class OrganizationMember(
    models.ModelWithUUID,
    models.ModelWithTimestamp,
    audit_models.AuditLogSQLStorableMixin,
    ua_models.TargetResourceMixin,
):
    __tablename__ = "iam_organization_members"

    organization = relationships.relationship(
        Organization,
        prefetch=True,
        required=True,
    )
    user = relationships.relationship(
        User,
        prefetch=True,
        required=True,
    )
    role = properties.property(
        ra_types.Enum([s.value for s in iam_c.OrganizationRole]),
        default=iam_c.OrganizationRole.MEMBER.value,
    )


class Project(
    models.ModelWithUUID,
    models.ModelWithRequiredNameDesc,
    models.ModelWithTimestamp,
    ua_models.TargetResourceMixin,
    audit_models.AuditLogSQLStorableMixin,
):
    __tablename__ = "iam_projects"

    status = properties.property(
        ra_types.Enum([s.value for s in iam_c.Status]),
        default=iam_c.Status.ACTIVE.value,
    )

    organization = relationships.relationship(
        Organization,
        required=True,
        prefetch=True,
    )

    def add_owner(self, user):
        role_owner = Role.objects.get_one(
            filters={"uuid": ra_filters.EQ(c.OWNER_ROLE_UUID)}
        )
        role_binding = RoleBinding(
            user=user,
            role=role_owner,
            project=self,
        )
        role_binding.save()
        return role_binding

    @classmethod
    def get_default(cls, organization=None, user=None):
        user = user or User.me()
        org = organization or Organization.get_default(user=user)
        for role_binding in RoleBinding.objects.get_all(
            filters={
                "user": ra_filters.EQ(user),
            },
            order_by={"created_at": "asc"},
        ):
            if role_binding.project and role_binding.project.organization == org:
                return role_binding.project
        return None

    @classmethod
    def list_my(cls, filters=None):
        user = User.me()
        filters = filters or {}
        filters.update(
            {
                "user": ra_filters.EQ(user),
                "project": ra_filters.IsNot(None),
            }
        )
        role_bindings = RoleBinding.objects.get_all(
            filters=filters,
            order_by={"created_at": "asc"},
        )
        # Preserve the order of the earliest role binding for each project.
        projects = []
        project_uuids = set()
        for binding in role_bindings:
            if binding.project.uuid in project_uuids:
                continue
            project_uuids.add(binding.project.uuid)
            projects.append(binding.project)
        return projects

    def delete(self, session=None):
        u.remove_nested_dm(RoleBinding, "project", self, session=session)
        return super().delete(session=session)


class PermissionFastView(
    models.ModelWithUUID,
    orm.SQLStorableMixin,
):
    __tablename__ = "iam_permissions_fast_view"

    permission = relationships.relationship(
        Permission,
        prefetch=True,
        required=True,
    )
    user = relationships.relationship(
        User,
        prefetch=True,
        required=False,
    )
    role = relationships.relationship(
        Role,
        prefetch=True,
        required=False,
    )
    project = relationships.relationship(
        Project,
        prefetch=True,
        required=False,
    )


class RoleBinding(
    models.ModelWithUUID,
    models.ModelWithTimestamp,
    ModelWithAlwaysActiveStatus,
    ua_models.TargetResourceMixin,
    audit_models.AuditLogSQLStorableMixin,
):
    __tablename__ = "iam_binding_roles"

    project = relationships.relationship(
        Project,
        prefetch=True,
        default=None,
    )
    user = relationships.relationship(
        User,
        prefetch=True,
        required=True,
    )
    role = relationships.relationship(
        Role,
        prefetch=True,
        required=True,
    )


class Introspection(
    models.ModelWithUUID,
    models.ModelWithTimestamp,
):
    user = relationships.relationship(
        User,
        required=True,
    )
    project = relationships.relationship(
        Project,
        required=False,
    )
    otp_verified = properties.property(
        ra_types.Boolean(),
        default=False,
    )
    permissions = properties.property(
        ra_types.List(),
        default=list,
    )

    def get_response_body(self):
        return {
            "user_info": self.user.get_response_body(),
            "project_id": str(self.project.uuid) if self.project else None,
            "otp_verified": self.otp_verified,
            "permissions": [permission.name for permission in self.permissions],
        }


class MeInfo:
    def __init__(self):
        super().__init__()
        self._user = self.get_user()

    def get_user(self):
        return User.me()

    def get_response_body(self):
        skip_fields = [
            "otp_secret",
            "salt",
            "secret_hash",
            "secret",
            "confirmation_code",
            "confirmation_code_made_at",
            "user_source",
            "custom_props",
            "registration_client",
            "pending_email",
            "email_change_code_hash",
            "email_change_requested_at",
        ]
        user = self._user.get_storable_snapshot()
        for drop_field in skip_fields:
            user.pop(drop_field, None)

        # "name" field is deprecated and will be removed, use "username"
        user["username"] = user["name"]

        organizations = []
        for organization in Organization.list_my():
            organizations.append(organization.get_storable_snapshot())

        project = Token.my().project
        project_id = str(project.uuid) if project else None

        return {
            "user": user,
            "organization": organizations,
            "project_id": project_id,
        }


class Userinfo:
    def __init__(self):
        super().__init__()
        self._token = Token.my()

    def get_user(self):
        return User.me()

    def get_response_body(self):
        return self._token.extend_structure_by_scope({})


class HS256SignatureAlgorithm(ra_types_dynamic.AbstractKindModel):
    KIND = "HS256"

    secret_uuid = properties.property(
        ra_types.UUID(),
        required=True,
        default=sys_uuid.UUID("00000000-0000-0000-0000-000000000001"),
    )

    previous_secret_uuid = properties.property(
        ra_types.AllowNone(ra_types.UUID()),
        default=None,
    )

    @property
    def secret(self):
        return secret_models.Password.objects.get_one(
            filters={"uuid": ra_filters.EQ(str(self.secret_uuid))}
        )

    @property
    def previous_secret(self):
        if self.previous_secret_uuid is None:
            return None

        return secret_models.Password.objects.get_one(
            filters={"uuid": ra_filters.EQ(str(self.previous_secret_uuid))}
        )

    def update_secret_uuid(self, new_secret_uuid):
        self.previous_secret_uuid = self.secret_uuid
        self.secret_uuid = new_secret_uuid

    def update_secret(self, new_secret):
        self.update_secret_uuid(new_secret.uuid)


class RS256SignatureAlgorithm(ra_types_dynamic.AbstractKindModel):
    KIND = "RS256"

    secret_uuid = properties.property(
        ra_types.UUID(),
        required=True,
    )

    previous_secret_uuid = properties.property(
        ra_types.AllowNone(ra_types.UUID()),
        default=None,
    )

    @property
    def secret(self):
        return secret_models.RSAKey.objects.get_one(
            filters={"uuid": ra_filters.EQ(str(self.secret_uuid))}
        )

    @property
    def previous_secret(self):
        if self.previous_secret_uuid is None:
            return None

        return secret_models.RSAKey.objects.get_one(
            filters={"uuid": ra_filters.EQ(str(self.previous_secret_uuid))}
        )

    def safe_update_secret_uuid(self, new_secret_uuid):
        self.previous_secret_uuid = self.secret_uuid
        self.secret_uuid = new_secret_uuid

    def force_update_secret_uuid(self, new_secret_uuid):
        self.secret_uuid = new_secret_uuid

    def safe_update_secret(self, new_secret):
        self.safe_update_secret_uuid(new_secret.uuid)

    def force_update_secret(self, new_secret):
        self.force_update_secret_uuid(new_secret.uuid)


class IamClient(
    models.ModelWithUUID,
    models.ModelWithRequiredNameDesc,
    models.ModelWithTimestamp,
    ModelWithSecret,
    ModelWithAlwaysActiveStatus,
    ua_models.TargetResourceMixin,
    audit_models.AuditLogSQLStorableMixin,
):
    __tablename__ = "iam_clients"

    project_id = properties.property(
        ra_types.AllowNone(ra_types.UUID()),
        default=None,
        read_only=True,
    )
    client_id = properties.property(
        ra_types.String(max_length=64),
        required=True,
    )
    registration_auto_provision = properties.property(
        ra_types.Boolean(),
        default=True,
    )
    signature_algorithm = properties.property(
        KindModelSelectorType(
            ra_types_dynamic.KindModelType(HS256SignatureAlgorithm),
            ra_types_dynamic.KindModelType(RS256SignatureAlgorithm),
        ),
        default=HS256SignatureAlgorithm,
    )

    @classmethod
    def get_id_token_signing_alg_values_supported(cls) -> tp.List[str]:
        selector_type = cls.properties.properties[
            "signature_algorithm"
        ].get_property_type()
        return [t.kind for t in selector_type.get_kind_types()]

    def validate_client_creds(self, client_id, client_secret):
        if not client_id or not client_secret:
            raise iam_e.ClientAuthenticationError()

        if self.client_id != client_id or not self.check_secret(client_secret):
            raise iam_e.ClientAuthenticationError()

    def _get_token_by_password_and_smth(
        self,
        users_query,
        password,
        scope=iam_c.PARAM_SCOPE_DEFAULT,
        ttl=None,
        refresh_ttl=None,
        otp_code=None,
        root_endpoint=c.DEFAULT_ROOT_ENDPOINT,
        **kwargs,
    ):
        # Check if service account token is requested
        service_account_uuid = kwargs.get("service_account_uuid")
        if service_account_uuid:
            # Authenticate user first
            authenticated_user = self._authenticate_user_with_password(
                users_query, password, otp_code
            )

            return self._handle_service_account_token_request(
                authenticated_user=authenticated_user,
                service_account_uuid=service_account_uuid,
                scope=scope,
                ttl=ttl,
                refresh_ttl=refresh_ttl,
                root_endpoint=root_endpoint,
            )

        # Regular token flow
        authenticated_user = self._authenticate_user_with_password(
            users_query, password, otp_code
        )
        return self._create_token_for_user(
            user=authenticated_user,
            scope=scope,
            ttl=ttl,
            refresh_ttl=refresh_ttl,
            root_endpoint=root_endpoint,
            **kwargs,
        )

    def get_token_by_password(self, username, **kwargs):
        """
        Get auth token by username + password (default approach).
        If service_account_uuid is provided, returns token for service account instead.
        """
        users_query = User.objects.query(
            where_conditions="LOWER(name) = %s",
            where_values=(username.lower(),),
            limit=1,
        )

        return self._get_token_by_password_and_smth(users_query=users_query, **kwargs)

    def _authenticate_user(self, users_query, password, otp_code=None):
        """
        Authenticate a user from users_query with password and optional OTP
        Returns the authenticated user or None if authentication fails
        """
        for user in users_query:
            # Service accounts cannot authenticate with password
            if user.type == iam_c.UserType.SERVICE.value:
                raise iam_exceptions.ServiceAccountPasswordAuthError()

            user.process_secret(secret=password)
            if user.otp_enabled and not user.validate_otp(otp_code):
                raise iam_e.OTPInvalidCodeError()
            return user

        return None

    def _perform_security_hardening(self, password):
        """
        Perform security hardening for failed authentication attempts
        This prevents timing attacks and username enumeration
        """
        self._generate_hash(
            secret=password or "",
            secret_salt=iam_c.DUMMY_PBKDF2_SALT,
            global_salt=contexts.get_context().context_storage.get(
                iam_c.STORAGE_KEY_IAM_GLOBAL_SALT
            ),
        )

    def _authenticate_user_with_password(self, users_query, password, otp_code=None):
        """
        Authenticate a user from users_query with password and optional OTP
        Returns the authenticated user
        Raises appropriate exceptions if authentication fails
        """
        authenticated_user = self._authenticate_user(users_query, password, otp_code)
        if not authenticated_user:
            # Security: run dummy PBKDF2 to prevent timing attacks
            self._perform_security_hardening(password)
            raise iam_e.CredentialsAreInvalidError()

        return authenticated_user

    def _check_service_token_permission(self, user_role_bindings):
        """
        Check if user has service token creation permission
        """
        permission_bindings = PermissionBinding.objects.get_all(
            filters={"role": ra_filters.In([rb.role for rb in user_role_bindings])}
        )
        enforcer = enforcers.Enforcer(
            [binding.permission.name for binding in permission_bindings]
        )
        return bool(enforcer.enforce_raw("iam.service_token.create"))

    def _handle_service_account_token_request(
        self,
        authenticated_user,
        service_account_uuid,
        scope,
        **kwargs,
    ):
        """
        Handle service account token request - validation and token creation only.
        Authentication should be done by caller.
        """
        # Extract project UUID from scope for permission check
        project_uuid = self._extract_project_from_scope(scope)
        if not project_uuid:
            raise iam_exceptions.ProjectScopeRequiredError()

        # Validate project UUID
        try:
            project_uuid = sys_uuid.UUID(project_uuid)
        except ValueError:
            raise iam_exceptions.CanNotCreateServiceToken()

        # Include global roles and roles scoped to the requested project.
        user_role_bindings = RoleBinding.objects.get_all(
            filters=ra_filters.AND(
                {"user": ra_filters.EQ(authenticated_user.uuid)},
                ra_filters.OR(
                    {"project": ra_filters.EQ(project_uuid)},
                    {"project": ra_filters.Is(None)},
                ),
            )
        )

        if not user_role_bindings:
            raise iam_exceptions.CanNotCreateServiceToken()

        # Check service token permission
        if not self._check_service_token_permission(user_role_bindings):
            raise iam_exceptions.CanNotCreateServiceToken()

        # Get service account (filter by type to prevent data leakage)
        try:
            service_account = User.objects.get_one(
                filters={
                    "uuid": service_account_uuid,
                    "type": iam_c.UserType.SERVICE.value,
                }
            )
        except iam_e.ObjectNotFound:
            # User either doesn't exist or is not a service account
            raise iam_e.UserNotFound(uuid=service_account_uuid)

        # Check if service account also has access to the same project
        service_role_bindings = RoleBinding.objects.get_all(
            filters={
                "user": ra_filters.EQ(service_account.uuid),
                "project": ra_filters.EQ(project_uuid),
            }
        )

        if not service_role_bindings:
            raise iam_exceptions.CanNotCreateServiceToken()

        # Explicit override of project scope for service token
        filtered_scope = f"project:{project_uuid}"

        # Create token for service account
        token_kwargs = kwargs.copy()
        token_kwargs.pop("scope", None)

        return self._create_token_for_user(
            user=service_account,
            scope=filtered_scope,
            **token_kwargs,
        )

    def _create_token_for_user(
        self,
        user,
        scope=iam_c.PARAM_SCOPE_DEFAULT,
        ttl=None,
        refresh_ttl=None,
        root_endpoint=c.DEFAULT_ROOT_ENDPOINT,
        **kwargs,
    ):
        """
        Create token for specified user with given parameters
        """

        def _calculate_delta(value, default_func):
            return (
                datetime.timedelta(seconds=float(value))
                if value is not None
                else default_func()
            )

        expiration_delta = _calculate_delta(ttl, Token.get_default_expiration_delta)
        refresh_expiration_delta = _calculate_delta(
            refresh_ttl, Token.get_default_refresh_expiration_delta
        )

        token = Token(
            user=user,
            iam_client=self,
            scope=scope,
            issuer=f"{root_endpoint}iam/clients/{self.uuid}",
            audience=self.client_id,
            expiration_delta=expiration_delta,
            refresh_expiration_delta=refresh_expiration_delta,
            **kwargs,
        )
        token.insert()
        return token

    def get_token_by_password_username(self, username, **kwargs):
        """
        Get auth token by username + password.
        This method supports service account tokens via service_account_uuid parameter.
        """
        # Create users query
        users_query = User.objects.query(
            where_conditions="LOWER(name) = %s",
            where_values=(username.lower(),),
            limit=1,
        )

        return self._get_token_by_password_and_smth(users_query=users_query, **kwargs)

    def get_token_by_password_email(self, email, **kwargs):
        """
        Get auth token by email + password.
        This method supports service account tokens via service_account_uuid parameter.
        """
        # Create users query
        users_query = User.find_by_email(email)

        return self._get_token_by_password_and_smth(users_query=users_query, **kwargs)

    def get_token_by_password_phone(self, phone, **kwargs):
        """
        Get auth token by phone + password.
        Will be added later.
        """
        raise NotImplementedError()

    def get_token_by_password_login(self, login, **kwargs):
        """
        Get auth token by any login field + password.
        Dynamic "smart" lookup is done by one of these fields:
         - by email (if it has "@")
         - by username (if no "@")
         - by phone [to be done later]
        This method supports service account tokens via service_account_uuid parameter.
        """
        if "@" in login:
            return self.get_token_by_password_email(login, **kwargs)
        else:
            return self.get_token_by_password_username(login, **kwargs)

    def _extract_project_from_scope(self, scope):
        """
        Extract the single project UUID from scope string.
        Returns None if no project found.
        Raises ValueError if multiple projects found in scope.
        """
        if not scope:
            return None

        project_parts = []
        for part in scope.split(" "):
            if part.startswith("project:"):
                project_info = part.split(":", 1)
                if len(project_info) > 1:
                    project_parts.append(project_info[1])

        if len(project_parts) == 0:
            return None
        elif len(project_parts) == 1:
            return project_parts[0]
        else:
            raise ValueError(f"Multiple projects found in scope: {project_parts}")

    def get_token_by_refresh_token(self, refresh_token, scope=None):
        algorithm = self.get_token_algorithm()
        try:
            refresh_token_info = tokens.RefreshToken(
                token=refresh_token,
                algorithm=algorithm,
                ignore_audience=True,
                ignore_expiration=True,
            )
        except jwt.exceptions.InvalidAlgorithmError as error:
            raise iam_e.InvalidRefreshTokenError() from error
        for token in Token.objects.get_all(
            filters={"refresh_token_uuid": ra_filters.EQ(refresh_token_info.uuid)}
        ):
            token.validate_refresh_expiration()
            token.refresh(scope=scope)
            return token
        else:
            raise iam_e.InvalidRefreshTokenError()

    def get_token_by_authorization_code(self, code, redirect_uri, code_verifier=None):
        with IdpAuthorizationInfo._get_engine().session_manager() as session:
            for auth_info in IdpAuthorizationInfo.objects.get_all(
                filters={"code": ra_filters.EQ(code)}, session=session, locked=True
            ):
                if auth_info.code_challenge:
                    if (
                        auth_info.idp.iam_client != self
                        or auth_info.redirect_uri != redirect_uri
                        or auth_info.expiration_time_at
                        <= datetime.datetime.now(datetime.timezone.utc)
                        or auth_info.token is None
                        or not isinstance(code_verifier, str)
                        or not re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", code_verifier)
                    ):
                        raise iam_exceptions.InvalidPkceGrant()
                    challenge = (
                        base64.urlsafe_b64encode(
                            hashlib.sha256(code_verifier.encode("ascii")).digest()
                        )
                        .rstrip(b"=")
                        .decode("ascii")
                    )
                    if (
                        auth_info.code_challenge_method != "S256"
                        or not secrets.compare_digest(
                            challenge, auth_info.code_challenge
                        )
                    ):
                        raise iam_exceptions.InvalidPkceGrant()
                elif code_verifier is not None:
                    raise iam_exceptions.InvalidPkceGrant()
                elif auth_info.redirect_uri != redirect_uri:
                    LOG.warning(
                        "IAM OIDC: authorization code redirect_uri mismatch "
                        "auth_info_uuid=%s stored_redirect_uri=%s requested_redirect_uri=%s",
                        auth_info.uuid,
                        auth_info.redirect_uri,
                        redirect_uri,
                    )
                auth_info.delete(session=session)
                return auth_info.token

        raise iam_e.CredentialsAreInvalidError()

    def introspect(self):
        return Token.my().introspect()

    def me(self):
        return MeInfo()

    def userinfo(self):
        return Userinfo()

    def send_reset_password_event(self, email, app_endpoint="http://localhost/"):
        email = email.lower()
        # Result for non-existing email should not differ from existing one
        #  to mitigate with email enumeration.
        if user := User.objects.get_one_or_none(
            filters={"email": ra_filters.EQ(email)}
        ):
            user.send_reset_password_event(app_endpoint=app_endpoint)

    def get_token_algorithm(self):
        if self.signature_algorithm.kind == iam_c.ALGORITHM_HS256:
            secret = self.signature_algorithm.secret
            previous_secret = self.signature_algorithm.previous_secret

            return algorithms.HS256(
                key=secret.value,
                previous_key=(
                    None if previous_secret is None else previous_secret.value
                ),
            )

        if self.signature_algorithm.kind == iam_c.ALGORITHM_RS256:
            secret = self.signature_algorithm.secret
            previous_secret = self.signature_algorithm.previous_secret

            return algorithms.RS256(
                private_key=secret.private_key,
                public_key=secret.public_key,
                previous_public_key=(
                    None if previous_secret is None else previous_secret.public_key
                ),
            )

        raise ValueError(
            f"Unknown signature algorithm: {self.signature_algorithm.kind}"
        )

    def get_jwks(self):
        if self.signature_algorithm.kind == iam_c.ALGORITHM_HS256:
            ctx = contexts.get_context()
            storage = ctx.context_storage
            encryption_key = storage.get(
                iam_c.STORAGE_KEY_IAM_HS256_JWKS_ENCRYPTION_KEY
            )

            secret = self.signature_algorithm.secret
            previous_secret = self.signature_algorithm.previous_secret

            keys = []
            keys.append(
                {
                    "kty": "oct",
                    "alg": iam_c.ALGORITHM_HS256,
                    "use": "sig",
                    "kid": str(secret.uuid),
                    "k": algorithms.encrypt_hs256_jwks_secret(
                        secret=secret.value,
                        encryption_key=encryption_key,
                    ),
                }
            )

            if previous_secret is not None:
                keys.append(
                    {
                        "kty": "oct",
                        "alg": iam_c.ALGORITHM_HS256,
                        "use": "sig",
                        "kid": str(previous_secret.uuid),
                        "k": algorithms.encrypt_hs256_jwks_secret(
                            secret=previous_secret.value,
                            encryption_key=encryption_key,
                        ),
                    }
                )

            result = {"keys": keys}

        elif self.signature_algorithm.kind == iam_c.ALGORITHM_RS256:
            secret = self.signature_algorithm.secret
            previous_secret = self.signature_algorithm.previous_secret

            keys = []
            keys.append(
                algorithms.public_pem_to_jwk(
                    public_key_pem=secret.public_key,
                )
            )

            if previous_secret is not None:
                keys.append(
                    algorithms.public_pem_to_jwk(
                        public_key_pem=previous_secret.public_key,
                    )
                )

            result = {"keys": keys}

        else:
            raise ValueError(
                f"Unknown signature algorithm: {self.signature_algorithm.kind}"
            )

        result["algorithm"] = self.signature_algorithm.kind
        return result


class Token(
    models.ModelWithUUID,
    models.ModelWithTimestamp,
    models.SimpleViewMixin,
    audit_models.AuditLogSQLStorableMixin,
):
    __tablename__ = "iam_tokens"

    @staticmethod
    def get_default_expiration_delta():
        return datetime.timedelta(minutes=60)

    @staticmethod
    def get_default_refresh_expiration_delta():
        return datetime.timedelta(days=1)

    expiration_delta = properties.property(
        ra_types.TimeDelta(),
        default=get_default_expiration_delta,
    )
    refresh_expiration_delta = properties.property(
        ra_types.TimeDelta(),
        default=get_default_refresh_expiration_delta,
    )

    user = relationships.relationship(
        User,
        prefetch=True,
        required=True,
    )
    iam_client = relationships.relationship(
        IamClient,
        prefetch=True,
        required=True,
    )
    project = relationships.relationship(
        Project,
        prefetch=True,
        required=False,
    )
    expiration_at = properties.property(
        ra_types.UTCDateTimeZ(),
        required=True,
    )
    refresh_expiration_at = properties.property(
        ra_types.UTCDateTimeZ(),
        required=True,
    )
    refresh_token_uuid = properties.property(
        ra_types.UUID(),
        default=sys_uuid.uuid4,
    )
    issuer = properties.property(
        ra_types.String(max_length=256),
        required=False,
    )
    audience = properties.property(
        ra_types.String(max_length=64),
        default="account",
    )
    typ = properties.property(
        ra_types.String(max_length=64),
        default="Bearer",
    )
    scope = properties.property(
        ra_types.String(max_length=128),
        default=iam_c.PARAM_SCOPE_DEFAULT,
    )
    nonce = properties.property(
        ra_types.String(max_length=256),
        default=None,
    )
    # Set on the tokens a manifest or the tokens API manages, which are
    # the only ones the tokens API serves. A login session is not one.
    managed = properties.property(
        ra_types.Boolean(),
        default=False,
    )
    # Whether the platform keeps the token alive. A managed token that
    # renews itself outlives its own expiration; one that does not is
    # spent when it expires, which is what a token issued for a fixed
    # term is. A login session never renews.
    auto_renew = properties.property(
        ra_types.Boolean(),
        default=False,
    )
    # Bumped every time a token is regenerated, and signed into the
    # token as `gen`. A value handed out before the last regeneration
    # carries an older generation and is refused, so regenerating a
    # token takes the previous one out of use at once.
    generation = properties.property(
        ra_types.Integer(min_value=0),
        default=0,
    )

    def __init__(self, user=None, scope="", project=None, **kwargs):
        user = user or User.me()
        now = datetime.datetime.now(datetime.timezone.utc)

        if "expiration_at" not in kwargs:
            expiration_delta = kwargs.get(
                "expiration_delta",
                self.get_default_expiration_delta(),
            )

            kwargs["expiration_at"] = now + expiration_delta

        if "refresh_expiration_at" not in kwargs:
            expiration_delta = kwargs.get(
                "refresh_expiration_delta",
                self.get_default_refresh_expiration_delta(),
            )

            kwargs["refresh_expiration_at"] = now + expiration_delta

        if project is None and scope:
            project = self._get_project_by_scope(user, scope)
        super().__init__(user=user, project=project, scope=scope, **kwargs)

    def check_refresh_expiration(self):
        now = datetime.datetime.now(datetime.timezone.utc)
        return now < self.refresh_expiration_at

    def validate_refresh_expiration(self):
        if not self.check_refresh_expiration():
            raise iam_e.InvalidRefreshTokenError()

    def check_expiration(self):
        now = datetime.datetime.now(datetime.timezone.utc)
        return now < self.expiration_at

    def validate_expiration(self):
        if not self.check_expiration():
            raise iam_e.InvalidAuthTokenError()

    def validate_generation(self, token_info):
        # A token signed before the last regeneration carries an older
        # generation. Tokens signed before the claim existed report none
        # and match the generation every record starts at.
        if token_info.token_info.get("gen", 0) != self.generation:
            raise iam_e.InvalidAuthTokenError()

    def _get_default_project(self, user):
        return Project.get_default(user=user)

    def _get_project_by_uuid(self, user, str_uuid):
        for project in Project.objects.get_all(
            filters={"uuid": ra_filters.EQ(str_uuid)},
            limit=1,
        ):
            return project

    def extend_structure_by_scope(self, struct_dict):
        if self.nonce:
            struct_dict["nonce"] = self.nonce

        splitted_scope = self.scope.split(" ")

        if "openid" in splitted_scope:
            struct_dict["sub"] = str(self.user.uuid)

        if "profile" in splitted_scope:
            struct_dict["name"] = f" {self.user.first_name} {self.user.last_name}"
            struct_dict["given_name"] = self.user.first_name
            struct_dict["family_name"] = self.user.last_name
            struct_dict["middle_name"] = self.user.surname
            struct_dict["nickname"] = self.user.name
            struct_dict["preferred_username"] = self.user.name
            struct_dict["updated_at"] = int(self.user.updated_at.timestamp())

        if "email" in splitted_scope:
            struct_dict["email"] = self.user.email
            struct_dict["email_verified"] = self.user.email_verified

        return struct_dict

    def _get_project_by_scope(self, user, scope):
        scope = scope.lower()
        project = None
        for piece in scope.split(" "):
            if piece.startswith("project"):
                project_info = piece.split(":", 1)
                project = (
                    self._get_project_by_uuid(user, project_info[1])
                    if len(project_info) > 1 and project_info[1] != "default"
                    else self._get_default_project(user)
                )
                break

        return project

    def refresh(self, scope=None):
        scope = scope or self.scope
        now = datetime.datetime.now(datetime.timezone.utc)
        new_expiration_at = now + self.expiration_delta
        self.expiration_at = new_expiration_at
        self.project = self._get_project_by_scope(self.user, scope)
        self.scope = scope
        self.update()

    def has_permission(self, name: str) -> bool:
        for permission in Permission.objects.get_all(
            filters={"name": ra_filters.EQ(name)},
            limit=1,
        ):
            for _ in PermissionFastView.objects.get_all(
                filters={
                    "user": ra_filters.EQ(self.user),
                    "project": ra_filters.Is(self.project),
                    "permission": ra_filters.EQ(permission),
                },
                limit=1,
            ):
                return True
        return False

    def needs_renewal(self, now: datetime.datetime) -> bool:
        # Renew once half the lifetime is gone: the previous access token
        # stays valid for the other half while its consumers pick up the
        # new one.
        return self.expiration_at - now < self.expiration_delta / 2

    def renew(self, now: datetime.datetime) -> None:
        # The token keeps its uuid, so the old access token stays valid
        # until the expiration signed into it.
        self.expiration_at = now + self.expiration_delta
        self.update()

    def _get_access_token_info(self):
        return {
            "exp": int(self.expiration_at.timestamp()),
            "iat": int(self.created_at.timestamp()),
            "auth_time": int(self.created_at.timestamp()),
            "jti": str(self.uuid),
            "iss": self.issuer,
            "aud": self.audience,
            "sub": str(self.user.uuid),
            "typ": self.typ,
            "otp": self.user.otp_enabled,
            "gen": self.generation,
        }

    def get_response_body(self):
        now = datetime.datetime.now(datetime.timezone.utc)
        algorithm = self.iam_client.get_token_algorithm()

        access_token = algorithm.encode(self._get_access_token_info())

        id_token_info = {
            "exp": int(self.expiration_at.timestamp()),
            "iat": int(self.created_at.timestamp()),
            "auth_time": int(self.created_at.timestamp()),
            "jti": str(self.uuid),
            "iss": self.issuer,
            "aud": self.audience,
            # "acr": "gold",
            # "amr": ["pwd", "mfa"],
            "project_id": str(self.project.uuid) if self.project else None,
        }

        id_token_info = self.extend_structure_by_scope(id_token_info)

        id_token = algorithm.encode(id_token_info)

        refresh_token_info = {
            "exp": int(self.refresh_expiration_at.timestamp()),
            "iat": int(self.created_at.timestamp()),
            "jti": str(self.refresh_token_uuid),
            "iss": self.issuer,
            "aud": self.audience,
            "sub": str(self.user.uuid),
        }

        refresh_token = algorithm.encode(refresh_token_info)

        return {
            "access_token": access_token,
            "token_type": self.typ,
            "expires_at": int(self.expiration_at.timestamp()),
            "expires_in": (self.expiration_at - now).seconds,
            "id_token": id_token,
            "refresh_token": refresh_token,
            "refresh_expires_in": (self.refresh_expiration_at - now).seconds,
            "scope": self.scope,
        }

    @classmethod
    def my(cls, token_info=None):
        token_info = token_info or contexts.get_context().iam_context.token_info
        for token in Token.objects.get_all(
            filters={"uuid": ra_filters.EQ(token_info.uuid)},
            limit=1,
        ):
            return token
        raise iam_e.InvalidAuthTokenError()

    def introspect(self, token_info=None, otp_code=None):
        user = User.me(token_info=token_info)

        values = PermissionFastView.objects.get_all(
            filters={
                "user": ra_filters.EQ(user),
                "project": ra_filters.Is(self.project),
            }
        )

        otp_verified = False
        if otp_code is not None:
            if not user.validate_otp(otp_code):
                raise iam_e.OTPInvalidCodeError()
            otp_verified = True

        return Introspection(
            user=self.user,
            project=self.project,
            permissions=[v.permission for v in values],
            otp_verified=otp_verified,
        )


class ManagedToken(
    Token,
    models.ModelWithNameDesc,
    ua_models.TargetResourceMixin,
    models.CustomPropertiesMixin,
):
    """A token declared by a manifest or created through the tokens API.

    It reports its signed access token, so an element renders it with
    `:access_token` and the account that issues one is shown it once.
    The token is derived from the record and the key of its client, so
    it is never stored: `access_token` is a custom property the model
    signs on the spot.
    """

    # The signed token. It is derived rather than stored, so it is a
    # custom property: the view a manifest reads carries it, and the
    # tokens API answers with it on a create and never again.
    __custom_properties__ = {
        "access_token": ra_types.String(max_length=8192),
    }

    managed = properties.property(
        ra_types.Boolean(),
        default=True,
    )
    # A token issued for a fixed term says so by turning this off, and
    # is spent when it expires.
    auto_renew = properties.property(
        ra_types.Boolean(),
        default=True,
    )
    # A renewal runs every few seconds, so a shorter lifetime would renew
    # the token, and rewrite everything rendering it, on every iteration.
    expiration_delta = properties.property(
        ra_types.TimeDelta(min_value=60, integer_seconds=True),
        default=Token.get_default_expiration_delta,
    )
    # The API fills the issuer from its request URL; manifests supply it.
    issuer = properties.property(
        ra_types.String(max_length=256),
        required=True,
    )
    audience = properties.property(
        ra_types.AllowNone(ra_types.String(max_length=64)),
        default=None,
    )

    def update(self, session=None, force=False):
        # The project follows the scope, and a new lifetime starts now.
        # Both are derived at creation, so an update has to derive them
        # again or they keep the values of the old scope and lifetime.
        if self.properties["scope"].is_dirty():
            self.project = self._get_project_by_scope(self.user, self.scope)
        if self.properties["expiration_delta"].is_dirty():
            now = datetime.datetime.now(datetime.timezone.utc)
            self.expiration_at = now + self.expiration_delta
        super().update(session=session, force=force)

    def regenerate(self) -> None:
        # A new generation refuses the token handed out so far, and the
        # lifetime starts again so the replacement gets a full term.
        # Renewal leaves the generation alone, which is what lets the
        # previous token keep working while a renewal is picked up.
        now = datetime.datetime.now(datetime.timezone.utc)
        self.generation += 1
        self.expiration_at = now + self.expiration_delta
        self.update()

    def _get_access_token_info(self):
        info = super()._get_access_token_info()
        # Each renewal starts a new lifetime while auth_time stays at creation.
        info["iat"] = int((self.expiration_at - self.expiration_delta).timestamp())
        if self.audience is None:
            info["aud"] = self.iam_client.client_id
        return info

    @property
    def access_token(self) -> str:
        algorithm = self.iam_client.get_token_algorithm()
        return algorithm.encode(self._get_access_token_info())

    def get_access_token(self) -> str:
        return self.access_token


class Idp(
    models.ModelWithUUID,
    models.ModelWithRequiredNameDesc,
    models.ModelWithTimestamp,
    models.ModelWithTags,
    ModelWithAlwaysActiveStatus,
    ua_models.TargetResourceMixin,
    audit_models.AuditLogSQLStorableMixin,
):
    __tablename__ = "iam_idp"

    NONCE_DEFAULT = ""

    project_id = properties.property(
        ra_types.AllowNone(ra_types.UUID()),
        default=None,
        read_only=True,
    )
    iam_client = relationships.relationship(
        IamClient,
        prefetch=True,
        required=True,
    )
    scope = properties.property(
        ra_types.String(max_length=64),
        default="openid",
    )
    callback = properties.property(
        KindModelSelectorType(
            ra_types_dynamic.KindModelType(IdpCallbackUriKind),
            ra_types_dynamic.KindModelType(IdpCallbackUriListKind),
            ra_types_dynamic.KindModelType(IdpCallbackRegexpKind),
        ),
        required=True,
    )
    nonce_required = properties.property(
        ra_types.Boolean(),
        default=True,
    )

    @property
    def client_id(self):
        return self.iam_client.client_id

    @property
    def client_secret(self):
        return self.iam_client.secret

    @property
    def well_known_endpoint(self):
        ctx = contexts.get_context()
        app_url = ctx.get_real_url_with_prefix()
        return f"{app_url}/v1/iam/idp/{self.uuid}/.well-known/openid-configuration"

    def get_wellknown_info(self):
        ctx = contexts.get_context()
        app_url = ctx.get_real_url_with_prefix()

        return {
            "issuer": (f"{app_url}/v1/iam/clients/{self.iam_client.uuid}"),
            "authorization_endpoint": (
                f"{app_url}/v1/iam/idp/{self.uuid}/actions/authorize/invoke"
            ),
            "token_endpoint": (
                f"{app_url}/v1/iam/clients/{self.iam_client.uuid}"
                "/actions/get_token/invoke"
            ),
            "userinfo_endpoint": (
                f"{app_url}/v1/iam/clients/{self.iam_client.uuid}/actions/userinfo"
            ),
            "jwks_uri": (
                f"{app_url}/v1/iam/clients/{self.iam_client.uuid}/actions/jwks"
            ),
            "response_types_supported": IdpResponseType.list_response_types(),
            "code_challenge_methods_supported": ["S256"],
            "subject_types_supported": ["public"],
            "id_token_signing_alg_values_supported": (
                self.iam_client.get_id_token_signing_alg_values_supported()
            ),
            "scopes_supported": ["openid", "profile", "email"],
            "claims_supported": ["preferred_username", "sub", "iss", "name", "email"],
            "end_session_endpoint": (
                f"{app_url}/v1/iam/clients/{self.iam_client.uuid}/actions/logout/invoke"
            ),
        }

    def authorize(
        self,
        client_id=None,
        redirect_uri=None,
        state=None,
        response_type=None,
        scope=None,
        nonce=NONCE_DEFAULT,
        code_challenge=None,
        code_challenge_method=None,
    ):
        if not client_id or self.client_id != client_id:
            raise iam_exceptions.InvalidClientId(client_id=client_id)
        if not redirect_uri or not self.callback.check(redirect_uri):
            raise iam_exceptions.InvalidRedirectUri(redirect_uri=redirect_uri)

        def error_redirect(error, description):
            uri = urllib.parse.urlsplit(redirect_uri)
            params = [("error", error), ("error_description", description)]
            if state is not None:
                params.append(("state", state))
            query = urllib.parse.urlencode(params)
            if uri.query:
                query = uri.query + "&" + query
            return urllib.parse.urlunsplit(uri._replace(query=query))

        if not response_type:
            return error_redirect("invalid_request", "response_type is required")
        if response_type not in IdpResponseType.list_response_types():
            return error_redirect(
                "unsupported_response_type", "Only response_type=code is supported"
            )
        if scope is None:
            return error_redirect("invalid_request", "scope is required")
        if self.nonce_required and not nonce:
            return error_redirect("invalid_request", "nonce is required")
        if code_challenge is not None or code_challenge_method is not None:
            if (
                code_challenge_method != "S256"
                or not isinstance(code_challenge, str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{43}", code_challenge)
            ):
                return error_redirect(
                    "invalid_request", "PKCE requires a valid S256 code_challenge"
                )

        ctx = contexts.get_context()
        app_url = ctx.get_real_url_with_prefix()

        auth_info = IdpAuthorizationInfo(
            idp=self,
            state=state if state is not None else "",
            response_type=response_type,
            nonce=nonce,
            scope=scope,
            redirect_uri=redirect_uri,
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method,
        )

        auth_info.insert()

        return urllib.parse.urljoin(
            app_url,
            f"/?auth_uuid={auth_info.uuid}"
            f"&client_uuid={self.iam_client.uuid}"
            f"&idp_uuid={self.uuid}",
        )

    def construct_callback_uri(self, auth_info):
        if not auth_info.redirect_uri:
            raise iam_exceptions.InvalidRedirectUri(redirect_uri="")
        return (
            auth_info.redirect_uri + f"?code={auth_info.code}&state={auth_info.state}"
        )


class IdpAuthorizationInfo(
    models.ModelWithUUID,
    models.ModelWithTimestamp,
    orm.SQLStorableMixin,
):
    __tablename__ = "iam_idp_authorization_info"

    code_challenge = properties.property(
        ra_types.String(max_length=43), required=False, default=None
    )
    code_challenge_method = properties.property(
        ra_types.String(max_length=16), required=False, default=None
    )

    idp = relationships.relationship(
        Idp,
        required=True,
    )
    state = properties.property(
        ra_types.String(max_length=256),
        required=True,
    )
    response_type = properties.property(
        ra_types.Enum([s.value for s in IdpResponseType]),
        default=IdpResponseType.CODE.value,
    )
    nonce = properties.property(
        ra_types.String(max_length=256),
        required=True,
    )
    redirect_uri = properties.property(
        ra_types.String(max_length=256),
        required=True,
        default="",
    )
    scope = properties.property(
        ra_types.String(max_length=256),
        required=True,
    )
    expiration_time_at = properties.property(
        ra_types.UTCDateTimeZ(),
        default=lambda: (
            datetime.datetime.now(datetime.timezone.utc)
            + datetime.timedelta(minutes=10)
        ),
    )
    token = relationships.relationship(
        Token,
        # A nullable prefetch join prevents PostgreSQL from locking this row.
        required=False,
    )

    code = properties.property(
        ra_types.UUID(),
        default=sys_uuid.uuid4,
    )

    def confirm(self):
        ctx = contexts.get_context()
        app_url = ctx.get_real_url_with_prefix()

        if self.idp.nonce_required and not self.nonce:
            raise iam_exceptions.InvalidNonce(nonce=self.nonce)
        else:
            nonce = self.nonce or Idp.NONCE_DEFAULT

        current_token = Token.my()
        self.token = Token(
            user=current_token.user,
            iam_client=self.idp.iam_client,
            scope=self.scope,
            project=current_token.project,
            nonce=nonce,
            audience=self.idp.iam_client.client_id,
            issuer=f"{app_url}/v1/iam/clients/{self.idp.iam_client.uuid}",
        )
        self.token.insert()
        self.update()

    def construct_callback_uri(self):
        return self.idp.construct_callback_uri(self)
