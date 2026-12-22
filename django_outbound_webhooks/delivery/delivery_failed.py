from __future__ import annotations


class DeliveryFailed(Exception):
    """One delivery did not succeed, and the substrate should decide what next."""
