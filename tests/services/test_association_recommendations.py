import random
import uuid
from collections import Counter
from itertools import combinations
from unittest.mock import patch

from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings

from actions.models import MediaAction, UserBehaviorLog
from files.models import Media, Playlist, PlaylistMedia
from files.recommendation_attribution import read_recommendation_attribution
from files.recommendation_config import association_parameters, resolve_strategy
from files.services import association_recommendations as ar
from files.services.recommendations import get_recommended_media
from files.tasks import build_association_rules
from users.models import User


class AssociationMathTests(SimpleTestCase):
    def test_fp_growth_matches_exhaustive_support_counts(self):
        randomizer = random.Random(13)
        baskets = [{item for item in range(9) if randomizer.random() < 0.5} for _ in range(60)]
        expected = Counter()
        for basket in baskets:
            for size in (1, 2, 3):
                expected.update(frozenset(items) for items in combinations(sorted(basket), size))
        for threshold in (1, 3, 20, 61):
            self.assertEqual(ar.frequent_itemsets(baskets, threshold), {key: count for key, count in expected.items() if count >= threshold})

    def test_rules_support_confidence_lift_and_antecedent_sizes(self):
        baskets = [{1, 2, 3}, {1, 2, 3}, {1, 2}, {4}, {4}]
        rules = ar.calculate_rules(baskets, 2, 0.6)
        self.assertIn(((1, 2), 3, 2 / 3, 2), rules)
        self.assertIn(((3,), 1, 1, 2), rules)
        self.assertTrue(all(1 <= len(rule[0]) <= 2 for rule in rules))
        self.assertNotIn(((1, 2), 3, 2 / 3, 2), ar.calculate_rules(baskets, 2, 0.7))
        self.assertEqual(ar.calculate_rules([{1, 2}] * 4, 2, 0.5), [])  # lift == 1
        self.assertEqual(ar.calculate_rules([{1}, {2}], 1, 0.1), [])
        self.assertEqual(ar.calculate_rules([], 1, 0.1), [])
        self.assertEqual(ar.calculate_rules(baskets, 6, 0.1), [])
        self.assertEqual(ar.frequent_itemsets([[1, 1, 2], [1, 2]], 1)[frozenset([1, 2])], 2)

    def test_rank_uses_best_single_rule_then_support_then_id(self):
        rules = [((1,), 5, 0.8, 8), ((2,), 5, 0.8, 10), ((1, 2), 6, 0.9, 2), ((1,), 7, 0.8, 10), ((2,), 8, 0.7, 99), ((99,), 9, 1, 100)]
        self.assertEqual(ar.rank_candidates({1, 2}, rules), [6, 5, 7, 8])
        self.assertEqual(ar.rank_candidates(set(), rules), [])

    def test_configuration_and_dispatch(self):
        self.assertEqual(resolve_strategy('association'), 'association')
        self.assertEqual(association_parameters('3', '0.5'), (3, 0.5))
        for count in (0, -1, 'a', 1.2, True, float('inf')):
            with self.assertRaises(ImproperlyConfigured):
                association_parameters(count, 0.5)
        for confidence in (0, -1, 1.1, 'a', float('nan'), float('inf')):
            with self.assertRaises(ImproperlyConfigured):
                association_parameters(3, confidence)
        request = RequestFactory().get('/')
        request.user = AnonymousUser()
        with self.settings(RECOMMENDATION_STRATEGY='association'), patch.object(ar, 'get_association_recommendations', return_value=[]) as strategy:
            get_recommended_media(request, 2, 12)
            strategy.assert_called_once_with(request.user, 2, 12)


