import datetime
import logging

from gcl_looper.services import basic
from restalchemy.common import contexts
from restalchemy.dm import filters as dm_filters

from exordos_core.common import constants as c
from exordos_core.user_api.iam import constants as iam_c
from exordos_core.user_api.iam.dm import models

LOG = logging.getLogger(__name__)


class ExpiredEmailConfirmationCodeJanitorService(basic.BasicService):
    """
    Cleans up expired email confirmation codes from Users table.
    """

    def __init__(self, limit=c.DEFAULT_SQL_LIMIT, *args, **kwargs):
        self._limit = limit
        super().__init__(*args, **kwargs)

    def _clean_bad_confirmation_codes(self):
        now = datetime.datetime.now(tz=datetime.timezone.utc)
        expiration_time = now - iam_c.USER_CONFIRMATION_CODE_TTL
        LOG.debug("Starting to clean codes older than %s", expiration_time)
        filters = dm_filters.AND(
            dm_filters.OR(
                # actually expired codes:
                dm_filters.AND(
                    {"confirmation_code_made_at": dm_filters.LT(expiration_time)}
                ),
                # self-heal codes without timestamps:
                dm_filters.AND(
                    {
                        "confirmation_code_made_at": dm_filters.Is(None),
                        "confirmation_code": dm_filters.IsNot(None),
                    }
                ),
            )
        )
        users = models.User.objects.get_all(
            filters=filters,
            limit=self._limit,
            order_by={"confirmation_code_made_at": "asc"},
        )
        for user in users:
            user.clear_confirmation_code()

        LOG.debug("Users cleaned: %s" % len(users))

    def _iteration(self):
        with contexts.Context().session_manager():
            self._clean_bad_confirmation_codes()
