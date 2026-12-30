"""Independent FP-Growth strategy. Mining runs only in the Celery worker."""

import logging
from collections import Counter, defaultdict
from contextlib import contextmanager
from types import SimpleNamespace
from uuid import uuid4

from django.conf import settings
from django.core.cache import cache

from actions.models import MediaAction
from cms.permissions import IsUserOrEditor
from files.models import Media, PlaylistMedia
from files.recommendation_config import association_parameters

logger = logging.getLogger(__name__)
ALGORITHM_VERSION = "fp_growth_v1"
CACHE_KEY = f"recommendations:{ALGORITHM_VERSION}:rules"
BUILD_LOCK = f"recommendations:{ALGORITHM_VERSION}:build-lock"
ENQUEUE_LOCK = f"recommendations:{ALGORITHM_VERSION}:enqueue-lock"
# Longer than the task's hard limit; killed workers eventually release the lease.
BUILD_LOCK_SECONDS = 3600
ENQUEUE_SECONDS = 300


def eligible_catalogue():
    """Keep the CONTENT catalogue contract without changing that strategy."""
    return Media.objects.filter(media_type="video", state="public", is_reviewed=True, encoding_status="success", listable=True)


def build_transactions():
    """One unweighted basket per user, all retained history, dislikes win."""
    eligible = set(eligible_catalogue().values_list("pk", flat=True))
    positive, negative = defaultdict(set), defaultdict(set)
    for user_id, media_id, action in MediaAction.objects.filter(user_id__isnull=False, action__in=("watch", "like", "dislike")).values_list("user_id", "media_id", "action").iterator():
        if media_id in eligible:
            (negative if action == "dislike" else positive)[user_id].add(media_id)
    for user_id, media_id in PlaylistMedia.objects.values_list("playlist__user_id", "media_id").iterator():
        if user_id is not None and media_id in eligible:
            positive[user_id].add(media_id)
    baskets = [items - negative[user_id] for user_id, items in positive.items()]
    return [basket for basket in baskets if basket]


class _Node:
    __slots__ = ("item", "count", "parent", "children")

    def __init__(self, item=None, parent=None):
        self.item, self.parent = item, parent
        self.count = 0
        self.children = {}


def frequent_itemsets(transactions, min_users):
    """FP-Growth with weighted conditional prefix trees, capped at size three.

    No dense user/video matrix or candidate itemset enumeration is needed.
    """
    result = {}

    def grow(paths, suffix=()):
        counts = Counter()
        for path, weight in paths:
            for item in path:
                counts[item] += weight
        counts = {item: count for item, count in counts.items() if count >= min_users}
        root, header = _Node(), defaultdict(list)
        for path, weight in paths:
            node = root
            for item in sorted((item for item in path if item in counts), key=lambda item: (-counts[item], item)):
                if item not in node.children:
                    node.children[item] = _Node(item, node)
                    header[item].append(node.children[item])
                node = node.children[item]
                node.count += weight
        for item in sorted(counts, key=lambda item: (counts[item], item)):
            pattern = suffix + (item,)
            result[frozenset(pattern)] = counts[item]
            if len(pattern) == 3:
                continue
            conditional = []
            for node in header[item]:
                prefix, parent = [], node.parent
                while parent.item is not None:
                    prefix.append(parent.item)
                    parent = parent.parent
                if prefix:
                    conditional.append((prefix, node.count))
            if conditional:
                grow(conditional, pattern)

    grow([(set(items), 1) for items in transactions if items])
    return result


def calculate_rules(transactions, min_users=3, min_confidence=0.5):
    min_users, min_confidence = association_parameters(min_users, min_confidence)
    transactions = [set(items) for items in transactions if items]
    total = len(transactions)
    supports = frequent_itemsets(transactions, min_users)
    rules = []
    for items, count in supports.items():
        if len(items) not in (2, 3):
            continue
        for consequent in sorted(items):
            antecedent = items - {consequent}
            confidence = count / supports[antecedent]
            # Integer comparison avoids rounding lift=1 into an accepted rule.
            if confidence >= min_confidence and count * total > supports[antecedent] * supports[frozenset([consequent])]:
                rules.append((tuple(sorted(antecedent)), consequent, confidence, count))
    return sorted(rules, key=lambda rule: (rule[0], rule[1]))