@override_settings(RECOMMENDATION_STRATEGY='association', ASSOCIATION_MIN_USERS=2, ASSOCIATION_MIN_CONFIDENCE=0.5)
class AssociationTests(TestCase):
    def setUp(self):
        cache.clear()  # Runner uses an isolated LocMemCache, never deployment Redis.
        self.user = User.objects.create_user(username='ar-user')
        self.peer = User.objects.create_user(username='ar-peer')
        self.request = RequestFactory().get('/')
        self.request.user = self.user
        self.seed = self.media('seed')
        self.match = self.media('match')
        self.popular = self.media('popular', views=999)
        MediaAction.objects.create(user=self.user, media=self.seed, action='watch')
        cache.set(ar.CACHE_KEY, [((self.seed.pk,), self.match.pk, 0.8, 3)], None)

    def media(self, title, **fields):
        values = dict(
            user=self.peer,
            title=title,
            friendly_token=uuid.uuid4().hex,
            media_file='original/ar-test.mp4',
            media_type='video',
            state='public',
            encoding_status='success',
            is_reviewed=True,
            listable=True,
        )
        values.update(fields)
        media = Media(**values)
        Media.objects.bulk_create([media])
        return media

    def result(self, **kwargs):
        return get_recommended_media(self.request, **kwargs)

    def test_transactions_dedup_dislikes_current_playlists_and_video_catalogue(self):
        for action in ('watch', 'like', 'like'):
            MediaAction.objects.create(user=self.user, media=self.seed, action=action)
        playlist = Playlist.objects.create(user=self.user, title='current')
        PlaylistMedia.objects.create(playlist=playlist, media=self.match)
        PlaylistMedia.objects.create(playlist=playlist, media=self.seed)
        MediaAction.objects.create(user=self.user, media=self.popular, action='like')
        MediaAction.objects.create(user=self.user, media=self.popular, action='dislike')
        invalid = self.media('audio', media_type='audio')
        MediaAction.objects.create(user=self.user, media=invalid, action='watch')
        self.assertEqual(ar.build_transactions(), [{self.seed.pk, self.match.pk}])
        PlaylistMedia.objects.filter(playlist=playlist, media=self.match).delete()
        self.assertEqual(ar.build_transactions(), [{self.seed.pk}])
        history, excluded = ar.user_history(self.user)
        self.assertNotIn(self.popular.pk, history)
        self.assertIn(self.popular.pk, excluded)
        self.assertNotIn(self.match.pk, excluded)

    def test_ranking_filtered_popularity_dedup_and_exhaustion(self):
        result = self.result()
        self.assertEqual([m.pk for m in result], [self.match.pk, self.popular.pk])
        self.assertEqual([m.recommendation_algorithm_id for m in result], ['AR', 'LEGACY'])
        self.assertEqual([m.recommendation_algorithm_version for m in result], [ar.ALGORITHM_VERSION, ''])
        self.assertEqual([m.pk for m in self.result(limit=1, current_media_id=self.match.pk)], [self.popular.pk])
        MediaAction.objects.create(user=self.user, media=self.match, action='dislike')
        playlist = Playlist.objects.create(user=self.user, title='saved')
        PlaylistMedia.objects.create(playlist=playlist, media=self.popular)
        self.assertEqual(self.result(), [])
        self.assertEqual(self.result(limit=0), [])

    def test_all_catalogue_filters_and_object_permission_apply_to_both_sources(self):
        for fields in (
            {'state': 'private'},
            {'state': 'unlisted'},
            {'is_reviewed': False},
            {'encoding_status': 'pending'},
            {'listable': False},
            {'media_type': 'audio'},
            {'media_type': 'image'},
            {'media_type': 'pdf'},
        ):
            item = self.media('invalid', views=9999, **fields)
            cache.set(ar.CACHE_KEY, cache.get(ar.CACHE_KEY) + [((self.seed.pk,), item.pk, 1, 99)], None)
        with patch.object(ar.IsUserOrEditor, 'has_object_permission', side_effect=lambda request, view, media: media.pk != self.match.pk):
            self.assertEqual([m.pk for m in self.result()], [self.popular.pk])
        self.assertEqual([m.pk for m in self.result()], [self.match.pk, self.popular.pk])

    def test_cold_cache_queues_once_never_mines_in_request_even_eager(self):
        cache.delete(ar.CACHE_KEY)
        with patch.object(build_association_rules.app, 'send_task') as send, patch.object(ar, 'calculate_rules', side_effect=AssertionError('mining in web')), self.settings(
            CELERY_TASK_ALWAYS_EAGER=True
        ):
            for _ in range(2):
                self.assertEqual([m.pk for m in self.result()], [self.popular.pk, self.match.pk])
            send.assert_called_once_with('build_association_rules', queue='long_tasks', expires=ar.ENQUEUE_SECONDS)
        cache.delete(ar.ENQUEUE_LOCK)
        with patch.object(build_association_rules.app, 'send_task', side_effect=RuntimeError('broker unavailable')), self.assertLogs(ar.logger, level='ERROR'):
            self.assertEqual(len(self.result()), 2)

    def test_empty_snapshot_is_built_and_anonymous_history_is_empty(self):
        cache.set(ar.CACHE_KEY, [], None)
        self.request.user = AnonymousUser()
        with patch.object(ar, 'ensure_rules_build') as enqueue:
            self.assertEqual(len(self.result()), 3)
            enqueue.assert_not_called()
        self.assertEqual(ar.user_history(self.request.user), (set(), set()))

    def test_atomic_replacement_failure_retains_old_rules_and_releases_lock(self):
        old = cache.get(ar.CACHE_KEY)
        cf_key = 'recommendations:item_cf_v1:similarities'
        cache.set(cf_key, {'untouched': True})
        for target in ('build_transactions', 'calculate_rules'):
            with patch.object(ar, target, side_effect=RuntimeError('expected test failure')), self.assertLogs(ar.logger, level='ERROR'), self.assertRaises(RuntimeError):
                ar.build_and_cache_rules()
            self.assertEqual(cache.get(ar.CACHE_KEY), old)
            self.assertIsNone(cache.get(ar.BUILD_LOCK))
        with patch.object(ar, 'build_transactions', return_value=[{1, 2}, {1, 2}, {3}]):
            self.assertGreater(ar.build_and_cache_rules(), 0)
        self.assertNotEqual(cache.get(ar.CACHE_KEY), old)
        self.assertEqual(cache.get(cf_key), {'untouched': True})
        with patch.object(ar, 'build_transactions', return_value=[]):
            self.assertEqual(ar.build_and_cache_rules(), 0)
        self.assertEqual(cache.get(ar.CACHE_KEY), [])

    def test_lock_prevents_duplicate_and_failure_to_publish_keeps_snapshot(self):
        cache.add(ar.BUILD_LOCK, 'other-worker', 3600)
        with patch.object(ar, 'build_transactions') as mine:
            self.assertIsNone(ar.build_and_cache_rules())
            mine.assert_not_called()
        self.assertEqual(cache.get(ar.BUILD_LOCK), 'other-worker')
        cache.delete(ar.BUILD_LOCK)
        old = cache.get(ar.CACHE_KEY)
        with patch.object(ar.cache, 'set', return_value=False), self.assertLogs(ar.logger, level='ERROR'), self.assertRaises(RuntimeError):
            ar.build_and_cache_rules()
        self.assertEqual(cache.get(ar.CACHE_KEY), old)

    def test_cache_read_failure_still_returns_filtered_popularity(self):
        with patch.object(ar.cache, 'get', side_effect=RuntimeError('cache unavailable')), self.assertLogs(ar.logger, level='ERROR'):
            result = self.result(current_media_id=self.popular.pk)
        self.assertEqual([m.pk for m in result], [self.match.pk])
        self.assertEqual(result[0].recommendation_algorithm_id, 'LEGACY')

    def test_task_schedule_route_limits_and_disabled_strategy(self):
        from django.conf import settings

        from cms.celery import app

        entry = settings.CELERY_BEAT_SCHEDULE['build_association_rules']
        self.assertEqual(entry['task'], build_association_rules.name)
        self.assertEqual(entry['schedule'].minute, {0})
        self.assertEqual(entry['schedule'].hour, set(range(24)))
        self.assertEqual(entry['options']['queue'], build_association_rules.queue)
        self.assertLess(build_association_rules.time_limit, ar.BUILD_LOCK_SECONDS)
        self.assertIn('build_association_rules', app.tasks)
        with patch.object(ar, 'build_and_cache_rules', return_value=5) as build:
            self.assertEqual(build_association_rules.run(), 5)
            build.assert_called_once()
        for strategy in ('cf', 'content', 'legacy', ''):
            with self.settings(RECOMMENDATION_STRATEGY=strategy), patch.object(ar, 'build_and_cache_rules') as build:
                self.assertIsNone(build_association_rules.run())
                build.assert_not_called()

    def test_list_autoplay_and_signed_ar_and_legacy_attribution(self):
        self.client.force_login(self.user)
        response = self.client.get('/api/v1/media?show=recommended')
        self.assertEqual(response.status_code, 200)
        items = response.json()['results']
        self.assertEqual([item['behavior_context']['algorithm_id'] for item in items], ['AR', 'LEGACY'])
        for item, algorithm, version, rank in zip(items, ['AR', 'LEGACY'], [ar.ALGORITHM_VERSION, ''], [1, 2]):
            context = item['behavior_context']
            token = read_recommendation_attribution(context['attribution_token'], self.user, item['friendly_token'])
            self.assertEqual((token['algorithm_id'], token['algorithm_version'], token['recommendation_rank']), (algorithm, version, rank))
        context = items[0]['behavior_context']
        detail = self.client.get('/api/v1/media/' + self.seed.friendly_token).json()
        self.assertEqual(detail['autoplay_next']['behavior_context']['algorithm_id'], 'AR')
        session = self.client.post('/api/v1/behavior/sessions', {'client_session_id': str(uuid.uuid4())}, content_type='application/json').json()['session_id']
        response = self.client.post(
            '/api/v1/behavior/interactions', {'session_id': session, 'video_id': self.match.friendly_token, 'recommendation_context': context['attribution_token']}, content_type='application/json'
        )
        self.assertEqual(response.status_code, 201)
        log = UserBehaviorLog.objects.get(interaction_id=response.json()['interaction_id'])
        self.assertEqual((log.algorithm_id, log.algorithm_version, log.recommendation_rank), ('AR', ar.ALGORITHM_VERSION, 1))
        self.assertEqual(str(log.recommendation_request_id), context['recommendation_request_id'])
