"""Recommendation configuration validation (no model imports)."""

import math

from django.core.exceptions import ImproperlyConfigured


def resolve_strategy(value, enabled=False):
    if value is None or value == "":
        return "cf" if enabled else "legacy"
    if value not in ("cf", "content", "association", "kg", "legacy"):
        raise ImproperlyConfigured("RECOMMENDATION_STRATEGY must be empty, cf, content, association, kg or legacy")
    return value


def content_parameters(alpha, weights):
    try:
        alpha = float(alpha)
        weights = {name: float(weights.get(name, 0)) for name in ("watch", "like", "playlist")}
        if not math.isfinite(alpha) or not 0 <= alpha <= 1:
            raise ValueError
        if any(not math.isfinite(w) or w < 0 for w in weights.values()):
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        raise ImproperlyConfigured("CONTENT alpha must be 0..1 and behavior weights finite and nonnegative")
    return alpha, weights


def association_parameters(min_users, min_confidence):
    try:
        count = int(min_users)
        confidence = float(min_confidence)
        if isinstance(min_users, bool) or count < 1 or float(min_users) != count:
            raise ValueError
        if not math.isfinite(confidence) or not 0 < confidence <= 1:
            raise ValueError
    except (ValueError, TypeError, OverflowError):
        raise ImproperlyConfigured("ASSOCIATION_MIN_USERS must be a positive integer and ASSOCIATION_MIN_CONFIDENCE must be finite in (0, 1]")
    return count, confidence
