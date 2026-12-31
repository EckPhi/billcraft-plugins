import logging

from psycopg2 import OperationalError
from psycopg2.errors import UniqueViolation
from werkzeug.exceptions import HTTPException

from odoo import models
from odoo.exceptions import AccessDenied, AccessError, UserError
from odoo.http import request
from odoo.http.session import SessionExpiredException

_logger = logging.getLogger(__name__)


class IrHttp(models.AbstractModel):
    _inherit = "ir.http"

    @classmethod
    def _handle_error(cls, exception):
        """Failures of the BillCraft endpoints as JSON.

        Odoo calls this after it has given up retrying, and rolls the transaction back afterwards. The
        endpoints therefore raise their errors and never catch those of the database.
        """
        if not request.httprequest.path.startswith("/billcraft/v1/"):
            return super()._handle_error(exception)
        if getattr(request, "billcraft_done", False):
            # The transaction may already be committed, and BillCraft takes a 4xx as proof that it is not.
            _logger.info("BillCraft request failed after its action: %s", exception)
            status, error = 500, "Odoo failed after the action. Its log has the reason."
            code = None
        else:
            status, error = _describe(exception)
            code = getattr(exception, "billcraft_code", None)
        return request.make_json_response({"error": error, **({"code": code} if code else {})}, status=status)


def _describe(exception):
    if isinstance(exception, HTTPException):
        # The protocol has no 413.
        return 400 if exception.code == 413 else exception.code, exception.description
    # Odoo's messages can contain record contents, so they only go to its log.
    _logger.info("BillCraft request failed: %s", exception)
    if isinstance(exception, (AccessDenied, SessionExpiredException)):
        return 401, "The API key is missing or invalid."
    if isinstance(exception, AccessError):
        return 403, "The service account does not have the necessary rights."
    # Odoo turns a violated constraint into a ValidationError.
    if isinstance(exception.__cause__, UniqueViolation):
        return 409, "The company already has this record."
    if isinstance(exception, UserError):
        return 400, "Odoo rejected the request. Its log has the reason."
    if isinstance(exception, OperationalError):
        return 503, "The database is busy."
    return 500, "Internal error. Odoo's log has the reason."
