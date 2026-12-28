class Refused(Exception):
    """A request that ends with this HTTP status. The text must not contain record contents."""

    def __init__(self, status, text):
        super().__init__(text)
        self.status = status
