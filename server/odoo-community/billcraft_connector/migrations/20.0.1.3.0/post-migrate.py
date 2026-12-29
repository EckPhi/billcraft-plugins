def migrate(cr, version):
    cr.execute(
        """UPDATE billcraft_bank_retraction
           SET booking_number = COALESCE(payload->>'transaction', payload->>'id')::integer
           WHERE booking_number IS NULL OR booking_number = 0"""
    )
