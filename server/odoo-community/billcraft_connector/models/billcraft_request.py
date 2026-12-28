import json

from werkzeug.exceptions import Conflict

from odoo import fields, models


class BillcraftRequest(models.Model):
    """The first reply to each idempotency key.

    Only administrators can read this table. The methods use SQL, because the service account has no
    rights here and because the ORM has no ON CONFLICT.
    """
    _name = "billcraft.request"
    _description = "BillCraft Request"
    _rec_name = "key"
    _log_access = False

    company_id = fields.Many2one("res.company", required=True, readonly=True, ondelete="cascade")
    operation = fields.Char(required=True, readonly=True)
    key = fields.Char(required=True, readonly=True)
    document = fields.Char(required=True, readonly=True)
    digest = fields.Char(required=True, readonly=True)
    reply = fields.Text(readonly=True)

    _sql_constraints = [
        ("key_unique", "UNIQUE(company_id, operation, key)", "This key was already used."),
    ]

    def _once(self, operation, key, document, digest, action):
        """Runs `action` and saves its reply under the key, or returns the reply that is already saved."""
        cr = self.env.cr
        company = self.env.company.id
        # A simultaneous request with the same key waits here until the first one ends. If the first one
        # succeeded, PostgreSQL then reports a serialization failure, because this transaction cannot see
        # the new row. Odoo repeats the request in a new transaction, which finds the saved reply.
        cr.execute("""
            INSERT INTO billcraft_request (company_id, operation, key, document, digest)
                 VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT DO NOTHING
              RETURNING id
        """, [company, operation, key, document, digest], log_exceptions=False)
        if row := cr.fetchone():
            reply = action()
            cr.execute("UPDATE billcraft_request SET reply = %s WHERE id = %s", [json.dumps(reply), row[0]])
            return reply
        cr.execute("""
            SELECT digest, reply FROM billcraft_request
             WHERE company_id = %s AND operation = %s AND key = %s
        """, [company, operation, key])
        saved_digest, reply = cr.fetchone()
        if saved_digest != digest:
            raise Conflict("The idempotency key belongs to another request.")
        return json.loads(reply)

    def _saved_reply(self, operation, key, document):
        self.env.cr.execute("""
            SELECT reply FROM billcraft_request
             WHERE company_id = %s AND operation = %s AND key = %s AND document = %s
        """, [self.env.company.id, operation, key, document])
        row = self.env.cr.fetchone()
        return json.loads(row[0]) if row else None
