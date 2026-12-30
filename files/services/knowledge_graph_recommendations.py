"""Live metadata graph recommendations using unweighted shared-entity paths."""

from collections import Counter, defaultdict
from types import SimpleNamespace

from django.db.models import Prefetch

from actions.models import MediaAction
from cms.permissions import IsUserOrEditor
from files.models import Category, Media, PlaylistMedia

ALGORITHM_VERSION = "metadata_graph_v1"


def user_history(user):
    """One seed per positive video; dislikes override all positive behaviors."""
    if not user.is_authenticated:
        return set(), set()
    actions = set(MediaAction.objects.filter(user=user, action__in=("watch", "like", "dislike")).values_list("media_id", "action"))
    playlists = set(PlaylistMedia.objects.filter(playlist__user=user).values_list("media_id", flat=True))
    disliked = {key for key, action in actions if action == "dislike"}
    positive = playlists | {key for key, action in actions if action in ("watch", "like")}
    excluded = playlists | {key for key, _ in actions}
    return positive - disliked, excluded


def media_entities(media):
    """Typed IDs keep equal tag/category/author IDs as separate graph nodes."""
    entities = {("tag", tag.pk) for tag in media.tags.all()}
    entities.update(("category", category.pk) for category in media.kg_categories)
    entities.add(("author", media.user_id))
    return entities


def score_candidates(graph, history):
    """Count distinct seed-video -> entity -> candidate-video paths.

    Each entity contributes once per seed. No behavior weights, decay, text
    similarity or learned model. Inverted indices avoid comparing every pair.
    """
    interest = Counter()
    entity_videos = defaultdict(set)
    for video_id, entities in graph.items():
        entities = set(entities)
        for entity in entities:
            entity_videos[entity].add(video_id)
        if video_id in history:
            interest.update(entities)
    scores = Counter()
    for entity, count in interest.items():
        for candidate in entity_videos[entity]:
            scores[candidate] += count
    return dict(scores)


def get_knowledge_graph_recommendations(user, limit=50, current_media_id=None):
    if limit <= 0:
        return []
    history, excluded = user_history(user)
    if current_media_id is not None:
        excluded.add(current_media_id)

    # Keep the CONTENT eligibility contract without changing older strategies.
    # Permission/course categories are not public topical entities.
    catalogue = (
        Media.objects.filter(media_type="video", state="public", is_reviewed=True, encoding_status="success", listable=True)
        .select_related("user")
        .prefetch_related(
            "tags",
            Prefetch("category", queryset=Category.objects.filter(is_rbac_category=False, is_lms_course=False), to_attr="kg_categories"),
        )
    )
    permission = IsUserOrEditor()
    request = SimpleNamespace(method="GET", user=user)
    visible = {media.pk: media for media in catalogue if permission.has_object_permission(request, None, media)}
    graph = {key: media_entities(media) for key, media in visible.items()}
    scores = score_candidates(graph, history)
    candidates = {key: media for key, media in visible.items() if key not in excluded}
    matched = sorted((key for key in candidates if scores.get(key, 0) > 0), key=lambda key: (-scores[key], key))
    popular = sorted(
        candidates,
        key=lambda key: (-candidates[key].views, -candidates[key].likes, -(candidates[key].add_date.timestamp() if candidates[key].add_date else 0), key),
    )
    result, seen = [], set()
    for ranked_ids, algorithm in ((matched, "KG"), (popular, "LEGACY")):
        for key in ranked_ids:
            if key in seen:
                continue
            media = candidates[key]
            media.recommendation_algorithm_id = algorithm
            media.recommendation_algorithm_version = ALGORITHM_VERSION if algorithm == "KG" else ""
            result.append(media)
            seen.add(key)
            if len(result) == limit:
                return result
    return result