def rank_candidates(history, rules):
    best = {}
    for antecedent, candidate, confidence, support in rules:
        if set(antecedent).issubset(history):
            best[candidate] = max(best.get(candidate, (0, 0)), (confidence, support))
    return sorted(best, key=lambda candidate: (-best[candidate][0], -best[candidate][1], candidate))


@contextmanager
def _build_lease():
    # django-redis uses an ownership token and atomic Lua release. Locmem is
    # supported for isolated tests only, never for cross-process deployment.
    if callable(getattr(cache, "lock", None)):
        lock = cache.lock(BUILD_LOCK, timeout=BUILD_LOCK_SECONDS)
        acquired = lock.acquire(blocking=False)
        try:
            yield acquired
        finally:
            if acquired:
                lock.release()
    else:
        token = uuid4().hex
        acquired = cache.add(BUILD_LOCK, token, BUILD_LOCK_SECONDS)
        try:
            yield acquired
        finally:
            if acquired and cache.get(BUILD_LOCK) == token:
                cache.delete(BUILD_LOCK)


def build_and_cache_rules():
    """Publish a complete snapshot atomically; failures never delete old rules."""
    try:
        with _build_lease() as acquired:
            if not acquired:
                return None
            rules = calculate_rules(
                build_transactions(),
                getattr(settings, "ASSOCIATION_MIN_USERS", 3),
                getattr(settings, "ASSOCIATION_MIN_CONFIDENCE", 0.5),
            )
            # No expiry: failed hourly refreshes must retain the last good model.
            # [] is a valid built model, distinct from the cache-missing None.
            if cache.set(CACHE_KEY, rules, timeout=None) is False:
                raise RuntimeError("Association rule cache publication failed")
            logger.info("Association rules published: %s rules", len(rules))
            return len(rules)
    except Exception:
        logger.exception("Association rule build failed; retaining previous snapshot")
        raise


def ensure_rules_build():
    """Throttle cold-cache submissions, including broker failure retry storms."""
    try:
        if cache.add(ENQUEUE_LOCK, True, ENQUEUE_SECONDS):
            from files.tasks import build_association_rules

            # apply_async would mine inside a request under task_always_eager.
            # send_task always sends to the broker, even in that configuration.
            build_association_rules.app.send_task("build_association_rules", queue="long_tasks", expires=ENQUEUE_SECONDS)
    except Exception:
        logger.exception("Could not enqueue association rules; using popularity fallback")


def user_history(user):
    if not user.is_authenticated:
        return set(), set()
    actions = set(MediaAction.objects.filter(user=user, action__in=("watch", "like", "dislike")).values_list("media_id", "action"))
    playlists = set(PlaylistMedia.objects.filter(playlist__user=user).values_list("media_id", flat=True))
    disliked = {media_id for media_id, action in actions if action == "dislike"}
    excluded = playlists | {media_id for media_id, _ in actions}
    return (playlists | {media_id for media_id, action in actions if action in ("watch", "like")}) - disliked, excluded


def get_association_recommendations(user, limit=50, current_media_id=None):
    if limit <= 0:
        return []
    history, excluded = user_history(user)
    if current_media_id is not None:
        excluded.add(current_media_id)
    rules = None
    try:
        rules = cache.get(CACHE_KEY)
        if rules is None:
            ensure_rules_build()
    except Exception:
        logger.exception("Association rule cache unavailable; using popularity fallback")
    # Apply the same object read permission as the media endpoint. Public videos
    # are readable by everyone under the current permission policy.
    request = SimpleNamespace(method="GET", user=user)
    permission = IsUserOrEditor()
    candidates = {
        media.pk: media
        for media in eligible_catalogue().exclude(pk__in=excluded).select_related("user").prefetch_related("tags")
        if permission.has_object_permission(request, None, media)
    }
    matched = [candidate for candidate in rank_candidates(history, rules or []) if candidate in candidates]
    popular = sorted(candidates, key=lambda key: (-candidates[key].views, -candidates[key].likes, -(candidates[key].add_date.timestamp() if candidates[key].add_date else 0), key))
    result, seen = [], set()
    for ids, algorithm in ((matched, "AR"), (popular, "LEGACY")):
        for key in ids:
            if key in seen:
                continue
            media = candidates[key]
            media.recommendation_algorithm_id = algorithm
            media.recommendation_algorithm_version = ALGORITHM_VERSION if algorithm == "AR" else ""
            seen.add(key)
            result.append(media)
            if len(result) == limit:
                return result
    return result
