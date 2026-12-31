class Refused(Exception):
    """A request that ends with this HTTP status. The text must not contain record contents."""

    def __init__(self, status, text, code=None):
        super().__init__(text)
        self.status = status
        # A fixed word that BillCraft reads.
        self.code = code
